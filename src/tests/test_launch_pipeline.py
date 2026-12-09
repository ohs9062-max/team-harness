from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]


def ledger(watch: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in (watch / "exec_pipeline.jsonl").read_text().splitlines()
    ]


def test_job_wait_records_one_event_and_exit(tmp_path: Path) -> None:
    task, watch = tmp_path / "task", tmp_path / "watch"
    task.mkdir()
    env = dict(os.environ, TH_WATCH_DIR=str(watch), TH_NO_DAEMON="1")
    for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID", "TH_ROLE"):
        env.pop(key, None)
    proc = subprocess.run(
        [
            str(ROOT / "scripts/th-job-start.sh"),
            str(task),
            "--wait",
            "--",
            "sh",
            "-c",
            "exit 7",
        ],
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 7
    records = ledger(watch)
    assert {r["event"]["event_id"] for r in records}.__len__() == 1
    assert {r["phase"] for r in records} == {"pre", "post"}
    assert records[-1]["event"]["exit_code"] == 7
    assert records[-1]["event"]["task"] == str(task)


def test_hook_execution_has_one_shared_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    watch = tmp_path / "watch"
    monkeypatch.setenv("TH_WATCH_DIR", str(watch))
    monkeypatch.setenv("TH_NO_DAEMON", "1")
    monkeypatch.setenv("TH_HARNESS_SRC", str(ROOT / "src"))
    monkeypatch.delenv("TH_ROLE", raising=False)
    monkeypatch.delenv("TH_EXEC_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "train.py").write_text("print('ok')\n")
    spec = importlib.util.spec_from_file_location(
        "test_launch_hook", ROOT / "scripts/hooks/th-exec-pipeline.py"
    )
    assert spec and spec.loader
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setattr(
        "team_harness.proc_observer.has_ancestor_command", lambda *args, **kwargs: False
    )
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "python3 train.py"},
        "tool_use_id": "test",
        "session_id": "s",
        "cwd": str(tmp_path),
    }
    hook.main(payload)
    command = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["updatedInput"][
        "command"
    ]
    proc = subprocess.run(
        command, shell=True, env=os.environ.copy(), capture_output=True, check=False
    )
    assert proc.returncode == 0, proc.stderr.decode()
    payload["hook_event_name"] = "PostToolUse"
    hook.main(payload)
    records = ledger(watch)
    assert len({r["event"]["event_id"] for r in records}) == 1
    assert {r["event"]["route"] for r in records} == {"claude_hook"}
    assert {r["phase"] for r in records} == {"pre", "post"}
    print("hook/--execute unique_events=1 phases=pre,post exit=0")


def test_pipeline_failure_is_fail_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from team_harness import launch_pipeline

    def broken(*args: object) -> None:
        raise RuntimeError("pipeline failure")

    monkeypatch.setattr(launch_pipeline, "run_pre", broken)
    monkeypatch.setattr(
        "sys.argv",
        ["launch_pipeline", "pre", str(tmp_path), "th_job_start", "sh", "true"],
    )
    assert launch_pipeline.main() == 0


