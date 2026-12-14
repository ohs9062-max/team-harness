"""On-demand document-map outline, rule recording, and execution gate."""

from datetime import datetime
from datetime import UTC
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time
import tomllib
import unicodedata

from team_harness.exec_map import classify

_RULES = ("AGENTS.md", "CLAUDE.md")
_LONG = "실험"
_NO_MAP = (
    "경고: 이 프로젝트의 AGENTS.md/CLAUDE.md에 '## 문서 지도' 표가 없어 "
    "기본 문서만 알립니다."
)
_OUTLINE_LIMIT = 6000
_OUTLINE_TRUNCATED = "제목 목록이 길어 하위 제목을 줄였습니다. grep -n으로 더 찾으세요."
_GATE_GUIDE = (
    "현재 지시에 적용할 문서 규칙 기록이 없습니다. "
    "관련 제목을 고르거나 grep -n으로 찾아 그 줄만 sed -n으로 읽은 뒤 "
    "`th-rule.sh`로 기록하세요.\n"
    "관련 있는 규칙 1~3개면 충분합니다. 해당 없음은 실제 제목을 최대 2개, 제목이 없으면 파일 이름을 적으세요.\n예시: th-rule.sh '문서.md:10-25 | 문서 본문에서 그대로 인용한 문장 | 이 작업에 적용할 구체적인 방법'"
)
_APPROVALS = (
    "이어서진행",
    "진행해",
    "진행",
    "그래",
    "ㄱㄱ",
    "ㅇㅇ",
    "ㅇㅋ",
    "ok",
    "yes",
    "go",
    "ㄱ",
    "응",
    "네",
    "예",
)
_QUERIES = {"status", "--status", "stop", "--stop", "help", "--help", "-h"}
_VIEWERS = {"xdg-open", "eog", "feh"}
_READERS = {"cat", "head", "tail", "nl", "sed", "less", "more", "bat"}
# Waiting for existing work or looking at it does not start any.
_IDLE = {
    *_READERS,
    *_VIEWERS,
    *("[", "[[", "test", "true", "false", ":", "for", "done", "fi", "break", "exit"),
    *("sleep", "wait", "echo", "printf", "date", "cd", "grep", "rg", "ls", "pgrep"),
    *("ps", "kill", "wc", "cut", "tr", "sort", "uniq", "awk", "jq", "stat", "df"),
    *("du", "free", "nvidia-smi", "mkdir", "touch", "export", "set", "seq", "}"),
    *("inotifywait", "read", "find", "wmctrl", "md5sum", "sha256sum", "verify.sh"),
}
_STARTER = re.compile(r"(?:^|[/_])(?:train|runner|run)\w*\.(?:py|sh)$")
_GIT_OPTS_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def _split_doc_spec(spec: str) -> tuple[str, str | None]:
    if "#" in spec:
        doc_part, anchor = spec.split("#", 1)
        clean_anchor = anchor.strip()
        return doc_part.strip(), (clean_anchor or None)
    return spec.strip(), None


def parse_map(project_dir: str | Path) -> list[tuple[str, str, list[str]]]:
    try:
        root = Path(project_dir)
        source = root / "AGENTS.md"
        if not source.exists():
            source = root / "CLAUDE.md"
        section = re.split(r"^##\s+.*문서 지도.*$", source.read_text(), flags=re.M)[1]
        section = re.split(r"^##\s+", section, maxsplit=1, flags=re.M)[0]
        rows = []
        for line in section.splitlines():
            cells = [
                cell.strip().strip("`") for cell in line.strip().strip("|").split("|")
            ]
            if (
                len(cells) >= 3
                and cells[0] not in ("문서", "---")
                and not cells[0].startswith("---")
            ):
                rows.append(
                    (
                        cells[0],
                        cells[1],
                        [x.strip().strip("`") for x in cells[2].split(",")],
                    )
                )
        return rows
    except (OSError, IndexError, ValueError):
        return []


def project_root(directory: str | Path) -> Path:
    """Find the project above a working directory, never HOME or anything above it."""
    start = Path(directory).resolve()
    home = Path.home().resolve()
    for candidate in (start, *start.parents):
        if candidate == home or candidate in home.parents:
            break
        if any((candidate / name).exists() for name in (".git", *_RULES)):
            return candidate
    return start


def _status_file(root: Path) -> Path | None:
    """The journal lives in the main checkout when the project is a linked worktree."""
    roots = [root]
    try:
        link = (root / ".git").read_text().removeprefix("gitdir:").strip()
        gitdir = (root / link).resolve()
        common = (gitdir / (gitdir / "commondir").read_text().strip()).resolve()
        roots.insert(0, common.parent)
    except OSError:
        pass
    for candidate in roots:
        path = candidate / ".claude/current_status.md"
        if path.is_file():
            return path
    return None


def default_docs(root: Path) -> list[tuple[str, str, list[str]]]:
    """Documents every project is expected to have, used without a document map."""
    rows = []
    status = _status_file(root)
    if status:
        name = (
            status.relative_to(root).as_posix()
            if status.is_relative_to(root)
            else str(status)
        )
        rows.append((name, "현재 작업의 목적·범위·상태", [_LONG]))
    rules = next((name for name in _RULES if (root / name).is_file()), None)
    if rules:
        rows.append((rules, "프로젝트 규칙", [_LONG]))
    return rows


def documents(root: Path) -> tuple[list[tuple[str, str, list[str]]], bool]:
    """Return the map rows and whether the defaults had to stand in for them."""
    rows = parse_map(root)
    if any(_LONG in triggers for _, _, triggers in rows):
        return rows, False
    # A scratch folder is no project, so it is not missing a map.
    project = any((root / name).exists() for name in (".git", *_RULES))
    return rows + default_docs(root), project and not rows


