import importlib.util
import json
from pathlib import Path
import sqlite3
import time

import pytest

from team_harness.exec_pipeline import _failure_recall
from team_harness.exec_pipeline import ExecEvent
from team_harness.exec_pipeline import StageResult
from team_harness.state_index import SCHEMA
from team_harness.state_recall import notification_summary


def populate(path: Path, task: Path) -> None:
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        for name, state in (
            (str(task), "failed"),
            ("/old", "failed"),
            ("/fixed", "done"),
        ):
            db.execute("INSERT INTO tasks(task,state) VALUES (?,?)", (name, state))
            db.execute(
                "INSERT INTO failures(task,attempt,at,category,detail) VALUES (?,1,datetime('now'),'기타',?)",
                (name, "command rc=1\n이유: error: broken"),
            )
        db.execute(
            "INSERT INTO coord_log(task,at,kind,text) VALUES ('/fixed',datetime('now'),'진단','fixed')"
        )


def test_recall_conditions_and_order(tmp_path: Path) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "FAILED").write_text("command rc=1\n이유: error: broken\n")
    populate(tmp_path / "th.db", task)
    event = ExecEvent(
        task=str(task),
        exit_code=1,
        env={"HOME": str(tmp_path), "TH_WATCH_DIR": str(tmp_path)},
    )
    lines = _failure_recall(event).message.splitlines()
    assert len(lines) == 3 and all(len(line) <= 300 for line in lines)
    assert (
        "참고 자료" in lines[0]
        and "/fixed · 해결됨" in lines[1]
        and "기록: fixed" in lines[1]
    )
    assert "/old · 미해결" in lines[2] and str(task) not in "\n".join(lines)
    event.exit_code = 0
    assert not _failure_recall(event).message
    event.exit_code = 1
    for detail in ("command rc=1\n", "이유: error: different\n"):
        (task / "FAILED").write_text(detail)
        assert not _failure_recall(event).message


def test_unavailable_db(tmp_path: Path) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "FAILED").write_text("이유: error: broken\n")
    event = ExecEvent(
        task=str(task),
        exit_code=1,
        env={"HOME": str(tmp_path), "TH_WATCH_DIR": str(tmp_path)},
    )
    dbpath = tmp_path / "th.db"
    assert not _failure_recall(event).message and not dbpath.exists()
    dbpath.write_text("bad database")
    assert not _failure_recall(event).message
    dbpath.unlink()
    populate(dbpath, task)
    with sqlite3.connect(dbpath) as db:
        db.execute("BEGIN EXCLUSIVE")
        start = time.monotonic()
        assert not _failure_recall(event).message
        assert time.monotonic() - start < 0.3


def test_notification_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "th.db"
    populate(path, tmp_path / "task")
    with sqlite3.connect(path) as db:
        lines = notification_summary(db, str(tmp_path / "task"), "")
    assert lines == [
        f"작업: {tmp_path / 'task'}",
        "상태: failed",
        "실패 이유: command rc=1 이유: error: broken",
    ]


@pytest.mark.parametrize(
    ("agy", "codex", "event_name"),
    [
        (False, False, "PostToolUseFailure"),
        (False, False, "PostToolUse"),
        (False, True, "PostToolUse"),
        (True, False, "PostToolUse"),
    ],
)
def test_hook_format(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agy: bool,
    codex: bool,
    event_name: str,
) -> None:
    path = Path(__file__).resolve().parents[2] / "scripts/hooks/th-exec-pipeline.py"
    spec = importlib.util.spec_from_file_location("failure_recall_hook", path)
    assert spec and spec.loader
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.delenv("TH_ROLE", raising=False)
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(
        "team_harness.proc_observer.has_ancestor_command", lambda *a, **kw: False
    )
    monkeypatch.setattr(
        hook, "run_post", lambda event: [StageResult("failure_recall", 0, "reference")]
    )
    task = tmp_path / "task"
    task.mkdir()
    (task / "exit_code").write_text("1")
    payload = {
        "hook_event_name": event_name,
        "tool_name": "Bash",
        "tool_use_id": "t",
        "session_id": "s",
    }
    state = hook.state_path(payload)
    state.parent.mkdir()
    state.write_text(ExecEvent(task=str(task)).to_json())
    actual = (
        {
            "hookEventName": event_name,
            "toolCall": {"name": "run_command", "id": "t"},
            "conversationId": "s",
        }
        if agy
        else payload
    )
    hook.main(actual, codex=codex, agy=agy)
    output = json.loads(capsys.readouterr().out)
    assert output == (
        {}
        if agy
        else {
            "hookSpecificOutput": {
                "hookEventName": event_name,
                "additionalContext": "reference",
            }
        }
    )