def test_job_process_group_termination_records_exit(tmp_path: Path) -> None:
    import signal

    task, watch = tmp_path / "task", tmp_path / "watch"
    task.mkdir()
    env = dict(os.environ, TH_WATCH_DIR=str(watch), TH_NO_DAEMON="1")
    for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID", "TH_ROLE"):
        env.pop(key, None)
    proc = subprocess.Popen(
        [
            str(ROOT / "scripts/th-job-start.sh"),
            str(task),
            "--wait",
            "--",
            "sh",
            "-c",
            "echo ready; exec sleep 30",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "ready"
    pid = int((task / "job.pid").read_text())
    os.killpg(pid, signal.SIGTERM)
    assert proc.wait(timeout=10) == 143
    assert ledger(watch)[-1]["event"]["exit_code"] == 143


def test_launch_records_completion(tmp_path: Path) -> None:

    task, watch, work, fake = (
        tmp_path / name for name in ("task", "watch", "work", "bin")
    )
    for path in (task, work, fake):
        path.mkdir()
    (task / "task.md").write_text("---\nkind: code\ntask_key: launch_test\n---\n")
    (tmp_path / "suffix.md").write_text("test")
    executable = fake / "codex"
    executable.write_text(
        '#!/bin/sh\necho done > "$TH_WORKER_OUTPUT_DIR/DONE"\nexit 7\n'
    )
    executable.chmod(0o755)
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        TH_WATCH_DIR=str(watch),
        TH_NO_DAEMON="1",
        TH_WORKSPACE=str(work),
        TH_WORKER_SUFFIX=str(tmp_path / "suffix.md"),
        TH_CODEX_5H_BUDGET="1000000",
        TH_CODEX_SESSIONS_DIR=str(tmp_path / "sessions"),
        TH_DIGEST_COMMAND="/bin/true",
        TH_AUTO_RECALL="0",
        TEAM_HARNESS_JEV="0",
        TH_BRIEF_OK="test",
        PATH=f"{fake}:{os.environ['PATH']}",
    )
    for key in (
        "TH_ROLE",
        "TH_EXEC_ID",
        "TH_EXEC_EVENT_ID",
        "TH_WORKER_OUTPUT_DIR",
        "TH_JOB_TASK",
    ):
        env.pop(key, None)
    proc = subprocess.run(
        [str(ROOT / "scripts/th-launch.sh"), str(task), "codex", str(work)],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert not (task / ".th_job_only").exists()
    daemon_env = dict(env, TH_ONCE="1", TH_JEV_WATCH="off")
    for _ in range(2):
        subprocess.run(
            [str(ROOT / "scripts/th-watchd.sh")],
            env=daemon_env,
            check=True,
            capture_output=True,
            timeout=30,
        )
    records = ledger(watch)
    assert {r["phase"] for r in records} == {"pre", "post"}
    assert len({r["event"]["event_id"] for r in records}) == 1
    assert len([r for r in records if r["phase"] == "post"]) == 1
    assert records[-1]["event"]["exit_code"] is None
    assert records[-1]["event"]["result_paths"] == [str(task / "DONE")]


@pytest.mark.parametrize("exit_value", [0, 7, None])
@pytest.mark.parametrize("with_file", [False, True])
def test_detached_job_watch_posts_once(
    tmp_path: Path, exit_value: int | None, with_file: bool
) -> None:
    import signal
    import time

    task, watch = tmp_path / "task", tmp_path / "watch"
    task.mkdir()
    watch.mkdir()
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        TH_WATCH_DIR=str(watch),
        TH_NO_DAEMON="1",
        TH_ONCE="1",
        TH_JEV_WATCH="off",
        TEAM_HARNESS_JEV="0",
        TH_HANDOFF_STALL_MIN="0",
    )
    for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID", "TH_ROLE", "TH_WORKER_OUTPUT_DIR"):
        env.pop(key, None)
    code = "sleep 2; exit " + str(exit_value or 0)
    proc = subprocess.run(
        [str(ROOT / "scripts/th-job-start.sh"), str(task), "--", "sh", "-c", code],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert (watch / "tasks.txt").read_text().splitlines().count(str(task)) == 1
    assert (task / ".th_job_only").is_file()
    event = json.loads((task / ".th_job_exec_event").read_text())
    if with_file:
        (task / "exit_code").write_text("42\n")
    if exit_value is None:
        os.killpg(int(proc.stdout.strip()), signal.SIGTERM)
    time.sleep(3)
    for _ in range(2):
        subprocess.run(
            [str(ROOT / "scripts/th-watchd.sh")],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            check=True,
            timeout=20,
        )
        time.sleep(1)
    event_after = json.loads((task / ".th_job_exec_event").read_text())
    assert event_after["ended_at"]
    assert event_after["exit_code"] == (
        128 + signal.SIGTERM if exit_value is None else exit_value
    )
    rows = [
        row for row in ledger(watch) if row["event"]["event_id"] == event["event_id"]
    ]
    assert {row["phase"] for row in rows} == {"pre", "post"}
    assert sum(row["phase"] == "post" for row in rows) == 1
    events = (
        (watch / "events.log").read_text() if (watch / "events.log").exists() else ""
    )
    assert all(word not in events for word in ("워커 중단", "자동 재시도", "자동 계속"))
    assert (task / ".th_daemon.settled").is_file()
    subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; watch_task_settled "$2"',
            "_",
            str(ROOT / "scripts/th-watch-lib.sh"),
            str(task),
        ],
        env=env,
        check=True,
    )
    print(
        f"detached exit={exit_value} file={with_file} ended_at={event_after['ended_at']} exit_code={event_after['exit_code']} phases=pre,post"
    )


