"""On-demand reminders from the project's document map."""

import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tomllib

from team_harness.exec_map import classify

_RULES = ("AGENTS.md", "CLAUDE.md")
_LONG = "실험"
_NO_MAP = (
    "경고: 이 프로젝트의 AGENTS.md/CLAUDE.md에 '## 문서 지도' 표가 없어 "
    "기본 문서만 알립니다."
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
        name = str(status.relative_to(root)) if root in status.parents else str(status)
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


def _state(session: str) -> Path:
    root = Path(os.environ.get("TH_WATCH_DIR") or Path.home() / ".team-harness")
    return (
        root
        / "state"
        / "doc_reminders"
        / (hashlib.sha256(session.encode()).hexdigest() + ".json")
    )


def reset(session: str) -> None:
    for path in (_state(session), _reads(session)):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _reads(session: str) -> Path:
    return _state(session).with_suffix(".reads.json")


def _hook_reads(session: str) -> dict:
    """Files opened with Claude's Read tool, recorded by the global reread hook."""
    safe = "".join(c for c in session if c.isalnum() or c in "-_")[:80]
    try:
        value = json.loads(
            (Path.home() / ".claude/hooks/state" / f"reads-{safe}.json").read_text()
        )
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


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
    """Return where a command stops starting work and only waits for some.

    `until [ -f DONE ]; do sleep 5; done; bash check.sh` waits and then looks.
    """
    for start, segment in enumerate(segments):
        if segment and segment[0] in ("until", "while"):
            for later in segments[start:]:
                if _program(later)[0][:1] == ["sleep"]:
                    return start
                if later[:1] == ["done"]:
                    break
    return len(segments)


def _idle(name: str, argv: list[str], looking: bool) -> bool:
    # Leftovers of `$(cmd 2>/dev/null)` are not programs.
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
        # `resume.sh status` asks about work that the same script could start.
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
    """Name how a command would leave work running outside th, if it does.

    "detached" work outlives its shell, so wrapping the shell cannot follow it.
    "background" work ends with its shell and can be wrapped as a whole.
    """
    segments = _segments(command)
    looking = _looking(segments)
    programs = [_program(segment) for segment in segments]
    # `a & b & wait` keeps its children, so nothing is left behind.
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
            # The launcher registers its own work; wrapping it would hide that.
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


def note_reads(project_dir: str | Path, command: str, session: str) -> None:
    """Remember documents a shell command shows, for agents without a Read tool."""
    if not session:
        return
    try:
        root = project_root(project_dir)
        rows, _ = documents(root)
        found = set()
        for segment in _segments(command):
            argv, _ = _program(segment)
            if not argv or Path(argv[0]).name not in _READERS:
                continue
            if Path(argv[0]).name == "sed" and "-n" not in argv:
                continue
            if any(x.startswith(">") for x in argv):
                continue
            for doc, _, _ in rows:
                # The tail is enough: `cd repo && cat AGENTS.md`, `cat "$D/AGENTS.md"`.
                tail = doc.split(".claude/")[-1] if ".claude/" in doc else doc
                if any(x == tail or x.endswith("/" + tail) for x in argv[1:]):
                    found.add(str((root / doc).resolve()))
        if found:
            path = _reads(session)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(sorted(found | _noted(session))))
    except (OSError, ValueError, TypeError):
        pass


def _noted(session: str) -> set[str]:
    try:
        return set(json.loads(_reads(session).read_text()))
    except (OSError, ValueError, TypeError):
        return set()


def gate(
    project_dir: str | Path,
    command: str,
    session: str,
    *,
    agent: str = "claude",
    background: bool = False,
) -> str | None:
    """Refuse detached work until this session has opened the documents for it.

    One read per context is enough; compaction starts over. Workers follow their
    brief and people in a terminal have no session, so neither is refused.
    """
    if (
        os.environ.get("TH_ROLE") == "worker"
        or os.environ.get("TH_DOC_GATE") == "0"
        or not session
    ):
        return None
    try:
        if not long_job(command, project_dir, background=background):
            return None
        root = project_root(project_dir)
        rows, missing_map = documents(root)
        opened = _noted(session)
        for key in _hook_reads(session):
            opened.add(str(json.loads(key)[0]))
        loaded = _auto_loaded(root, agent)
        unread = []
        for doc, description, triggers in rows:
            full = (root / doc).resolve()
            if _LONG not in triggers or not full.is_file() or str(full) in opened:
                continue
            if doc in _RULES and loaded is not None and full.read_text() == loaded:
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
    except (OSError, ValueError, TypeError, AttributeError, IndexError):
        return None


def reminders(
    project_dir: str | Path,
    trigger_event: str,
    session_id: str,
    path: str | None = None,
) -> list[str]:
    if os.environ.get("TH_ROLE") == "worker":
        return []
    try:
        root = project_root(project_dir)
        state = _state(session_id)
        try:
            seen = set(json.loads(state.read_text()))
        except (OSError, ValueError, TypeError):
            seen = set()
        reads = _hook_reads(session_id)
        noted = _noted(session_id)
        output = []
        rows, missing_map = documents(root)
        if missing_map and trigger_event == _LONG and _NO_MAP not in seen:
            output.append(_NO_MAP)
            seen.add(_NO_MAP)
        for doc, description, triggers in rows:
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
            if not matched or doc in seen:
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
