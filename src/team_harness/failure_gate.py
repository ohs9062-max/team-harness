"""Refuse new long work until recent failures in the project were looked up."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from datetime import UTC
import hashlib
import json
import os
from pathlib import Path
import shlex
import sqlite3

from team_harness.doc_triggers import _program
from team_harness.doc_triggers import _segments
from team_harness.doc_triggers import long_job
from team_harness.doc_triggers import project_root
from team_harness.workspace_archive import watch_dir

_WINDOW = timedelta(hours=24)
_SHOWN = 3
_MAX_REFUSALS = 2


def _state(session: str) -> Path:
    key = hashlib.sha256(session.encode()).hexdigest()
    return watch_dir() / "failure-gate" / f"{key}.json"


def _load(session: str) -> dict:
    try:
        value = json.loads(_state(session).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    return {
        name: value[name] if isinstance(value.get(name), dict) else {}
        for name in ("looked", "refused")
    }


def _save(session: str, state: dict) -> None:
    path = _state(session)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(state), encoding="utf-8")
    temporary.replace(path)


def _failures(root: Path, now: datetime) -> list[tuple[str, str, str]]:
    prefix = str(root).rstrip("/") + "/"
    uri = (watch_dir() / "th.db").resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=0.1)
    try:
        return db.execute(
            "SELECT task, max(at), detail FROM failures "
            "WHERE substr(task, 1, ?) = ? AND at >= ? AND source LIKE '%/FAILED' "
            "GROUP BY task ORDER BY max(at) DESC",
            (len(prefix), prefix, (now - _WINDOW).isoformat()),
        ).fetchall()
    finally:
        db.close()


def note_lookup(task: str, session: str) -> None:
    """Record a successfully resolved task for this session."""
    if not session:
        return
    try:
        state = _load(session)
        state["looked"][str(Path(task).resolve())] = datetime.now(UTC).isoformat()
        _save(session, state)
    except (OSError, ValueError, TypeError):
        pass


def note_lookup_output(command: str, output: object, session: str) -> None:
    """Record task paths printed by real th-why invocations in a tool result."""
    if "th-why" not in command or not isinstance(output, (str, dict)):
        return
    # Keep comment-ending newlines as command boundaries without treating quoted
    # hash characters as comments.
    chars = list(command)
    quote = ""
    escaped = False
    comment = False
    for i, char in enumerate(chars):
        if comment:
            if char == "\n":
                comment = False
            else:
                chars[i] = " "
        elif escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
        elif char in ("'", '"'):
            quote = char
        elif char == "#" and (i == 0 or command[i - 1] in " \t\r\n;|&"):
            chars[i] = " "
            comment = True
    lexer = shlex.shlex("".join(chars), posix=False, punctuation_chars=";|&\n")
    lexer.commenters = ""
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        at_start = True
        found = False
        for word in lexer:
            if word in (";", "&&", "||", "|", "\n"):
                at_start = True
            elif at_start and word in ("do", "then"):
                continue
            elif at_start:
                if word in ("th-why", "th-why.sh") or word.endswith("/th-why.sh"):
                    found = True
                    break
                at_start = False
        if not found:
            return
    except ValueError:
        return
    if isinstance(output, dict):
        output = output.get("stdout", "")
    if not isinstance(output, str):
        return
    for line in output.splitlines():
        if line.startswith("작업: /") and Path(line[4:]).name in command:
            note_lookup(line[4:], session)


def note_lookups(directory: str | Path, command: str, session: str) -> None:
    """Remember which tasks this session looked up with th-why."""
    if not session or "th-why" not in command:
        return
    try:
        state = _load(session)
        now = datetime.now(UTC).isoformat()
        for segment in _segments(command):
            argv, _ = _program(segment)
            if argv and Path(argv[0]).name in ("bash", "sh"):
                argv = argv[1:]
            if len(argv) > 1 and Path(argv[0]).name in ("th-why.sh", "th-why"):
                task = (Path(directory) / Path(argv[1]).expanduser()).resolve()
                state["looked"][str(task)] = now
        _save(session, state)
    except (OSError, ValueError, TypeError):
        pass


def gate(
    directory: str | Path, command: str, session: str, *, background: bool = False
) -> str | None:
    """Return a refusal while the newest project failures are unread.

    Reruns usually use a new folder name, so failures are matched by project.
    Each failure refuses at most twice: a broken lookup must not stop the work.
    """
    if (
        not session
        or os.environ.get("TH_ROLE") == "worker"
        or os.environ.get("TH_FAILURE_GATE") == "0"
    ):
        return None
    try:
        # Foreground scripts are mostly the diagnosis itself, so they pass.
        if not long_job(command, directory, background=background):
            return None
        rows = _failures(project_root(directory), datetime.now(UTC))
        if not rows:
            return None
        state = _load(session)
        unread = [
            (task, at, detail)
            for task, at, detail in rows[:_SHOWN]
            if state["looked"].get(task, "") < at
            and state["refused"].get(f"{task}|{at}", 0) < _MAX_REFUSALS
        ]
        if not unread:
            return None
        for task, at, _ in unread:
            key = f"{task}|{at}"
            state["refused"][key] = state["refused"].get(key, 0) + 1
        _save(session, state)
        return "\n".join(
            [
                "이 프로젝트의 최근 실패를 이 세션에서 아직 조회하지 않았습니다. "
                "아래 명령을 먼저 따로 실행해 원인과 이전 시도를 확인하고, 이번 작업에서 "
                "무엇이 달라졌는지 사용자에게 한 줄로 말한 뒤 원래 명령을 다시 실행하세요.",
                *(
                    f"- th-why.sh {shlex.quote(task)}  "
                    f"(실패: {' '.join((detail or '').split())[:120]})"
                    for task, _, detail in unread
                ),
            ]
        )
    except (OSError, ValueError, TypeError, AttributeError, IndexError, sqlite3.Error):
        return None