def test_registered_worker_job_keeps_handoff_policy(tmp_path: Path) -> None:
    task, watch = tmp_path / "task", tmp_path / "watch"
    task.mkdir()
    watch.mkdir()
    (watch / "tasks.txt").write_text(f"{task}\n")
    (task / "worker.pid").write_text("99999999\n")
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        TH_WATCH_DIR=str(watch),
        TH_ONCE="1",
        TH_NO_DAEMON="1",
        TH_JEV_WATCH="off",
        TEAM_HARNESS_JEV="0",
        TH_HANDOFF_STALL_MIN="0",
    )
    for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID", "TH_ROLE", "TH_WORKER_OUTPUT_DIR"):
        env.pop(key, None)
    subprocess.run(
        [str(ROOT / "scripts/th-job-start.sh"), str(task), "--", "sh", "-c", "exit 0"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        check=True,
    )
    assert not (task / ".th_job_only").exists()
    for _ in range(2):
        subprocess.run(
            [str(ROOT / "scripts/th-watchd.sh")],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            check=True,
            timeout=20,
        )
    assert "워커 중단(인계 없음)" in (watch / "events.log").read_text()


def test_detached_watch_does_not_post_while_running(tmp_path: Path) -> None:
    import signal

    task, watch = tmp_path / "task", tmp_path / "watch"
    task.mkdir()
    watch.mkdir()
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        TH_WATCH_DIR=str(watch),
        TH_NO_DAEMON="1",
        TH_ONCE="1",
        TH_JEV_WATCH="off",
        TEAM_HARNESS_JEV="0",
    )
    for key in (
        "TH_EXEC_ID",
        "TH_EXEC_EVENT_ID",
        "TH_ROLE",
        "TH_WORKER_OUTPUT_DIR",
        "TH_WORKSPACE",
    ):
        env.pop(key, None)
    (watch / "tasks.txt").write_text(f"{task}\n")
    proc = subprocess.run(
        [str(ROOT / "scripts/th-job-start.sh"), str(task), "--", "sleep", "15"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    pid = int(proc.stdout.strip())
    try:
        subprocess.run(
            [str(ROOT / "scripts/th-watchd.sh")],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            check=True,
            timeout=10,
        )
        assert not json.loads((task / ".th_job_exec_event").read_text())["ended_at"]
    finally:
        os.killpg(pid, signal.SIGTERM)


def test_post_ignores_exit_file_older_than_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from team_harness import launch_pipeline

    monkeypatch.setattr(launch_pipeline, "run_pre", lambda event: None)
    monkeypatch.setattr(launch_pipeline, "run_post", lambda event: None)
    monkeypatch.delenv("TH_EXEC_ID", raising=False)
    monkeypatch.delenv("TH_EXEC_EVENT_ID", raising=False)
    exit_file = tmp_path / "exit_code"
    exit_file.write_text("0")
    os.utime(exit_file, (1, 1))
    launch_pipeline.pre(str(tmp_path), "th_job_start", "sh", ["sh"])
    launch_pipeline.post(str(tmp_path), "th_job_start", "unknown")
    event = json.loads((tmp_path / ".th_job_exec_event").read_text())
    assert event["exit_code"] is None


def test_failed_job_start_does_not_prevent_settlement(tmp_path: Path) -> None:
    task = tmp_path / "task"
    task.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    setsid = fake_bin / "setsid"
    setsid.write_text("#!/bin/sh\nexit 1\n")
    setsid.chmod(0o755)
    env = dict(os.environ, HOME=str(tmp_path), TH_WATCH_DIR=str(tmp_path / "watch"))
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID", "TH_ROLE"):
        env.pop(key, None)
    proc = subprocess.run(
        [str(ROOT / "scripts/th-job-start.sh"), str(task), "--", "true"],
        env=env,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode != 0
    for name in (
        "DONE",
        ".th_daemon.done",
        ".th_digest.done",
        "VERIFY_NONE",
        ".th_daemon.settled",
    ):
        (task / name).touch()
    subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; watch_task_settled "$2"',
            "_",
            str(ROOT / "scripts/th-watch-lib.sh"),
            str(task),
        ],
        check=True,
        env=env,
    )


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("결과: 0\nnext\n", 0),
        ("결과: 1\n", 1),
        ("결과: 2\n", 2),
        ("결과: 3\n", None),
        ("결과: 0 extra\n", None),
        ("\n결과: 0\n", None),
    ],
)
def test_launch_report_result_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str, expected: int | None
) -> None:
    from team_harness import launch_pipeline

    monkeypatch.setattr(launch_pipeline, "run_pre", lambda event: None)
    monkeypatch.setattr(launch_pipeline, "run_post", lambda event: None)
    monkeypatch.delenv("TH_EXEC_ID", raising=False)
    monkeypatch.delenv("TH_EXEC_EVENT_ID", raising=False)
    launch_pipeline.pre(str(tmp_path), "th_launch", "codex", ["codex"])
    report = tmp_path / "REPORT.md"
    report.write_text(content)
    (tmp_path / "exit_code").write_text("7")
    launch_pipeline.post(str(tmp_path), "th_launch", "완료")
    event = json.loads((tmp_path / ".th_exec_event").read_text())
    assert event["result_code"] == expected
    assert event["exit_code"] is None
    assert str(report) in event["result_paths"]