def _codex_limit() -> int:
    """Codex cuts project instructions after this many bytes."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        value = tomllib.loads((home / "config.toml").read_text())
        return int(value.get("project_doc_max_bytes", 32 * 1024))
    except (OSError, ValueError, TypeError):
        return 32 * 1024


def _auto_loaded(root: Path, agent: str) -> str | None:
    """Text of the rules the CLI itself puts into the context of a new session."""
    try:
        if agent == "claude":
            # Claude reads AGENTS.md by itself only where there is no CLAUDE.md.
            names = ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md", "AGENTS.md")
            name = next((x for x in names if (root / x).is_file()), None)
            if not name:
                return None
            text = (root / name).read_text()
            if re.search(r"(?m)^\s*(?:[-*]\s+)?@(?:\./)?AGENTS\.md\s*$", text):
                return (root / "AGENTS.md").read_text()
            return text
        if agent == "codex":
            data = (root / "AGENTS.md").read_bytes()
            return data.decode() if len(data) <= _codex_limit() else None
    except (OSError, ValueError):
        pass
    return None


def _auto_loaded_paths(root: Path, agent: str) -> set[str]:
    """Resolved rule files the CLI automatically loaded into session context."""
    loaded = _auto_loaded(root, agent)
    if loaded is None:
        return set()
    paths: set[str] = set()
    try:
        if agent == "claude":
            names = ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md", "AGENTS.md")
            chosen = next((x for x in names if (root / x).is_file()), None)
            if chosen:
                first = (root / chosen).resolve()
                paths.add(str(first))
                text = first.read_text()
                if re.search(r"(?m)^\s*(?:[-*]\s+)?@(?:\./)?AGENTS\.md\s*$", text):
                    agents = (root / "AGENTS.md").resolve()
                    if agents.is_file():
                        paths.add(str(agents))
        for rule_name in _RULES:
            candidate = (root / rule_name).resolve()
            if candidate.is_file() and candidate.read_text() == loaded:
                paths.add(str(candidate))
    except OSError:
        pass
    return paths


def _state(session: str) -> Path:
    root = Path(os.environ.get("TH_WATCH_DIR") or Path.home() / ".team-harness")
    return (
        root
        / "state"
        / "doc_reminders"
        / (hashlib.sha256(session.encode()).hexdigest() + ".json")
    )


def _reads(session: str) -> Path:
    return _state(session).with_suffix(".reads.json")


def _gate_state_path(session: str) -> Path:
    return _state(session).with_suffix(".gate.json")


def _ledger_path() -> Path:
    return _state("_ledger").parent / "rule_ledger.jsonl"


def _load_gate_state(session: str) -> dict:
    try:
        data = json.loads(_gate_state_path(session).read_text())
        if isinstance(data, dict):
            return data
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _save_gate_state(session: str, data: dict) -> None:
    path = _gate_state_path(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False))


def reset(session: str) -> None:
    for path in (_state(session), _reads(session)):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    if not session:
        return
    try:
        gate_state = _load_gate_state(session)
        gate_state["shown_outline_hash"] = None
        gate_state["records"] = {}
        gate_state["compacted_at_ns"] = time.time_ns()
        _save_gate_state(session, gate_state)
    except OSError:
        pass


def _hook_reads(session: str, *, min_mtime_ns: int = 0) -> dict:
    """Files opened with Claude's Read tool, recorded by the global reread hook."""
    safe = "".join(c for c in session if c.isalnum() or c in "-_")[:80]
    try:
        path = Path.home() / ".claude/hooks/state" / f"reads-{safe}.json"
        if min_mtime_ns and path.stat().st_mtime_ns < min_mtime_ns:
            return {}
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_ranges_map(session: str) -> dict[str, list[list[int]]]:
    try:
        raw = json.loads(_reads(session).read_text())
        if isinstance(raw, list):  # Pre-gate state migration.
            return {str(item): [[1, 10**9]] for item in raw}
        return {
            key: [[int(a), int(b)] for a, b in ranges] for key, ranges in raw.items()
        }
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _save_read_ranges(session: str, mapping: dict[str, list[list[int]]]) -> None:
    if not mapping:
        return
    path = _reads(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(mapping, ensure_ascii=False))


def _merge_range(
    mapping: dict[str, list[list[int]]], file_key: str, start: int, end: int
) -> None:
    if end < start:
        return
    s = max(1, int(start))
    e = max(s, int(end))
    existing = mapping.setdefault(file_key, [])
    if [s, e] not in existing:
        existing.append([s, e])


def _noted(session: str) -> set[str]:
    return set(_read_ranges_map(session).keys())


def _is_approval_only(text: str) -> bool:
    lowered = text.lower()
    compact = "".join(
        ch for ch in lowered if not ch.isspace() and unicodedata.category(ch)[0] != "P"
    )
    if not compact or len(compact) > 200:
        return not compact
    return re.fullmatch("(?:" + "|".join(_APPROVALS) + ")+", compact) is not None


def _is_new_prompt(prompt: str) -> bool:
    if not prompt or not prompt.strip():
        return False
    cleaned = re.sub(
        r"<(?:task-notification|system-reminder)\b[^>]*>[\s\S]*?</(?:task-notification|system-reminder)>",
        " ",
        prompt,
        flags=re.I,
    ).strip()
    if not cleaned:
        return False
    cleaned = re.sub(r"(?m)^\[SYSTEM NOTIFICATION[^\n]*(?:\n|$)", "", cleaned).strip()
    if (
        cleaned.endswith(("?", "？"))
        or len(cleaned) <= 3
        or (
            len(cleaned) <= 25
            and re.search(r"이어서|계속|그대로|하던|ㄱㄱ|진행해", cleaned)
        )
        or cleaned in ("보고", "예상시간", "상태")
        or cleaned.startswith(("<command-", "[Request interrupted"))
    ):
        return False
    return not _is_approval_only(cleaned)


