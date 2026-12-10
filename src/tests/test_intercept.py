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


def test_looking_at_results_after_a_wait_is_not_work() -> None:
    # robot3, 2026-12-09 11:05: refused although it only waited for a running job.
    command = (
        "W=/r/outputs/runs/disk_audit2; until [ -e $W/DONE ] || [ -e $W/FAILED ] || "
        "! kill -0 $(cat $W/job.pid) 2>/dev/null || "
        "[ $(df --output=avail -BM / | tail -1 | tr -dc 0-9) -lt 2500 ]; "
        "do sleep 3; done; date; cat $W/FAILED 2>/dev/null; "
        "bash $W/verify.sh 2>&1 | tail -2; head -c 9000 $W/report.md; true"
    )
    wait = "while [ ! -f $O/DONE ]; do sleep 30; done; "
    for text in (
        command,
        wait + "$Y experiments/mapall2/zone_check.py $D",
        wait + "python3 -c 'print(1)'; pdfinfo a.pdf",
        "bash -c 'until [ -s a ]; do sleep 5; done; python show.py'",
    ):
        assert untracked(text, background=True) is None, text
        assert not long_job(text, background=True), text
    for text in (
        wait + "python train.py",
        wait + "bash experiments/x/runner_cw2.sh",
        "while read f; do python fit.py $f; done < list",
    ):
        assert untracked(text, background=True) == "background", text
        assert long_job(text, background=True), text
    assert untracked(wait + "nohup python fit.py &") == "detached"


def test_auto_mode_is_told_instead_of_rewritten(tmp_path: Path) -> None:
    def ask(command: str) -> str:
        output = call(tmp_path, "claude", command, True, mode="auto")
        return json.dumps(output, ensure_ascii=False)

    output = ask("python3 prep.py")
    assert '"deny"' in output and "--wait" in output and "updatedInput" not in output
    assert "TH_SESSION_KEY" in ask(
        "mkdir -p /j && th-job-start.sh /j --wait -- python3 prep.py"
    )
    assert "TH_SESSION_KEY" in ask("th-inbox-wait.sh")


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
    tmp_path: Path,
    agent: str,
    command: str,
    background: bool = False,
    mode: str = "bypassPermissions",
    **extra: str,
) -> dict:
    payload: dict = {
        "hook_event_name": "PreToolUse",
        "session_id": "s",
        "tool_use_id": os.urandom(4).hex(),
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "permission_mode": mode,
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
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("TH_") or k == "TH_ANCESTRY_BOUNDARY"
    }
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
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("TH_") or k == "TH_ANCESTRY_BOUNDARY"
    }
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


def test_launch_without_waiter_is_sent_back(tmp_path: Path) -> None:
    # robot3: 51 of 70 launches since 11-25 ran with no inbox waiter.
    def post(stderr: str, *args: str, command: str = "th-launch.sh /w codex /r") -> str:
        payload = {
            "hook_event_name": "PostToolUse",
            "session_id": "s",
            "tool_use_id": "t",
            "cwd": str(tmp_path),
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "tool_response": {"stdout": "", "stderr": stderr},
        }
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("TH_") or k == "TH_ANCESTRY_BOUNDARY"
        }
        return subprocess.run(
            [sys.executable, str(HOOK), *args],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=True,
            env={
                **env,
                "TH_WATCH_DIR": str(tmp_path / "watch"),
                "TH_HARNESS_SRC": str(ROOT / "src"),
            },
        ).stdout

    warning = "[th-launch] 경고: /home/x/my proj 코디네이터 inbox 대기 없음 — 사건이 전달되지 않을 수 있음"
    output = json.loads(
        post("[th-launch] 경고: /home/x/proj 코디네이터 inbox 대기 없음 — 사건이")
    )
    assert output["decision"] == "block"
    assert "cd /home/x/proj && th-inbox-wait.sh" in output["reason"]
    assert post("started worker") == ""
    assert (
        "cd '/home/x/my proj' && th-inbox-wait.sh"
        in json.loads(post(warning))["reason"]
    )
    ordinary_warning = (
        "[th-launch] 경고: /home/x/proj 코디네이터 inbox 대기 없음 — 사건이"
    )
    assert post(ordinary_warning, command="grep th-launch.sh logfile") == ""
    assert post(ordinary_warning, command="cd /tmp && th-inbox-wait.sh") == ""
    assert "block" in post(
        ordinary_warning, command="cd /tmp && bash /x/th-launch.sh task"
    )
    assert "block" not in post(warning, "--agy")
