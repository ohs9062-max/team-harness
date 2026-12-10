import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"


def test_test_runner_clears_codex_session(tmp_path: Path) -> None:
    probe = tmp_path / "test_session_probe.py"
    probe.write_text(
        "import os\n"
        "def test_session_is_isolated():\n"
        "    assert not os.environ.get('CODEX_THREAD_ID')\n"
        "    assert not os.environ.get('CODEX_SESSION_ID')\n"
    )
    env = dict(os.environ, CODEX_THREAD_ID="outside", CODEX_SESSION_ID="outside")
    result = subprocess.run(
        [str(SCRIPTS / "th-test.sh"), "-q", str(probe)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def environment(tmp_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in (
        "TH_ROLE",
        "TH_EXEC_ID",
        "TH_EXEC_EVENT_ID",
        "ORCA_PANE_KEY",
        "CLAUDE_CODE_SESSION_ID",
    ):
        env.pop(key, None)
    env.update(
        HOME=str(tmp_path),
        TH_INBOX_OWNER=str(tmp_path),
        TH_WATCH_DIR=str(tmp_path / "watch"),
        TH_SESSION_KEY="session-a",
        CLAUDECODE="1",
        TH_NO_DAEMON="1",
        TH_ONCE="1",
        TH_POLL_SEC="1",
        TEAM_HARNESS_JEV="0",
        TH_JEV_WATCH="off",
    )
    return env


def run(
    name: str, *args: str, env: dict[str, str], cwd: Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPTS / name), *args],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_missing_job_wakes_only_owner_session_and_rewatch_is_idempotent(
    tmp_path: Path,
) -> None:
    env = environment(tmp_path)
    task = tmp_path / "job"
    task.mkdir()
    other = dict(env, TH_SESSION_KEY="session-b")
    waiter = subprocess.Popen(
        [str(SCRIPTS / "th-inbox-wait.sh"), "10"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        time.sleep(1)
        launch = run(
            "th-job-start.sh",
            str(task),
            "--",
            "bash",
            "/nonexistent/run_cont.sh",
            env=env,
            cwd=tmp_path,
        )
        assert launch.returncode == 0, launch.stderr
        stdout, stderr = waiter.communicate(timeout=15)
        assert "새 사건 1건" in stdout, (stdout, stderr)
        assert "exit_code=127" in stdout and str(task / "logs/job.log") in stdout
        assert not run("th-inbox-peek.sh", env=other, cwd=tmp_path).stdout
        for _ in range(2):
            watch = run("th-watchd.sh", env=env, cwd=tmp_path)
            assert watch.returncode == 0, watch.stderr
        inbox = (tmp_path / ".claude/inbox.md").read_text()
        assert len(inbox.splitlines()) == 1
        assert json.loads((task / ".th_job_exec_event").read_text())["exit_code"] == 127
    finally:
        if waiter.poll() is None:
            waiter.terminate()
            waiter.communicate(timeout=5)


def test_relaunch_in_same_folder_routes_each_attempt(tmp_path: Path) -> None:
    env = environment(tmp_path)
    task = tmp_path / "job"
    task.mkdir()
    first = run(
        "th-job-start.sh",
        str(task),
        "--",
        "bash",
        "-c",
        "sleep 1; exit 7",
        env=env,
        cwd=tmp_path,
    )
    second = run(
        "th-job-start.sh",
        str(task),
        "--",
        "bash",
        "/nonexistent/run_cont.sh",
        env=dict(env, TH_SESSION_KEY="session-b"),
        cwd=tmp_path,
    )
    assert first.returncode == second.returncode == 0
    time.sleep(2)
    for _ in range(2):
        assert run("th-watchd.sh", env=env, cwd=tmp_path).returncode == 0
    a = run("th-inbox-peek.sh", env=env, cwd=tmp_path).stdout
    b = run(
        "th-inbox-peek.sh", env=dict(env, TH_SESSION_KEY="session-b"), cwd=tmp_path
    ).stdout
    assert len(a.splitlines()) == len(b.splitlines()) == 1
    assert "exit_code=7 " in a and "exit_code=127 " in b


def test_watchd_recovers_an_unreported_completed_attempt(tmp_path: Path) -> None:
    env = environment(tmp_path)
    task, watch = tmp_path / "job", tmp_path / "watch"
    task.mkdir()
    watch.mkdir()
    (task / ".th_job_only").touch()
    event_id = "a" * 32
    event = {
        "task": str(task),
        "event_id": event_id,
        "route": "th_job_start",
        "exit_code": 127,
        "ended_at": "2026-12-09T00:00:00+00:00",
        "context": {"detached_inbox": {"owner": str(tmp_path), "session": "session-a"}},
    }
    data = json.dumps(event)
    (task / ".th_job_exec_event").write_text(data)
    (task / f".th_job_exec_event.{event_id}").write_text(data)
    (watch / "tasks.txt").write_text(str(task) + "\n")
    for _ in range(2):
        assert run("th-watchd.sh", env=env, cwd=tmp_path).returncode == 0
    output = run("th-inbox-peek.sh", env=env, cwd=tmp_path).stdout
    assert len(output.splitlines()) == 1
    assert "exit_code=127" in output and event_id in output


def test_wait_and_worker_jobs_do_not_send_detached_notice(tmp_path: Path) -> None:
    env = environment(tmp_path)
    task = tmp_path / "job"
    task.mkdir()
    result = run(
        "th-job-start.sh",
        str(task),
        "--wait",
        "--",
        "bash",
        "/nonexistent/run_cont.sh",
        env=env,
        cwd=tmp_path,
    )
    assert result.returncode == 127
    assert not run("th-inbox-peek.sh", env=env, cwd=tmp_path).stdout
    worker = run(
        "th-job-start.sh",
        str(task),
        "--",
        "bash",
        "/nonexistent/run_cont.sh",
        env=dict(env, TH_ROLE="worker"),
        cwd=tmp_path,
    )
    assert worker.returncode == 0
    time.sleep(1)
    assert not run("th-inbox-peek.sh", env=env, cwd=tmp_path).stdout


def test_early_failure_before_registry_unlock(tmp_path: Path) -> None:
    env = environment(tmp_path)
    task, watch = tmp_path / "job", tmp_path / "watch"
    task.mkdir()
    watch.mkdir()
    waiter = subprocess.Popen(
        [str(SCRIPTS / "th-inbox-wait.sh"), "10"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    with (watch / "tasks.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        time.sleep(1)
        launch = subprocess.Popen(
            [
                str(SCRIPTS / "th-job-start.sh"),
                str(task),
                "--",
                "bash",
                "/nonexistent/run_cont.sh",
            ],
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            time.sleep(2)
            assert "run_cont.sh" in (task / "logs/job.log").read_text()
            assert launch.poll() is None
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
        launch_out, launch_err = launch.communicate(timeout=10)
        assert launch.returncode == 0, (launch_out, launch_err)
        stdout, stderr = waiter.communicate(timeout=15)
        assert "exit_code=127" in stdout, (stdout, stderr)
    assert run("th-watchd.sh", env=env, cwd=tmp_path).returncode == 0
    assert len((tmp_path / ".claude/inbox.md").read_text().splitlines()) == 1


def test_hook_passes_actual_session_to_waiter_and_detached_launch(
    tmp_path: Path,
) -> None:
    env = environment(tmp_path)
    env.pop("TH_SESSION_KEY")
    env["TH_HARNESS_SRC"] = str(ROOT / "src")
    env["TH_DOC_GATE"] = "0"
    env["TH_NO_MAINTENANCE"] = "1"
    task = tmp_path / "job"
    task.mkdir()

    def routed(command: str) -> str:
        payload = {
            "hook_event_name": "PreToolUse",
            "session_id": "hook-session",
            "tool_use_id": "id",
            "cwd": str(tmp_path),
            "tool_name": "Bash",
            "permission_mode": "bypassPermissions",
            "tool_input": {"command": command},
        }
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "hooks/th-exec-pipeline.py")],
            input=json.dumps(payload),
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"][
            "command"
        ]

    waiter = subprocess.Popen(
        ["bash", "-c", routed(f"{SCRIPTS}/th-inbox-wait.sh 10")],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        time.sleep(1)
        command = routed(
            f"{SCRIPTS}/th-job-start.sh {task} -- bash /nonexistent/run_cont.sh"
        )
        result = subprocess.run(
            ["bash", "-c", command],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        stdout, stderr = waiter.communicate(timeout=15)
        assert "exit_code=127" in stdout, (stdout, stderr)
        assert "\thook-session\n" in (tmp_path / ".claude/inbox.routes").read_text()
    finally:
        if waiter.poll() is None:
            waiter.terminate()
            waiter.communicate(timeout=5)


def test_codex_thread_direct_detached_failure_routes_to_same_thread(
    tmp_path: Path,
) -> None:
    env = environment(tmp_path)
    env.pop("TH_SESSION_KEY")
    env.pop("CLAUDECODE")
    env["CODEX_THREAD_ID"] = "codex-thread-a"
    task = tmp_path / "job"
    task.mkdir()
    launch = run(
        "th-job-start.sh",
        str(task),
        "--",
        "bash",
        "/nonexistent/run_cont.sh",
        env=env,
        cwd=tmp_path,
    )
    assert launch.returncode == 0, launch.stderr
    for _ in range(100):
        event = json.loads((task / ".th_job_exec_event").read_text())
        if event["exit_code"] is not None:
            break
        time.sleep(0.1)
    assert event["exit_code"] == 127
    assert run("th-watchd.sh", env=env, cwd=tmp_path).returncode == 0
    event = json.loads((task / ".th_job_exec_event").read_text())
    assert event["context"]["detached_inbox"]["session"] == "codex-thread-a"
    assert event["exit_code"] == 127
    other = run(
        "th-inbox-peek.sh",
        env=dict(env, CODEX_THREAD_ID="codex-thread-b"),
        cwd=tmp_path,
    )
    same = run("th-inbox-peek.sh", env=env, cwd=tmp_path)
    assert not other.stdout
    assert len(same.stdout.splitlines()) == 1 and "exit_code=127" in same.stdout