def note_prompt(session: str, prompt: str) -> bool:
    """Record a UserPromptSubmit turn; increment prompt number only on new instructions."""
    if (
        os.environ.get("TH_ROLE") == "worker"
        or os.environ.get("TH_DOC_GATE") == "0"
        or not session
    ):
        return False
    try:
        state = _load_gate_state(session)
        state["prompt_seen"] = True
        if not _is_new_prompt(prompt):
            _save_gate_state(session, state)
            return False
        state["prompt_id"] = int(state.get("prompt_id", 0)) + 1
        _save_gate_state(session, state)
        return True
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _outline_docs(root: Path) -> list[tuple[Path, str, list[str]]]:
    rows = parse_map(root)
    docs: dict[Path, tuple[str, list[str]]] = {}
    if not rows:
        rows = [(str(p), "루트 문서", []) for p in sorted(root.glob("*.md"))]
        status = _status_file(root)
        if status:
            rows.append((str(status), "현재 작업의 목적·범위·상태", []))
    for spec, role, triggers in rows:
        name, anchor = _split_doc_spec(spec)
        candidate = root / name
        paths = sorted(candidate.rglob("*.md")) if candidate.is_dir() else [candidate]
        for path in paths:
            path = path.resolve()
            if not path.is_file():
                continue
            label = (
                path.relative_to(root).as_posix()
                if path.is_relative_to(root)
                else str(path)
            )
            meta = f"{role} (읽을 때: {', '.join(triggers)})"
            if anchor:
                meta = f"#{anchor} — {meta}"
            docs.setdefault(path, (label, []))[1].append(meta)
    return [(p, label, meta) for p, (label, meta) in docs.items()]


def _extract_headings(
    text: str,
) -> tuple[list[tuple[int, int, int, str, str]], set[int]]:
    """Extract (#..###) headings outside fenced code blocks and all heading line numbers."""
    lines = text.splitlines()
    total = max(1, len(lines))
    raw_items: list[tuple[int, int, str, str]] = []
    heading_lines: set[int] = set()
    in_fence: str | None = None

    for line_no, line in enumerate(lines, start=1):
        fence_match = re.match(r"^\s*(`{3,}|~{3,})", line)
        if in_fence is None:
            if fence_match:
                in_fence = fence_match.group(1)
                continue
        else:
            marker = in_fence[0]
            if re.match(rf"^\s*{re.escape(marker)}{{{len(in_fence)},}}\s*$", line):
                in_fence = None
            continue

        match = re.match(r"^\s{0,3}(#{1,6})\s+(.+?)\s*$", line)
        if not match:
            continue
        heading_lines.add(line_no)
        level = len(match.group(1))
        if level <= 3:
            clean = re.sub(r"\s+#+\s*$", "", match.group(2)).strip()
            raw_items.append((level, line_no, f"{'#' * level} {clean}", clean))

    headings: list[tuple[int, int, int, str, str]] = []
    for idx, (level, start, display, clean) in enumerate(raw_items):
        end = total
        for later_level, later_start, _, _ in raw_items[idx + 1 :]:
            if later_level <= level:
                end = max(start, later_start - 1)
                break
        headings.append((level, start, end, display, clean))
    return headings, heading_lines


def outline(root: str | Path) -> str:
    """Show compact headings, trimming the largest documents first when needed."""
    try:
        base = Path(root)
        rows = parse_map(base)
        if (
            not rows
            and not any((base / name).exists() for name in (".git", *_RULES))
            and not list(base.glob("*.md"))
        ):
            base = project_root(base)
            rows = parse_map(base)
        mapped = bool(rows)
        if not rows:
            rows = [(str(p), "루트 문서", []) for p in sorted(base.glob("*.md"))]
            status = _status_file(base)
            if status:
                rows.append((str(status), "현재 작업의 목적·범위·상태", []))
        docs: dict[Path, tuple[str, str, list, bool]] = {}
        # Explicit map entries win over expanded directory entries.
        rows = sorted(
            rows, key=lambda row: (base / _split_doc_spec(row[0])[0]).is_dir()
        )
        for spec, role, triggers in rows:
            if mapped and not any(triggers):
                continue
            name, _ = _split_doc_spec(spec)
            candidate = base / name
            directory = candidate.is_dir()
            for path in sorted(candidate.rglob("*.md")) if directory else [candidate]:
                path = path.resolve()
                if path in docs or not path.is_file():
                    continue
                label = (
                    path.relative_to(base).as_posix()
                    if path.is_relative_to(base)
                    else str(path)
                )
                try:
                    headings, _ = _extract_headings(path.read_text(errors="replace"))
                except OSError:
                    continue
                if directory:
                    headings = headings[:1]
                meta = f"{role[:60]} ({', '.join(triggers)})" if triggers else role[:60]
                docs[path] = (label, meta, headings, directory)

        kept = {path: list(data[2]) for path, data in docs.items()}
        reduced: set[Path] = set()

        def render() -> str:
            lines = []
            for path, (label, meta, _, directory) in docs.items():
                if directory:
                    first = kept[path][0] if kept[path] else None
                    lines.append(
                        f"[{label}] {first[3][:45]}" if first else f"[{label}]"
                    )
                    continue
                lines.append(f"[{label}] {meta}".rstrip())
                lines.extend(
                    f"{start} {display[:45]}" for _, start, _, display, _ in kept[path]
                )
                if path in reduced:
                    lines.append("grep -n으로 더 찾으세요.")
            return "\n".join(lines)

        result = render()
        while len(result) > _OUTLINE_LIMIT:
            candidates = [
                path
                for path in docs
                if not docs[path][3] and any(h[0] > 1 for h in kept[path])
            ]
            if not candidates:
                break
            path = max(
                candidates, key=lambda p: sum(len(h[3][:45]) + 8 for h in kept[p])
            )
            depth = max(h[0] for h in kept[path])
            index = next(
                i
                for i in range(len(kept[path]) - 1, -1, -1)
                if kept[path][i][0] == depth
            )
            del kept[path][index]
            reduced.add(path)
            result = render()
        if len(result) > _OUTLINE_LIMIT:
            suffix = "\ngrep -n으로 더 찾으세요."
            result = result[: _OUTLINE_LIMIT - len(suffix)].rsplit("\n", 1)[0] + suffix
        return result
    except OSError:
        return ""


