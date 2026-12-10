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
from team_harness.failure_gate import note_lookup_output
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


def test_echo_th_why_does_not_record_output(project: Path) -> None:
    task = fail(project)
    note_lookup_output(f"cat notes.txt; echo th-why {task}", f"작업: {task}", "s")
    assert gate(project, RERUN, "s")


def test_mixed_output_does_not_record_other_task(project: Path) -> None:
    task = fail(project)
    note_lookup_output("cat x; th-why.sh other", f"작업: {task}", "s")
    assert gate(project, RERUN, "s")


@pytest.mark.parametrize(
    ("command", "recorded"),
    [
        ("echo 'th-why job'", False),
        ("echo job # th-why job", False),
        ("echo job\n/path/th-why.sh job", True),
        ("echo job # comment\nth-why job", True),
        ("echo job && th-why.sh job", True),
    ],
)
def test_lookup_output_command_boundaries(
    project: Path, command: str, recorded: bool
) -> None:
    task = fail(project)
    note_lookup_output(command, f"작업: {task}", "s")
    assert (gate(project, RERUN, "s") is None) is recorded


def test_grouped_actual_lookups_release_only_read_failures(project: Path) -> None:
    from team_harness.state_index import SCHEMA

    tasks = [fail(project, name) for name in ("v5_job2", "v5_job", "cont2")]
    with sqlite3.connect(os.environ["TH_WATCH_DIR"] + "/th.db") as db:
        db.executescript(SCHEMA)
        for task in tasks:
            db.execute(
                "INSERT INTO tasks(task, task_key) VALUES (?, ?)",
                (task, Path(task).name),
            )
    command = 'for d in v5_job2 v5_job cont2; do th-why.sh "runs/$d" | head -6 | cut -c1-200; done'
    note_lookups(project, command, "grouped")
    assert gate(project, RERUN, "grouped")
    env = {
        **os.environ,
        "TH_SESSION_KEY": "grouped",
        "PATH": f"{HOOK.parents[1]}:{os.environ['PATH']}",
    }
    subprocess.run(
        command,
        shell=True,
        cwd=project,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert gate(project, RERUN, "grouped") is None
    fail(project, "unread")
    assert gate(project, RERUN, "grouped")


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_post_hook_records_real_output_with_hook_session(
    project: Path, agent: str
) -> None:
    task = fail(project)
    payload = {
        "hook_event_name": "PostToolUse",
        "session_id": "hook-session",
        "tool_use_id": "1",
        "cwd": str(project),
        "tool_name": "Bash",
        "tool_input": {"command": 'for d in job; do th-why.sh "runs/$d"; done'},
        "tool_response": {"stdout": f"작업: {task}\n상태: failed\n"},
    }
    subprocess.run(
        [sys.executable, str(HOOK), *(["--codex"] if agent == "codex" else [])],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
        env={**os.environ, "TH_HARNESS_SRC": str(HOOK.parents[2] / "src")},
    )
    assert gate(project, RERUN, "hook-session") is None
    assert gate(project, RERUN, "other-session")
