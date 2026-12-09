from datetime import datetime
from datetime import timedelta
from datetime import UTC
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from team_harness.failure_gate import gate
from team_harness.failure_gate import note_lookups

HOOK = Path(__file__).resolve().parents[2] / "scripts/hooks/th-exec-pipeline.py"
RERUN = "th-job-start.sh runs/job2 -- bash run.sh"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.delenv("TH_ROLE", raising=False)
    monkeypatch.delenv("TH_FAILURE_GATE", raising=False)
    (tmp_path / "watch").mkdir()
    root = tmp_path / "other project"
    (root / ".git").mkdir(parents=True)
    with sqlite3.connect(tmp_path / "watch/th.db") as db:
        db.execute(
            "CREATE TABLE failures(task TEXT, attempt INTEGER, at TEXT, category TEXT, detail TEXT, source TEXT)"
        )
    return root


def fail(
    root: Path, name: str = "job", hours: float = 1.0, marker: str = "FAILED"
) -> str:
    task = str(root / "runs" / name)
    at = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    with sqlite3.connect(os.environ["TH_WATCH_DIR"] + "/th.db") as db:
        db.execute(
            "INSERT INTO failures VALUES (?,1,?,'기타','seam rc=3',?)",
            (task, at, f"{task}/{marker}"),
        )
    return task


def test_new_folder_is_refused_until_lookup(project: Path) -> None:
    task = fail(project)
    refusal = gate(project, RERUN, "s")
    assert refusal and task in refusal and "seam rc=3" in refusal
    note_lookups(project, f"th-why.sh '{task}'", "s")
    assert gate(project, RERUN, "s") is None
    assert gate(project, RERUN, "another session")


def test_new_failure_of_a_looked_up_task_refuses_again(project: Path) -> None:
    task = fail(project)
    note_lookups(project, f"th-why.sh '{task}'", "s")
    assert gate(project, RERUN, "s") is None
    fail(project, hours=-0.01)
    assert gate(project, RERUN, "s")


@pytest.mark.parametrize(
    "command", ["nohup python fit.py &", "python train.py &", "setsid bash run.sh"]
)
def test_direct_runs_are_refused(project: Path, command: str) -> None:
    fail(project)
    assert gate(project, command, "s")


def test_ordinary_and_unrelated_work_passes(project: Path, tmp_path: Path) -> None:
    fail(project, hours=30)
    fail(project, "review", marker="VERIFY_FAILED")
    fail(tmp_path / "other project 2")
    assert gate(project, RERUN, "s") is None
    fail(project)
    assert gate(project, "git status && tail runs/job/log", "s") is None
    assert gate(project, "python experiments/where.py", "s") is None


def test_never_blocks_forever(project: Path) -> None:
    fail(project)
    assert [bool(gate(project, RERUN, "s")) for _ in range(3)] == [True, True, False]


def test_worker_switch_and_broken_database_pass(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail(project)
    monkeypatch.setenv("TH_ROLE", "worker")
    assert gate(project, RERUN, "s") is None
    monkeypatch.delenv("TH_ROLE")
    monkeypatch.setenv("TH_FAILURE_GATE", "0")
    assert gate(project, RERUN, "s") is None
    monkeypatch.delenv("TH_FAILURE_GATE")
    Path(os.environ["TH_WATCH_DIR"], "th.db").write_text("broken")
    assert gate(project, RERUN, "s") is None


@pytest.mark.parametrize("agent", ["claude", "codex", "agy"])
def test_hook_refuses_for_every_agent(project: Path, agent: str) -> None:
    task = fail(project)

    def call(command: str) -> bool:
        if agent == "agy":
            payload = {
                "hookEventName": "PreToolUse",
                "conversationId": "s",
                "cwd": str(project),
                "toolCall": {
                    "id": "1",
                    "name": "run_command",
                    "args": {"CommandLine": command},
                },
            }
        else:
            payload = {
                "hook_event_name": "PreToolUse",
                "session_id": "s",
                "tool_use_id": "1",
                "cwd": str(project),
                "tool_name": "Bash",
                "permission_mode": "bypassPermissions",
                "tool_input": {"command": command},
            }
        args = [] if agent == "claude" else [f"--{agent}"]
        result = subprocess.run(
            [sys.executable, str(HOOK), *args],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env={
                **os.environ,
                "TH_DOC_GATE": "0",
                "TH_HARNESS_SRC": str(HOOK.parents[2] / "src"),
            },
            check=True,
        )
        return '"deny"' in result.stdout

    assert call(RERUN)
    assert not call(f"th-why.sh '{task}'")
    assert not call(RERUN)