def test_detached_attempts_keep_separate_exit_events(tmp_path: Path) -> None:
    import time

    task, watch = tmp_path / "task", tmp_path / "watch"
    task.mkdir()
    env = dict(
        os.environ, HOME=str(tmp_path), TH_WATCH_DIR=str(watch), TH_NO_DAEMON="1"
    )
    for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID", "TH_ROLE"):
        env.pop(key, None)
    for command in ("sleep 2; exit 7", "exit 3"):
        subprocess.run(
            [
                str(ROOT / "scripts/th-job-start.sh"),
                str(task),
                "--",
                "sh",
                "-c",
                command,
            ],
            env=env,
            check=True,
            capture_output=True,
        )
    time.sleep(4)
    posts = [r for r in ledger(watch) if r["phase"] == "post"]
    assert sorted(r["event"]["exit_code"] for r in posts) == [3, 7]
    assert len({r["event"]["event_id"] for r in posts}) == 2


def test_legacy_unknown_does_not_trust_unrelated_exit_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from team_harness.launch_pipeline import post
    from team_harness.launch_pipeline import pre

    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.setenv("TH_NO_DAEMON", "1")
    monkeypatch.delenv("TH_EXEC_ID", raising=False)
    monkeypatch.delenv("TH_EXEC_EVENT_ID", raising=False)
    task = tmp_path / "task"
    task.mkdir()
    pre(str(task), "th_job_start", "test", ["test"])
    (task / "exit_code").write_text("42\n")
    post(str(task), "th_job_start", "unknown")
    assert json.loads((task / ".th_job_exec_event").read_text())["exit_code"] is None


