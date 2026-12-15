"""Codex guard subprocess behavior and persistent state."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time

GUARD = Path(__file__).resolve().parents[2] / "scripts/hooks/th-codex-guard.py"


def run(
    tmp_path: Path,
    command: str = "true",
    event: str = "PreToolUse",
    output: object = "",
    env: dict[str, str] | None = None,
    raw: str | None = None,
    session: str = "test",
) -> bool:
    environ = {**os.environ, "TH_WATCH_DIR": str(tmp_path)}
    for key in ("TH_ROLE", "TH_JOB_TASK", "TH_CODEX_GUARD", "ORCA_PANE_KEY"):
        environ.pop(key, None)
    environ.update(env or {})
    payload = {
        "hook_event_name": event,
        "session_id": session,
        "tool_input": {"cmd": command},
        "tool_response": output,
    }
    result = subprocess.run(
        [sys.executable, str(GUARD)],
        input=raw if raw is not None else json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
        env=environ,
    )
    return bool(result.stdout)


def test_sleep_limits(tmp_path: Path) -> None:
    assert not run(tmp_path, "sleep 9")
    assert run(tmp_path, "sleep 10")
    assert not run(tmp_path, "sleep 59", env={"TH_ROLE": "worker"})
    assert run(tmp_path, "sleep 60", env={"TH_ROLE": "worker"})
    assert run(tmp_path, "while true; do sleep 10; done")
    assert not run(tmp_path, "timeout 10 command")
    assert run(tmp_path, "watch -n 10 command")
    assert not run(tmp_path, "sleep 59", env={"TH_JOB_TASK": "job"})


def test_repeated_unchanged_read(tmp_path: Path) -> None:
    source = tmp_path / "source.py"
    source.write_text("first\nsecond\n")
    command = f"sed -n '1,2p' {source}"
    assert not run(tmp_path, command)
    assert not run(tmp_path, command)
    assert run(tmp_path, command)
    assert not run(tmp_path, command, session="another")
    source.write_text("changed\n")
    assert not run(tmp_path, command)
    assert not run(
        tmp_path, f"echo done >> {tmp_path / 'STATUS'}", env={"TH_ROLE": "worker"}
    )


def test_polling_window(tmp_path: Path) -> None:
    assert not run(tmp_path, "cat /tmp/a/STATUS")
    assert not run(tmp_path, "cat /tmp/a/STATUS")
    assert run(tmp_path, "cat /tmp/a/STATUS")
    assert not run(tmp_path, "cat /tmp/b/STATUS")
    state_path = next((tmp_path / "codex_guard").glob("*.json"))
    state = json.loads(state_path.read_text())
    for entry in state["checks"]:
        entry[0] = time.time() - 601
    state_path.write_text(json.dumps(state))
    assert not run(tmp_path, "cat /tmp/a/STATUS")
    assert not run(tmp_path, "ths", env={"TH_ROLE": "worker"})


def test_denial_and_fail_open(tmp_path: Path) -> None:
    assert not run(
        tmp_path,
        "cat /tmp/a",
        "PostToolUse",
        {"exit_code": 1, "output": "permission denied"},
    )
    assert run(tmp_path, "cat /tmp/a")
    assert not run(tmp_path, "cat /tmp/b")
    assert not run(tmp_path, "sleep 100", env={"TH_CODEX_GUARD": "off"})
    assert not run(tmp_path, raw="{")
    assert (
        json.loads((tmp_path / "guard.log").read_text().splitlines()[0])["agent"]
        == "codex"
    )


def test_timeout_train(tmp_path: Path) -> None:
    assert not run(tmp_path, "timeout 900 python train.py")
    assert not run(tmp_path, "timeout 900 python train.py", env={"TH_ROLE": "worker"})


def test_timeout_curl(tmp_path: Path) -> None:
    assert not run(tmp_path, "timeout 30 curl -s x")


def test_timeout_sleep(tmp_path: Path) -> None:
    assert run(tmp_path, "timeout 900 sleep 10")


def test_timeout_shell_sleep(tmp_path: Path) -> None:
    assert run(tmp_path, "timeout 900 bash -c 'echo hi; sleep 10'")


def test_until_sleep(tmp_path: Path) -> None:
    assert run(tmp_path, "until false; do sleep 10; done")


def test_watch_interval(tmp_path: Path) -> None:
    assert run(tmp_path, "watch -n 10 echo hi")


def test_prompt_resets_polling(tmp_path: Path) -> None:
    assert not run(tmp_path, "ths")
    assert not run(tmp_path, "ths")
    assert run(tmp_path, "ths")
    assert not run(tmp_path, event="UserPromptSubmit")
    assert not run(tmp_path, "ths")


def test_prompt_resets_denial(tmp_path: Path) -> None:
    assert not run(
        tmp_path,
        "cat /tmp/a",
        "PostToolUse",
        {"exit_code": 1, "output": "permission denied"},
    )
    assert run(tmp_path, "cat /tmp/a")
    assert not run(tmp_path, event="UserPromptSubmit")
    assert not run(tmp_path, "cat /tmp/a")


def test_sessions_are_isolated(tmp_path: Path) -> None:
    run(
        tmp_path,
        "cat /tmp/a",
        "PostToolUse",
        {"exit_code": 1, "output": "permission denied"},
        session="one",
    )
    assert not run(tmp_path, "cat /tmp/a", session="two")
    run(tmp_path, event="UserPromptSubmit", session="two")
    assert run(tmp_path, "cat /tmp/a", session="one")


def test_success_output_and_distinct_heredoc(tmp_path: Path) -> None:
    worker = {"TH_ROLE": "worker"}
    first = "python3 - <<'PY'\nprint('Permission denied')\nPY"
    second = "cat > x.py <<'PY'\nprint('Permission denied')\nPY"
    assert not run(
        tmp_path,
        first,
        "PostToolUse",
        {"exit_code": 0, "output": "Permission denied"},
        env=worker,
    )
    assert not run(tmp_path, first, env=worker)
    assert not run(tmp_path, second, env=worker)
    assert not run(tmp_path, "echo 이유 > /tmp/task/FAILED", env=worker)
    assert not run(
        tmp_path,
        first,
        "PostToolUse",
        {"exit_code": 1, "output": "Permission denied"},
        env=worker,
    )
    assert run(tmp_path, first, env=worker)
    assert not run(tmp_path, second, env=worker)


def test_worker_result_records_always_allowed(tmp_path: Path) -> None:
    for name in ("STATUS", "WORKLOG.md", "REPORT.md", "FAILED", "DONE"):
        command = f"echo reason > /tmp/task/{name}"
        run(
            tmp_path,
            command,
            "PostToolUse",
            {"exit_code": 1, "output": "Permission denied"},
            env={"TH_ROLE": "worker"},
        )
        assert not run(tmp_path, command, env={"TH_ROLE": "worker"})
        assert run(tmp_path, command)


def test_mentioning_a_result_file_is_not_a_result_write(tmp_path: Path) -> None:
    # Verifier counterexample (2026-12-10): a word is not a write target.
    worker = {"TH_ROLE": "worker"}
    for command in (
        "cat /root/forbidden # FAILED",
        "cat /root/x > /tmp/out; echo DONE",
        # Second verifier counterexample: a side effect beside a result write.
        "rm /tmp/victim; echo failed > /tmp/FAILED",
        "echo $(rm /tmp/victim) > /tmp/FAILED",
    ):
        run(
            tmp_path,
            command,
            "PostToolUse",
            {"exit_code": 1, "output": "Permission denied"},
            env=worker,
        )
        assert run(tmp_path, command, env=worker)
    for command in (
        "date >> /t/STATUS",
        "printf x | tee -a /t/WORKLOG.md",
        "touch /t/DONE",
        "echo \"$(date '+%F %T') END\" >> /t/STATUS",
        "cat > /t/FAILED <<'EOF'\nrm said: Permission denied\nEOF",
    ):
        run(
            tmp_path,
            command,
            "PostToolUse",
            {"exit_code": 1, "output": "Permission denied"},
            env=worker,
        )
        assert not run(tmp_path, command, env=worker)


def test_unknown_status_fails_open_except_approval_denial(tmp_path: Path) -> None:
    run(tmp_path, "ls /private", "PostToolUse", "Permission denied")
    assert not run(tmp_path, "ls /private")
    run(tmp_path, "ls /private", "PostToolUse", "approval denied")
    assert run(tmp_path, "ls /private")


def test_worker_role(tmp_path: Path) -> None:
    assert not run(tmp_path, "sleep 59", env={"TH_ROLE": "worker"})
    assert run(tmp_path, "sleep 60", env={"TH_ROLE": "worker"})


def test_guard_disabled(tmp_path: Path) -> None:
    assert not run(tmp_path, "sleep 600", env={"TH_CODEX_GUARD": "off"})


def test_invalid_json(tmp_path: Path) -> None:
    assert not run(tmp_path, raw="{")


def test_unread_session_labels(tmp_path: Path) -> None:
    watch = tmp_path / "watch"
    state = watch / "inbox_unread" / "owner.tsv"
    state.parent.mkdir(parents=True)
    owner = tmp_path / "owner"
    owner.mkdir()
    state.write_text(
        f"{int(time.time())}\t10\t0\t{owner}\tone\tcodex\n"
        f"{int(time.time())}\t20\t0\t{owner}\ttwo\tclaude\n"
    )
    result = subprocess.run(
        ["bash", str(GUARD.parents[1] / "th-status.sh")],
        env={**os.environ, "TH_WATCH_DIR": str(watch)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"ℹ Codex 창 확인 필요: {owner} 1건" in result.stdout
    assert "⚠ 알림 미수신:" not in result.stdout
    assert "세션 two waiter 없음" not in result.stdout
    watched = subprocess.run(
        ["timeout", "2", "bash", str(GUARD.parents[1] / "th-status.sh"), "-w"],
        env={**os.environ, "TH_WATCH_DIR": str(watch), "TERM": "xterm"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert watched.returncode == 124
    assert f"ℹ Codex 창 확인 필요: {owner} 1건" in watched.stdout
    assert "⚠ 알림 미수신:" not in watched.stdout


def test_codex_code_mode_nested_exit_code(tmp_path: Path) -> None:
    # Real Codex code-mode PostToolUse text (field test 2026-12-10 12:20).
    worker = {"TH_ROLE": "worker"}
    command = "bash -c 'echo Permission denied >&2; exit 1'"
    nested = (
        "Script completed\nWall time 0.1 seconds\nOutput:\n"
        '{"chunk_id":"966416","exit_code":1,"output":"Permission denied\\n"}'
    )
    run(tmp_path, command, "PostToolUse", nested, env=worker)
    assert run(tmp_path, command, env=worker)
    ok = nested.replace('"exit_code":1', '"exit_code":0')
    other = "python3 -c \"print('Permission denied')\""
    run(tmp_path, other, "PostToolUse", ok, env=worker)
    assert not run(tmp_path, other, env=worker)


def test_codex_exit_code_from_rollout(tmp_path: Path) -> None:
    # Real Codex PostToolUse (2026-12-10): tool_response is only the output
    # text; the rollout item with the same id carries exit_code.
    rollout = tmp_path / "rollout.jsonl"
    command = "bash -c 'echo Permission denied >&2; exit 1'"
    worker = {"TH_ROLE": "worker"}

    def post(call: str, code: int, cmd: str) -> None:
        item = {"type": "CommandExecution", "id": call, "exit_code": code}
        with rollout.open("a") as out:
            out.write(json.dumps({"payload": {"item": item}}) + "\n")
        payload = {
            "hook_event_name": "PostToolUse",
            "session_id": "s",
            "tool_input": {"command": cmd},
            "tool_response": "Permission denied\n",
            "transcript_path": str(rollout),
            "tool_use_id": call,
        }
        run(tmp_path, cmd, raw=json.dumps(payload), env=worker)

    post("exec-a", 1, command)
    assert run(tmp_path, command, env=worker, session="s")
    other = "python3 -c \"print('Permission denied')\""
    post("exec-b", 0, other)
    assert not run(tmp_path, other, env=worker, session="s")