def _docs_fingerprint(root: Path) -> str:
    items = []
    for full_path, rel_path, meta_list in _outline_docs(root):
        try:
            st = full_path.stat()
            items.append([rel_path, st.st_mtime_ns, st.st_size, meta_list])
        except OSError:
            items.append([rel_path, 0, 0, meta_list])
    encoded = json.dumps(items, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _segments(command: str) -> list[list[str]]:
    """Split shell text into simple commands; here-document bodies are data."""
    lines = []
    ends: list[str] = []
    for line in command.replace("\\\n", " ").splitlines():
        if ends:
            if line.strip() == ends[0]:
                ends.pop(0)
            continue
        ends = re.findall(r"(?<!<)<<-?\s*[\"']?(\w+)", line)
        lines.append(line)
    # `2>&1` and `&>file` are redirections, not background operators.
    text = re.sub(r"\d*>&(?:\d|-)?|&>>?", " > ", "\n".join(lines))
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars=";|&()\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        tokens = re.findall(r"[;|&()\n]+|[^\s;|&()]+", text)
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token and not token.strip(";|&()\n"):
            # Keep a lone & so that a background start stays recognizable.
            if token.strip("\n") == "&":
                segments[-1].append("&")
            segments.append([])
        else:
            segments[-1].append(token)
    return [segment for segment in segments if segment]


def _program(argv: list[str]) -> tuple[list[str], bool]:
    """Drop wrappers that do not change what runs; report detaching ones."""
    detached = argv[-1] == "&"
    argv = argv[:-1] if detached else argv
    while argv:
        name = Path(argv[0]).name
        if re.match(r"^[A-Za-z_]\w*=", argv[0]) or name in (
            *("env", "exec", "command", "time", "then", "do", "else", "{", "!"),
            *("if", "while", "until"),
        ):
            argv = argv[1:]
        elif name in ("nohup", "setsid"):
            detached = True
            argv = argv[1:]
        elif name in ("timeout", "nice", "stdbuf", "ionice"):
            argv = argv[1:]
            while argv and (argv[0].startswith("-") or re.match(r"^\d", argv[0])):
                argv = argv[1:]
        else:
            break
    while detached and argv and argv[0].startswith("-"):
        argv = argv[1:]
    return argv, detached


def _looking(segments: list[list[str]]) -> int:
    """Return where a command stops starting work and only waits for some."""
    for start, segment in enumerate(segments):
        if segment and segment[0] in ("until", "while"):
            for later in segments[start:]:
                if _program(later)[0][:1] == ["sleep"]:
                    return start
                if later[:1] == ["done"]:
                    break
    return len(segments)


def _idle(name: str, argv: list[str], looking: bool) -> bool:
    if name in _IDLE or re.match(r"\d*[<>]|-", name):
        return True
    return looking and not any(_STARTER.search(x) for x in argv)


def long_job(
    command: str, directory: str | Path = ".", *, background: bool = False
) -> bool:
    """Tell whether a command starts detached work, whatever the script is called."""
    segments = _segments(command)
    looking = _looking(segments)
    for index, segment in enumerate(segments):
        argv, detached = _program(segment)
        if not argv:
            continue
        name = Path(argv[0]).name
        script = argv[0]
        if name in ("bash", "sh", "zsh"):
            operands = [x for x in argv[1:] if not x.startswith("-")]
            if not operands:
                continue
            if any(re.fullmatch(r"-\w*c", x) for x in argv[1:]):
                if long_job(operands[0], directory, background=detached or background):
                    return True
                continue
            script = operands[0]
            name = Path(script).name
        if name in ("th-job-start.sh", "th-job-start"):
            return True
        if name.startswith("th-") or _idle(name, argv, False):
            continue
        if detached or (background and not _idle(name, argv, index >= looking)):
            return True
        if script.endswith(".sh") and not _QUERIES.intersection(argv[1:]):
            path = Path(directory) / Path(script).expanduser()
            try:
                body = path.read_text(errors="replace") if path.is_file() else ""
            except OSError:
                body = ""
            if any(
                program and any(Path(x).name == "th-job-start.sh" for x in program[:2])
                for program in (_program(x)[0] for x in _segments(body))
            ):
                return True
    return False


def untracked(
    command: str, directory: str | Path = ".", *, background: bool = False
) -> str | None:
    """Name how a command would leave work running outside th, if it does."""
    segments = _segments(command)
    looking = _looking(segments)
    programs = [_program(segment) for segment in segments]
    waits = any(argv and argv[0] == "wait" for argv, _ in programs)
    found = None
    for index, (argv, detached) in enumerate(programs):
        if not argv:
            continue
        name = Path(argv[0]).name
        if name in ("bash", "sh", "zsh"):
            operands = [x for x in argv[1:] if not x.startswith("-")]
            if operands and any(re.fullmatch(r"-\w*c", x) for x in argv[1:]):
                inner = untracked(operands[0], directory, background=background)
                if inner == "detached":
                    return inner
                found = found or inner
                continue
            if operands:
                name = Path(operands[0]).name
        if name.startswith("th-"):
            background = False
            found = None
            continue
        if _idle(name, argv, False):
            continue
        if detached and not waits:
            return "detached"
        if background and not _idle(name, argv, index >= looking):
            found = "background"
    return found


def _reader_ranges(exe: str, argv: list[str], total: int) -> list[tuple[int, int]]:
    if exe == "sed":
        ranges = re.findall(r"(?<![\d+])(\d+)(?:,(\d+|\$))?p", " ".join(argv[1:]))
        return [(int(a), total if b == "$" else int(b or a)) for a, b in ranges]
    count = 10
    plus = False
    for i, arg in enumerate(argv[1:], 1):
        match = re.fullmatch(r"(?:-n|--lines=)([+-]?\d+)|-(\d+)|(\+\d+)", arg)
        value = (
            argv[i + 1]
            if arg in ("-n", "--lines") and i + 1 < len(argv)
            else next((g for g in match.groups() if g), "")
            if match
            else ""
        )
        if re.fullmatch(r"[+-]?\d+", value):
            count, plus = int(value), value.startswith("+")
    if exe == "head":
        return [(1, min(total, count if count >= 0 else total + count))]
    if exe == "tail":
        return [(count if plus else max(1, total - abs(count) + 1), total)]
    return [(1, total)]


def _collect_command_reads(
    project_dir: str | Path, command: str
) -> dict[str, list[list[int]]]:
    cwd = Path(project_dir).resolve()
    root = project_root(cwd)
    candidates = {p for p, _, _ in _outline_docs(root)}
    candidates.update(
        (root / _split_doc_spec(spec)[0]).resolve() for spec, _, _ in documents(root)[0]
    )
    collected: dict[str, list[list[int]]] = {}
    for pipeline in _read_pipelines(command):
        if any(
            Path(part[0]).name != "cut"
            or any(a.startswith(">") or a in ("-s", "--only-delimited") for a in part)
            for part in pipeline[1:]
        ):
            continue
        argv = pipeline[0]
        exe = Path(argv[0]).name
        if exe not in _READERS or any(a.startswith(">") for a in argv):
            continue
        # Only direct file operands count; pipes never imply an unfiltered read.
        for token in argv[1:]:
            path = (cwd / Path(token).expanduser()).resolve()
            if path not in candidates or not path.is_file():
                continue
            total = len(path.read_text().splitlines())
            for start, end in _reader_ranges(exe, argv, total):
                _merge_range(collected, str(path), start, end)
    return collected


def _read_pipelines(command: str) -> list[list[list[str]]]:
    """Group simple commands by unquoted pipe; separate unrelated commands."""
    lexer = shlex.shlex(command, posix=False, punctuation_chars=";|&()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return []
    pipelines: list[list[list[str]]] = []
    pipeline: list[list[str]] = []
    part: list[str] = []
    for token in [*tokens, ";"]:
        if token and not token.strip(";|&()\n"):
            if part:
                argv, _ = _program(part)
                if argv:
                    pipeline.append(argv)
                part = []
            if token != "|" and pipeline:
                pipelines.append(pipeline)
                pipeline = []
        else:
            if token[:1] in ('"', "'"):
                token = shlex.split(token)[0]
            part.append(token)
    return pipelines


def _shell_programs(command: str) -> list[list[str]]:
    programs = []
    for segment in _segments(command):
        argv, _ = _program(segment)
        if not argv:
            continue
        if Path(argv[0]).name in ("bash", "sh", "zsh"):
            operands = [a for a in argv[1:] if not a.startswith("-")]
            if not operands:
                continue
            if any(re.fullmatch(r"-\w*c", a) for a in argv[1:]):
                programs.extend(_shell_programs(operands[0]))
                continue
            argv = operands
        programs.append(argv)
    return programs


def note_reads(project_dir: str | Path, command: str, session: str) -> None:
    """Remember documents and line ranges a shell command opens."""
    if not session or not command:
        return
    try:
        newly_read = _collect_command_reads(project_dir, command)
        if not newly_read:
            return
        current = _read_ranges_map(session)
        for key, ranges in newly_read.items():
            for rs, re_ in ranges:
                _merge_range(current, key, rs, re_)
        _save_read_ranges(session, current)
    except (OSError, ValueError, TypeError):
        pass


def note_read_tool(project_dir: str | Path, tool_input: dict, session: str) -> None:
    if not session:
        return
    try:
        path = (
            Path(project_dir) / Path(tool_input["file_path"]).expanduser()
        ).resolve()
        if not path.is_file():
            return
        start = max(1, int(tool_input.get("offset") or 1))
        end = start + int(tool_input["limit"]) - 1 if tool_input.get("limit") else 10**9
        current = _read_ranges_map(session)
        _merge_range(current, str(path), start, end)
        _save_read_ranges(session, current)
    except (OSError, ValueError, TypeError, KeyError):
        return


def _opened_ranges(
    root: Path, session: str, agent: str
) -> dict[str, list[tuple[int, int]]]:
    gate_state = _load_gate_state(session)
    min_mtime = int(gate_state.get("compacted_at_ns") or 0)
    opened: dict[str, list[tuple[int, int]]] = {}

    for key, ranges in _read_ranges_map(session).items():
        opened.setdefault(key, []).extend((int(r[0]), int(r[1])) for r in ranges)
    for raw_key in _hook_reads(session, min_mtime_ns=min_mtime):
        try:
            parsed = json.loads(raw_key)
            path_str = str(Path(parsed[0]).resolve(strict=False))
            raw_off = parsed[1] if len(parsed) > 1 else None
            raw_lim = parsed[2] if len(parsed) > 2 else None
            rs = max(1, int(raw_off)) if isinstance(raw_off, int) else 1
            re_ = rs + max(1, int(raw_lim)) - 1 if isinstance(raw_lim, int) else 10**9
            opened.setdefault(path_str, []).append((rs, re_))
        except (ValueError, TypeError, IndexError):
            continue
    for auto_path in _auto_loaded_paths(root, agent):
        opened.setdefault(auto_path, []).append((1, 10**9))
    return opened


def _extract_th_rule_invocations(command: str) -> list[list[str]]:
    calls = []
    for argv in _shell_programs(command):
        if Path(argv[0]).name not in ("th-rule.sh", "th-rule"):
            continue
        args = argv[1:]
        # _segments replaces a terminal 2>&1 with a bare redirect marker.
        if args and args[-1] == ">":
            args = args[:-1]
        calls.append(args)
    return calls


def _known_titles_and_docs(root: Path) -> list[str]:
    return [
        title
        for path, _, _ in _outline_docs(root)
        for _, _, _, _, title in _extract_headings(path.read_text())[0]
    ]


def _has_quotable_body(root: Path) -> bool:
    for path, _, _ in _outline_docs(root):
        text = path.read_text()
        _, headings = _extract_headings(text)
        body = "\n".join(
            line for i, line in enumerate(text.splitlines(), 1) if i not in headings
        )
        if len(_norm_quote(body)) >= 12:
            return True
    return False


def _norm_quote(text: str) -> str:
    return _norm_ws(text.replace("*", "").replace("`", ""))


def _validate_rule_args(
    args: list[str], root: Path, cwd: Path, session: str, agent: str
) -> tuple[list[dict], str | None]:
    if not args:
        return [], "th-rule.sh 거부: 기록할 인자가 없습니다"
    docs = {p: rel for p, rel, _ in _outline_docs(root)}
    opened = _opened_ranges(root, session, agent)
    validated = []
    errors = []
    for index, raw in enumerate(args, 1):
        try:
            loc, sep, remainder = raw.partition("|")
            quote, sep2, application = remainder.rpartition("|")
            if not sep or not sep2:
                raise ValueError(
                    "파일:시작-끝 | 원문 인용 | 이 작업에 적용할 점 형식이 필요합니다"
                )
            loc, quote, application = (
                part.strip().strip("`") for part in (loc, quote, application)
            )
            quote_norm, app_norm = _norm_quote(quote), _norm_quote(application)
            if len(_norm_ws(application)) < 10 or app_norm == quote_norm:
                raise ValueError("적용할 점은 10자 이상이며 인용과 달라야 합니다")
            item: dict = {
                "kind": "none",
                "target": loc,
                "quote": quote,
                "application": application,
            }
            if loc.replace(" ", "") == "해당없음":
                titles = set(_known_titles_and_docs(root))
                needed = min(2, len(titles))
                if needed and len({t for t in titles if t in quote}) < needed:
                    raise ValueError(
                        f"해당 없음에는 실제 제목 {needed}개와 이유가 필요합니다"
                    )
                if not needed and not any(
                    label in quote or path.name in quote
                    for path, label, _ in _outline_docs(root)
                ):
                    raise ValueError(
                        "해당 없음에는 살펴본 파일 이름과 이유가 필요합니다"
                    )
            else:
                match = re.fullmatch(r"(.+?):(\d+)(?:-(\d+))?", loc)
                if not match:
                    raise ValueError(
                        "위치는 파일:시작 또는 파일:시작-끝 형식이어야 합니다"
                    )
                name, first, last = match.groups()
                path = (cwd / Path(name).expanduser()).resolve()
                if path not in docs:
                    path = (root / name).resolve()
                if path not in docs:
                    raise ValueError("제목 목록 대상 문서가 아닙니다")
                lines = path.read_text().splitlines()
                start, end = int(first), int(last or first)
                if not 1 <= start <= end <= len(lines) or end - start >= 120:
                    raise ValueError("실제 줄 범위 안에서 120줄 이하로 지정하세요")
                ranges = opened.get(str(path), [])
                if not any(max(start, a) <= min(end, b) for a, b in ranges):
                    raise ValueError(
                        "이 세션에서 그 줄 범위를 실제로 열지 않았습니다. grep 결과만으로는 연 것으로 보지 않습니다. sed -n 'A,Bp' 파일 로 여세요"
                    )
                _, headings = _extract_headings("\n".join(lines))
                body = _norm_quote(
                    "\n".join(
                        lines[i - 1] for i in range(start, end + 1) if i not in headings
                    )
                )
                if (
                    len(quote_norm) < 12
                    or quote_norm not in body
                    or re.match(r"^#{1,6}\s", quote)
                ):
                    visible = "\n".join(
                        f"{i}: {lines[i - 1]}"
                        for i in range(start, end + 1)
                        if any(a <= i <= b for a, b in ranges)
                    )[:200]
                    elsewhere = [
                        i
                        for i, line in enumerate(lines, 1)
                        if i not in range(start, end + 1)
                        and len(quote_norm) >= 12
                        and quote_norm in _norm_quote(line)
                    ]
                    detail = f" 열어 본 범위 본문: {visible}" if visible else ""
                    if elsewhere:
                        detail += " 같은 인용이 있는 다른 줄: " + ", ".join(
                            map(str, elsewhere)
                        )
                    raise ValueError(
                        "12자 이상의 본문을 그대로 인용하세요. 제목 줄은 인용할 수 없습니다."
                        + detail
                    )
                item.update(kind="rule", path=str(path), start=start, end=end)
            validated.append(item)
        except ValueError as error:
            errors.append(f"{index}번째 인자: {error}")
    return validated, "th-rule.sh 거부: " + "\n".join(errors) if errors else None


def _persist_records(session: str, root: Path, entries: list[dict]) -> None:
    state = _load_gate_state(session)
    prompt_key = str(int(state.get("prompt_id", 0)))
    records = state.setdefault("records", {})
    bucket = records.setdefault(prompt_key, [])
    bucket.extend(entries)
    _save_gate_state(session, state)

    ledger = _ledger_path()
    ledger.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC).isoformat()
    with ledger.open("a", encoding="utf-8") as handle:
        for item in entries:
            row = {
                "timestamp": now,
                "session": session,
                "prompt_id": int(prompt_key),
                "project": str(root),
                "kind": item["kind"],
                "target": item["target"],
                "quote": item["quote"],
                "application": item["application"],
            }
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _exempt_write_path(path: str, cwd: Path) -> bool:
    raw = Path(path).expanduser()
    raw_posix = raw.as_posix()
    if raw_posix == "/tmp" or raw_posix.startswith("/tmp/"):
        return True
    resolved = (raw if raw.is_absolute() else (cwd / raw)).resolve(strict=False)
    tmp_resolved = Path("/tmp").resolve(strict=False)
    if resolved == tmp_resolved or resolved.is_relative_to(tmp_resolved):
        return True
    home_claude = (Path.home() / ".claude").resolve(strict=False)
    if resolved == home_claude or resolved.is_relative_to(home_claude):
        return True
    parts = resolved.parts
    return ".claude" in parts and resolved.name != ".claude"


def _query_segment(segment: list[str], *, background: bool = False) -> bool:
    argv, detached = _program(segment)
    if not argv or detached or background:
        return False
    name = Path(argv[0]).name
    args = argv[1:]
    if name in ("th-job-start", "th-job-start.sh"):
        return args in (["--help"], ["-h"]) or (
            bool(args) and args[0] == "--status" and "--" not in args and len(args) <= 2
        )
    if name in ("th-launch", "th-launch.sh"):
        return args in (["--help"], ["-h"], ["--status"])
    if name == "th" and args[:1] == ["protocol"]:
        return args[1:] in (["status"], ["--status"], ["--help"], ["-h"])
    if name == "git":
        return len(args) == 2 and args[1] in ("--help", "-h", "--status")
    return args in (["--help"], ["-h"], ["--status"])


def _command_has_gated_action(
    command: str, directory: str | Path, *, background: bool = False
) -> bool:
    for segment in _segments(command):
        _, detached = _program(segment)
        if _query_segment(segment, background=background):
            continue
        program_segment = segment[:-1] if segment[-1] == "&" else segment
        for argv in _shell_programs(shlex.join(program_segment)):
            name = Path(argv[0]).name
            if (
                name in ("th-launch", "th-launch.sh")
                or (name == "th" and argv[1:2] == ["protocol"])
                or _git_action(argv) in ("commit", "merge", "push")
                or long_job(
                    shlex.join(argv), directory, background=background or detached
                )
            ):
                return True
    return False


def _git_action(argv: list[str]) -> str:
    if Path(argv[0]).name != "git":
        return ""
    i = 1
    while i < len(argv):
        if argv[i] in _GIT_OPTS_WITH_ARG:
            i += 2
        elif argv[i].startswith("-"):
            i += 1
        else:
            return argv[i]
    return ""


def _is_gated_action(
    project_dir: str | Path,
    command: str,
    *,
    tool: str = "Bash",
    path: str | None = None,
    background: bool = False,
) -> bool:
    cwd = Path(project_dir).resolve()
    if tool in ("Write", "Edit") or path is not None:
        if not path or _exempt_write_path(path, cwd):
            return False
        return True
    return _command_has_gated_action(command, cwd, background=background)


def _extract_inline_task_rules(text: str) -> list[str]:
    match = re.search(r"(?m)^##\s+적용 규칙\s*$", text)
    if not match:
        return []
    rest = text[match.end() :]
    next_heading = re.search(r"(?m)^#{1,2}\s+", rest)
    section = rest[: next_heading.start()] if next_heading else rest
    items: list[str] = []
    for line in section.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("<!--"):
            continue
        stripped = re.sub(r"^(?:[-*+]|\d+\.)\s+", "", stripped).strip()
        if len(stripped) >= 2 and stripped[0] == "`" and stripped[-1] == "`":
            stripped = stripped[1:-1].strip()
        if "|" in stripped:
            items.append(stripped)
    return items


def _action_triggers(
    command: str,
    path: str | None,
    directory: str | Path,
    content: str,
    *,
    background: bool = False,
) -> set[str]:
    found = set(events(command, path, directory, background=background))
    if (
        path
        and Path(path).name == "task.md"
        and re.search(r"(?m)^\s*kind\s*:\s*experiment\s*$", content)
    ):
        found.add(_LONG)
    for argv in _shell_programs(command):
        action = _git_action(argv)
        if action:
            found.add(action)
    return found


def _missing_anchor_sections(
    root: Path,
    cwd: Path,
    records: list[dict],
    command: str,
    path: str | None,
    content: str,
    *,
    background: bool = False,
) -> list[str]:
    triggers_now = _action_triggers(command, path, cwd, content, background=background)
    relative = os.path.relpath((cwd / path).resolve(), root) if path else ""
    missing = []
    for spec, _, triggers in parse_map(root):
        name, anchor = _split_doc_spec(spec)
        matched = any(
            t in triggers_now
            or (path and t.startswith("수정:") and fnmatch.fnmatchcase(relative, t[3:]))
            for t in triggers
        )
        if not anchor or not matched:
            continue
        full = (root / name).resolve()
        if not full.is_file():
            continue
        spans = [
            (s, e)
            for _, s, e, _, title in _extract_headings(full.read_text())[0]
            if title == anchor
        ]
        if not spans:
            continue
        if not any(
            rec.get("path") == str(full)
            and any(s <= int(rec["start"]) <= int(rec["end"]) <= e for s, e in spans)
            for rec in records
        ):
            missing.append(spec)
    return missing


def _format_refusal(
    root: Path, session: str, missing_anchors: list[str] | None = None
) -> str:
    state = _load_gate_state(session)
    fp = _docs_fingerprint(root)
    parts: list[str] = []
    if state.get("shown_outline_hash") != fp:
        outline_text = outline(root)
        if outline_text:
            parts.append(outline_text)
            state["shown_outline_hash"] = fp
            _save_gate_state(session, state)
    if missing_anchors:
        parts.append(
            f"문서 지도에 지정된 필수 절({', '.join(missing_anchors)})의 적용 규칙 기록이 없습니다."
        )
    parts.append(_GATE_GUIDE)
    return "\n\n".join(parts)


def _legacy_long_job_gate(
    project_dir: str | Path,
    command: str,
    session: str,
    *,
    agent: str = "claude",
    background: bool = False,
) -> str | None:
    if not long_job(command, project_dir, background=background):
        return None
    root = project_root(project_dir)
    rows, missing_map = documents(root)
    opened = _noted(session)
    min_mtime = int(_load_gate_state(session).get("compacted_at_ns") or 0)
    for key in _hook_reads(session, min_mtime_ns=min_mtime):
        opened.add(str(json.loads(key)[0]))
    auto_paths = _auto_loaded_paths(root, agent)
    unread = []
    for spec, description, triggers in rows:
        doc, _ = _split_doc_spec(spec)
        full = (root / doc).resolve()
        if _LONG not in triggers or not full.is_file() or str(full) in opened:
            continue
        if str(full) in auto_paths:
            continue
        unread.append(f"- cat {shlex.quote(str(full))}  ({description})")
    if not unread:
        return None
    return "\n".join(
        [
            "긴 작업을 시작하기 전에 읽을 문서를 이 세션에서 아직 읽지 않았습니다. "
            "아래 문서를 별도 명령으로 먼저 읽고, 작업이 문서의 목적·범위와 맞는지 "
            "확인한 뒤 같은 명령을 다시 실행하세요.",
            *unread,
            *([_NO_MAP] if missing_map else []),
        ]
    )


def gate(
    project_dir: str | Path,
    command: str = "",
    session: str = "",
    *,
    agent: str = "claude",
    background: bool = False,
    tool: str = "Bash",
    path: str | None = None,
    content: str = "",
) -> str | None:
    """Validate `th-rule.sh` entries and refuse gated actions without recorded rules."""
    if (
        os.environ.get("TH_ROLE") == "worker"
        or os.environ.get("TH_DOC_GATE") == "0"
        or not session
    ):
        return None
    try:
        cwd = Path(project_dir).resolve()
        root = project_root(cwd)

        if tool == "Bash" and command:
            rule_calls = _extract_th_rule_invocations(command)
            if rule_calls:
                all_entries: list[dict] = []
                errors = []
                for rule_args in rule_calls:
                    validated, err = _validate_rule_args(
                        rule_args, root, cwd, session, agent
                    )
                    all_entries.extend(validated)
                    if err:
                        errors.append(err)
                if all_entries:
                    _persist_records(session, root, all_entries)
                if errors:
                    return "\n".join(errors)

        legacy = (
            _legacy_long_job_gate(
                cwd, command, session, agent=agent, background=background
            )
            if tool == "Bash"
            else None
        )
        state = _load_gate_state(session)
        prompt_id = int(state.get("prompt_id", 0))
        if prompt_id == 0 and not state.get("prompt_seen"):
            return legacy

        if not _is_gated_action(
            cwd, command, tool=tool, path=path, background=background
        ):
            segments = _segments(command) if tool == "Bash" else []
            if segments and all(
                _query_segment(segment, background=background) for segment in segments
            ):
                return None
            return legacy
        if not _has_quotable_body(root):
            return legacy
        records = list(state.get("records", {}).get(str(prompt_id), []))
        if path and Path(path).name == "task.md" and content:
            inline_items = _extract_inline_task_rules(content)
            if inline_items:
                validated, err = _validate_rule_args(
                    inline_items, root, cwd, session, agent
                )
                if err:
                    return (
                        f"task.md의 '## 적용 규칙' 절이 올바르지 않습니다: {err}\n\n"
                        + _format_refusal(root, session)
                    )
                _persist_records(session, root, validated)
                records.extend(validated)

        if not records:
            return "\n\n".join(filter(None, (_format_refusal(root, session), legacy)))

        missing = _missing_anchor_sections(
            root, cwd, records, command, path, content, background=background
        )
        if missing:
            return "\n\n".join(
                filter(None, (_format_refusal(root, session, missing), legacy))
            )
        return legacy
    except (OSError, ValueError, TypeError, AttributeError, IndexError):
        return None


def reminders(
    project_dir: str | Path,
    trigger_event: str,
    session_id: str,
    path: str | None = None,
    *,
    command: str = "",
    tool: str = "",
    background: bool = False,
) -> list[str]:
    if os.environ.get("TH_ROLE") == "worker":
        return []
    try:
        if (
            os.environ.get("TH_DOC_GATE") != "0"
            and session_id
            and int(_load_gate_state(session_id).get("prompt_id", 0)) > 0
            and (tool or command)
            and _is_gated_action(
                project_dir,
                command,
                tool=tool or ("Write" if path else "Bash"),
                path=path,
                background=background,
            )
        ):
            return []
        root = project_root(project_dir)
        state = _state(session_id)
        try:
            seen = set(json.loads(state.read_text()))
        except (OSError, ValueError, TypeError):
            seen = set()
        min_mtime = int(_load_gate_state(session_id).get("compacted_at_ns") or 0)
        reads = _hook_reads(session_id, min_mtime_ns=min_mtime)
        noted = _noted(session_id)
        output = []
        rows, missing_map = documents(root)
        if missing_map and trigger_event == _LONG and _NO_MAP not in seen:
            output.append(_NO_MAP)
            seen.add(_NO_MAP)
        for spec, description, triggers in rows:
            doc, _ = _split_doc_spec(spec)
            matched = trigger_event in triggers
            if trigger_event == "수정" and path:
                target = Path(path)
                target = target if target.is_absolute() else root / target
                try:
                    relative = target.resolve().relative_to(root).as_posix()
                except ValueError:
                    relative = ""
                matched = any(
                    t.startswith("수정:") and fnmatch.fnmatchcase(relative, t[3:])
                    for t in triggers
                )
            if not matched or spec in seen or doc in seen:
                continue
            full = (root / doc).resolve()
            try:
                stat = full.stat()
                fingerprint = [stat.st_mtime_ns, stat.st_size]
                already_read = any(
                    json.loads(key)[0] == str(full) and value == fingerprint
                    for key, value in reads.items()
                )
            except (OSError, ValueError, TypeError, IndexError):
                already_read = False
            if already_read or str(full) in noted:
                continue
            output.append(f"먼저 읽을 문서({trigger_event}): {doc} — {description}")
            seen.add(doc)
        if output:
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(json.dumps(sorted(seen), ensure_ascii=False))
        return output
    except (OSError, ValueError, TypeError, AttributeError):
        return []


def events(
    command: str,
    path: str | None = None,
    directory: str | Path = ".",
    *,
    background: bool = False,
) -> list[str]:
    result = []
    if path:
        result.append("수정")
        if Path(path).name == "task.md":
            result.append("지시서")
            try:
                if re.search(
                    r"^\s*kind\s*:\s*experiment\s*$", Path(path).read_text(), re.M
                ):
                    result.append("실험")
            except OSError:
                pass
    if re.search(r"\bgit\s+(?:-[^\s]+\s+)*(?:push|merge)\b", command):
        result.append("push")
    if re.search(r"\bth-launch(?:\.sh)?\b", command):
        result.append("지시서")
    if re.search(r"\bth\s+protocol\b", command):
        result.append("th protocol")
    # A foreground experiment is only announced: `python experiments/plot.py` is short.
    if (
        long_job(command, directory, background=background)
        or classify(command) == "experiment"
    ):
        result.append(_LONG)
    return result


def session_start(project_dir: str, payload: dict) -> None:
    if os.environ.get("TH_ROLE") == "worker":
        return
    if payload.get("source") == "compact":
        reset(str(payload.get("session_id", "")))
    if payload.get("source") in ("startup", "compact"):
        rows, missing_map = documents(project_root(project_dir))
        for doc, _, triggers in rows[:15]:
            print(f"{doc}: {', '.join(triggers)}")
        if missing_map:
            print(_NO_MAP)


if __name__ == "__main__":
    try:
        session_start(sys.argv[1], json.load(sys.stdin))
    except (OSError, ValueError, IndexError):
        pass
