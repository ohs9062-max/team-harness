"""On-demand reminders from the project's document map."""

import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from team_harness.exec_map import classify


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


def _state(session: str) -> Path:
    root = Path(os.environ.get("TH_WATCH_DIR") or Path.home() / ".team-harness")
    return (
        root
        / "state"
        / "doc_reminders"
        / (hashlib.sha256(session.encode()).hexdigest() + ".json")
    )


def reset(session: str) -> None:
    try:
        _state(session).unlink(missing_ok=True)
    except OSError:
        pass


def reminders(
    project_dir: str | Path,
    trigger_event: str,
    session_id: str,
    path: str | None = None,
) -> list[str]:
    if os.environ.get("TH_ROLE") == "worker":
        return []
    try:
        root = Path(project_dir).resolve()
        state = _state(session_id)
        try:
            seen = set(json.loads(state.read_text()))
        except (OSError, ValueError, TypeError):
            seen = set()
        safe = "".join(c for c in session_id if c.isalnum() or c in "-_")[:80]
        try:
            reads = json.loads(
                (Path.home() / ".claude/hooks/state" / f"reads-{safe}.json").read_text()
            )
        except (OSError, ValueError):
            reads = {}
        output = []
        for doc, description, triggers in parse_map(root):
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
            if already_read:
                continue
            output.append(f"먼저 읽을 문서({trigger_event}): {doc} — {description}")
            seen.add(doc)
        if output:
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(json.dumps(sorted(seen), ensure_ascii=False))
        return output
    except (OSError, ValueError, TypeError, AttributeError):
        return []


def events(command: str, path: str | None = None) -> list[str]:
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
    if classify(command) == "experiment":
        result.append("실험")
    return result


def session_start(project_dir: str, payload: dict) -> None:
    if os.environ.get("TH_ROLE") == "worker":
        return
    if payload.get("source") == "compact":
        reset(str(payload.get("session_id", "")))
    if payload.get("source") in ("startup", "compact"):
        for doc, _, triggers in parse_map(project_dir)[:15]:
            print(f"{doc}: {', '.join(triggers)}")


if __name__ == "__main__":
    try:
        session_start(sys.argv[1], json.load(sys.stdin))
    except (OSError, ValueError, IndexError):
        pass