def test_detached_exec_missing_program(tmp_path: Path) -> None:
    import time

    task, watch = tmp_path / "task", tmp_path / "watch"
    task.mkdir()
    env = dict(
        os.environ, HOME=str(tmp_path), TH_WATCH_DIR=str(watch), TH_NO_DAEMON="1"
    )
    for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID", "TH_ROLE"):
        env.pop(key, None)
    subprocess.run(
        [
            str(ROOT / "scripts/th-job-start.sh"),
            str(task),
            "--",
            "/nonexistent/th-test-exec",
        ],
        env=env,
        check=True,
        capture_output=True,
    )
    time.sleep(1)
    posts = [r for r in ledger(watch) if r["phase"] == "post"]
    assert len(posts) == 1 and posts[0]["event"]["exit_code"] == 127


def test_dead_supervisor_recovers_unknown(tmp_path: Path) -> None:
    import signal
    import time

    task, watch = tmp_path / "task", tmp_path / "watch"
    task.mkdir()
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        TH_WATCH_DIR=str(watch),
        TH_NO_DAEMON="1",
        TH_ONCE="1",
        TH_JEV_WATCH="off",
        TEAM_HARNESS_JEV="0",
    )
    for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID", "TH_ROLE", "TH_WORKER_OUTPUT_DIR"):
        env.pop(key, None)
    proc = subprocess.run(
        [str(ROOT / "scripts/th-job-start.sh"), str(task), "--", "sleep", "30"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    supervisor = json.loads((task / ".th_job_supervisor").read_text())
    os.kill(supervisor["pid"], signal.SIGKILL)
    os.killpg(int(proc.stdout.strip()), signal.SIGTERM)
    time.sleep(1)
    (task / "exit_code").write_text("42\n")
    subprocess.run(
        [str(ROOT / "scripts/th-watchd.sh")],
        env=env,
        check=True,
        capture_output=True,
        timeout=20,
    )
    # A first scan may still observe the terminated process; the next scan recovers it.
    time.sleep(1)
    subprocess.run(
        [str(ROOT / "scripts/th-watchd.sh")],
        env=env,
        check=True,
        capture_output=True,
        timeout=20,
    )
    posts = [r for r in ledger(watch) if r["phase"] == "post"]
    assert len(posts) == 1 and posts[0]["event"]["exit_code"] is None


def test_watcher_cannot_close_event_while_supervisor_waits_for_launch_lock(
    tmp_path: Path,
) -> None:
    import fcntl
    import time

    task, watch = tmp_path / "task", tmp_path / "watch"
    task.mkdir()
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        TH_WATCH_DIR=str(watch),
        TH_NO_DAEMON="1",
        TH_ONCE="1",
        TH_JEV_WATCH="off",
        TEAM_HARNESS_JEV="0",
    )
    for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID", "TH_ROLE", "TH_WORKER_OUTPUT_DIR"):
        env.pop(key, None)
    subprocess.run(
        [
            str(ROOT / "scripts/th-job-start.sh"),
            str(task),
            "--",
            "sh",
            "-c",
            "sleep 1; exit 7",
        ],
        env=env,
        check=True,
        capture_output=True,
    )
    with (task / ".th_launch.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        time.sleep(2)
        subprocess.run(
            [str(ROOT / "scripts/th-watchd.sh")],
            env=env,
            check=True,
            capture_output=True,
            timeout=20,
        )
        assert not [r for r in ledger(watch) if r["phase"] == "post"]
    time.sleep(1)
    subprocess.run(
        [str(ROOT / "scripts/th-watchd.sh")],
        env=env,
        check=True,
        capture_output=True,
        timeout=20,
    )
    posts = [r for r in ledger(watch) if r["phase"] == "post"]
    assert len(posts) == 1 and posts[0]["event"]["exit_code"] == 7
