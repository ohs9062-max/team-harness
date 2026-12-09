import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from team_harness.doc_triggers import long_job
from team_harness.doc_triggers import untracked

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "scripts/hooks/th-exec-pipeline.py"


@pytest.mark.parametrize(
    "command",
    [
        "nohup python fit.py > log 2>&1 &",
        "cd /x && (setsid nohup experiments/run.sh > out 2>&1 &); echo started",
        "S=$PWD/out; DISPLAY=:1 $S/app.sh --exec a.py > log < /dev/null & sleep 2; date",
        "bash -c 'python fit.py &'",
        "mkdir -p out; python prep.py > out/log 2>&1 & echo started",
    ],
)
def test_detached_work_is_found(command: str) -> None:
    assert untracked(command) == "detached"


@pytest.mark.parametrize(
    "command",
    [
        "th-job-start.sh /tmp/job -- bash run.sh",
        "J=/tmp/job; mkdir -p $J; th-job-start.sh $J -- bash run.sh; sleep 5; cat $J/STATUS",
        "git status 2>&1 | tail",
        "python a.py & python b.py & wait",
        "xdg-open picture.png &",
        "python where.py",
    ],
)
def test_tracked_and_short_work_passes(command: str) -> None:
    assert untracked(command) is None


@pytest.mark.parametrize(
    "tail", ["while true; do sleep 60; done", "until [ -f DONE ]; do sleep 30; done"]
)
def test_work_before_a_wait_is_still_work(tail: str) -> None:
    command = f"python train.py --output runs/job2 && {tail}; tail -1 STATUS"
    assert untracked(command, background=True) == "background"
    assert long_job(command, background=True)
    assert not long_job(tail, background=True)


def test_background_tool_waits_are_left_alone() -> None:
    assert untracked("python prep.py; tail log", background=True) == "background"
    for command in (
        "until [ -f DONE ]; do sleep 30; done",
        "th-inbox-wait.sh",
        "cd /x && th-inbox-wait.sh",
        "mkdir -p /j && th-job-start.sh /j --wait -- bash run.sh",
        "tail -f log",
    ):
        assert untracked(command, background=True) is None, command


def call(
    tmp_path: Path, agent: str, command: str, background: bool = False, **extra: str
) -> dict:
    payload: dict = {
        "hook_event_name": "PreToolUse",
        "session_id": "s",
        "tool_use_id": os.urandom(4).hex(),
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "permission_mode": "bypassPermissions",
        "tool_input": {"command": command, "run_in_background": background},
    }
    if agent == "agy":
        payload = {
            "hookEventName": "PreToolUse",
            "conversationId": "s",
            "cwd": str(tmp_path),
            "toolCall": {
                "id": "1",
                "name": "run_command",
                "args": {"CommandLine": command},
            },
        }
    env = {k: v for k, v in os.environ.items() if not k.startswith("TH_")}
    result = subprocess.run(
        [sys.executable, str(HOOK), *([] if agent == "claude" else [f"--{agent}"])],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
        env={
            **env,
            "TH_WATCH_DIR": str(tmp_path / "watch"),
            "TH_HARNESS_SRC": str(ROOT / "src"),
            "TH_DOC_GATE": "0",
            "TH_NO_MAINTENANCE": "1",
            **extra,
        },
    )
    return json.loads(result.stdout or "{}")


@pytest.mark.parametrize("agent", ["claude", "codex", "agy"])
def test_every_agent_is_sent_to_th(tmp_path: Path, agent: str) -> None:
    command = "nohup python fit.py > log 2>&1 &"
    output = json.dumps(call(tmp_path, agent, command), ensure_ascii=False)
    assert '"deny"' in output and "th-job-start.sh" in output
    assert "deny" not in json.dumps(call(tmp_path, agent, command, TH_INTERCEPT="0"))


def test_background_tool_really_runs_through_th(tmp_path: Path) -> None:
    command = "printf '%s\\n' \"it's fine\" > result; cat <<'X'\nline\nX\nfalse"
    output = call(
        tmp_path, "claude", f"python3 -c 'print(1)'; {command}", background=True
    )
    changed = output["hookSpecificOutput"]["updatedInput"]
    assert changed["run_in_background"] is True
    env = {k: v for k, v in os.environ.items() if not k.startswith("TH_")}
    result = subprocess.run(
        changed["command"],
        shell=True,
        executable="/bin/bash",
        cwd=tmp_path,
        text=True,
        capture_output=True,
        env={**env, "TH_WATCH_DIR": str(tmp_path / "watch"), "TH_NO_MAINTENANCE": "1"},
        timeout=60,
    )
    assert (tmp_path / "result").read_text() == "it's fine\n"
    assert result.returncode == 1 and "line" in result.stdout
    (task,) = (tmp_path / "watch/claude-jobs").iterdir()
    assert (task / "exit_code").read_text().strip() == "1"
    assert (task / "FAILED").is_file()
