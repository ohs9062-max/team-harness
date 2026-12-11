from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from typing import Any

import pytest

from team_harness import exec_pipeline
from team_harness import observed_verify


@pytest.fixture
def completed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TH_INBOX_OWNER", str(tmp_path))
    monkeypatch.setenv("TH_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("TH_AUTO_ADOPT", "1")
    monkeypatch.delenv("TH_OBSERVED_VERIFY", raising=False)
    (tmp_path / ".claude").mkdir()
    task = tmp_path / "task"
    task.mkdir()
    subprocess.run(["git", "init", "-q", str(task)], check=True)
    (task / "task.md").write_text("---\nkind: code\ntask_key: example\n---\n# Task\n")
    (task / "REPORT.md").write_text("결과: 2\nconclusion\nline3\nline4\nline5\nline6\n")
    (task / ".th_owner").write_text(str(tmp_path))
    subprocess.run(["git", "-C", str(task), "add", "task.md"], check=True)
    subprocess.run(["git", "-C", str(task), "commit", "-qm", "fixture"], check=True)
    real_run = subprocess.run

    def fake_launch(args: Any, **kwargs: Any) -> Any:
        if str(args[0]).endswith("/th-launch.sh"):
            return subprocess.CompletedProcess(args, 0, "", "")
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_launch)
    real_popen = subprocess.Popen

    def inline(args: Any, **kwargs: Any) -> Any:
        if "team_harness.auto_adopt" in args:
            from team_harness.auto_adopt import run

            run(Path(args[-3]), args[-2], args[-1])
            return None
        return real_popen(args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", inline)
    monkeypatch.setattr(observed_verify, "launch", lambda *args: True)
    return task


def post(task: Path) -> None:
    exec_pipeline.run_post(
        exec_pipeline.ExecEvent(
            task=str(task), owner=str(task.parent), session="session", route="observed"
        )
    )


def test_failed_event_without_documents_starts_existing_adoption(
    completed: Path,
) -> None:
    (completed / "REPORT.md").unlink()
    (completed / "task.md").unlink()
    log = completed / "job.log"
    log.write_text("missing script\n")
    event = exec_pipeline.ExecEvent(
        task=str(completed),
        owner=str(completed.parent),
        cwd=str(completed),
        route="th_job_start",
        exit_code=127,
        ended_at="2026-12-09T00:00:00Z",
        output_paths=[str(log)],
    )
    exec_pipeline.run_post(event)
    manifest = completed / ".th_adopt/crosscheck.json"
    data = json.loads(manifest.read_text())
    assert "exit 127" in data["claim"]
    assert any(item["path"] == str(log) for item in data["source"])
    assert any(
        item["path"] == str(completed / "exec_failure_evidence.json")
        for item in data["source"]
    )
    assert (
        "task.md가 없습니다"
        in (completed / ".th_adopt/terra/source/original-task.md").read_text()
    )
    assert (
        json.loads((completed / "exec_failure_evidence.json").read_text())["event_id"]
        == event.event_id
    )
    before = manifest.read_bytes()
    exec_pipeline.run_post(event)
    assert manifest.read_bytes() == before
    assert (
        json.loads((completed / ".th_auto_adopt_decision.json").read_text())["reason"]
        == "duplicate"
    )


@pytest.mark.parametrize("code,with_log", [(0, True), (None, True), (127, False)])
def test_event_requires_known_failure_and_log(
    completed: Path, code: int | None, with_log: bool
) -> None:
    (completed / "REPORT.md").unlink()
    log = completed / "job.log"
    if with_log:
        log.write_text("output")
    exec_pipeline.run_post(
        exec_pipeline.ExecEvent(
            task=str(completed),
            route="th_job_start",
            exit_code=code,
            ended_at="2026-12-09T00:00:00Z",
            output_paths=[str(log)],
        )
    )
    assert not (completed / ".th_adopt").exists()


def test_worklog_failure_uses_existing_policy(completed: Path) -> None:
    (completed / "REPORT.md").unlink()
    (completed / "WORKLOG.md").write_text("goal: x\ndone: y\n")
    (completed / "FAILED").write_text("failed\n")
    post(completed)
    assert not (completed / ".th_adopt").exists()
    assert (
        json.loads((completed / ".th_auto_adopt_decision.json").read_text())["reason"]
        == "no_current_evidence"
    )


def test_failure_event_respects_user_stop(completed: Path) -> None:
    (completed / "REPORT.md").unlink()
    (completed / "STOPPED_BY_USER").touch()
    log = completed / "job.log"
    log.write_text("failed")
    exec_pipeline.run_post(
        exec_pipeline.ExecEvent(
            task=str(completed),
            route="th_job_start",
            exit_code=127,
            ended_at="2026-12-09T00:00:00Z",
            output_paths=[str(log)],
        )
    )
    assert not (completed / ".th_adopt").exists()
    assert (
        json.loads((completed / ".th_auto_adopt_decision.json").read_text())["reason"]
        == "user_stopped"
    )


def test_report_failure_automatically_adopts_once(completed: Path) -> None:
    post(completed)
    manifest = completed / ".th_adopt/crosscheck.json"
    assert manifest.is_file()
    before = manifest.read_bytes()
    post(completed)
    assert manifest.read_bytes() == before
    data = json.loads(before)
    assert data["names"] == ["terra"]
    assert "작업 example의 REPORT 결론(결과 2)" in data["claim"]
    assert "line5" in data["claim"] and "line6" not in data["claim"]
    inbox = (completed.parent / ".claude/inbox.md").read_text()
    assert inbox.count("자동 독립 검증 시작 —") == 1


def test_cap_requests_user_decision_without_start_notice(completed: Path) -> None:
    for number in (1, 2):
        folder = completed / f".th_adopt.prev-{number}"
        verifier = folder / "terra"
        verifier.mkdir(parents=True)
        (folder / "crosscheck.json").write_text('{"mode": "adopt", "names": ["terra"]}')
        (verifier / "DONE").write_text("done")
        (verifier / "VERDICT.md").write_text("반례: 확인\nVERDICT: FAIL\n")
    post(completed)
    inbox = (completed.parent / ".claude/inbox.md").read_text()
    assert inbox.count("채택 판단 요청 — 사용자") == 1
    assert "자동 독립 검증 시작 —" not in inbox
    assert not (completed / ".th_adopt").exists()


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "failed_only",
        "existing",
        "marker",
        "disabled",
        "stopped",
        "no_verify",
        "verifier",
        "ship",
        "experiment_pending",
    ],
)
def test_exclusions(
    completed: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "success":
        (completed / "REPORT.md").write_text("결과: 0\n")
    elif case == "failed_only":
        (completed / "REPORT.md").unlink()
        (completed / "FAILED").touch()
    elif case == "existing":
        (completed / ".th_adopt").mkdir()
    elif case == "marker":
        (completed / ".th_auto_adopt").touch()
    elif case == "disabled":
        monkeypatch.setenv("TH_AUTO_ADOPT", "0")
    elif case == "stopped":
        (completed / "STOPPED_BY_USER").touch()
    elif case == "no_verify":
        monkeypatch.setenv("TH_OBSERVED_VERIFY", "0")
    elif case == "verifier":
        child = completed / ".th_adopt/terra"
        child.mkdir(parents=True)
        (child / "REPORT.md").write_text("결과: 2\n")
        (child / "task.md").write_text("---\ntask_key: verifier\n---\n")
        completed = child
    elif case == "ship":
        (completed / "task.md").write_text("---\ntask_key: ship_test\n---\n")
    else:
        (completed / "task.md").write_text("---\nkind: experiment\n---\n")
        (completed / "REPORT.md").write_text("결과: 1\n")
    post(completed)
    assert not (completed / ".th_adopt/crosscheck.json").exists()


def test_experiment_success(completed: Path) -> None:
    (completed / "task.md").write_text(
        "---\nkind: experiment\ntask_key: experiment\n---\n"
    )
    (completed / "REPORT.md").write_text("결과: 0\n")
    post(completed)
    assert (completed / ".th_adopt/crosscheck.json").is_file()


@pytest.mark.usefixtures("quota_enabled")
def test_quota_wait_then_retry(
    completed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = Path(os.environ["TH_WATCH_DIR"])
    watch.mkdir(parents=True, exist_ok=True)
    lock = watch / "quota_lock.codex"
    lock.write_text("expires=9999999999")
    post(completed)
    post(completed)
    assert not (completed / ".th_adopt").exists()
    assert (completed.parent / ".claude/inbox.md").read_text().count(
        "자동 검증 대기(쿼터)"
    ) == 1
    lock.unlink()
    post(completed)
    assert (completed / ".th_adopt/crosscheck.json").is_file()


def test_direct_codex_shim_outside_th_launch(
    completed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real PATH shim and fake CLI exit feed the observation post stages."""
    from team_harness import state_index
    from team_harness.agents.process_identity import capture_starttime

    root = Path(__file__).resolve().parents[2]
    home = completed.parent
    (completed / ".claude").mkdir()
    (completed / "REPORT.md").unlink()
    real = home / "bin"
    real.mkdir()
    fake = real / "codex"
    fake.write_text(
        "#!/bin/sh\nprintf 'ready\\n'\nread line\nprintf '결과: 2\\nclaim from fake CLI\\n' > REPORT.md\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("TH_OBSERVE", "1")
    env = dict(
        os.environ,
        PATH=f"{root / 'shim'}:{real}:{os.environ['PATH']}",
        TH_SHIM_TIMEOUT="2",
        TH_EXEC_WRAP="0",
    )
    for key in (
        "TH_ROLE",
        "TH_WORKER_OUTPUT_DIR",
        "TH_JOB_TASK",
        "TH_SHIM_DEPTH",
        "TH_EXEC_ID",
        "TH_EXEC_EVENT_ID",
    ):
        env.pop(key, None)
    process = subprocess.Popen(
        ["codex", "exec", "fixture"],
        cwd=completed,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None and process.stdin is not None
    assert process.stdout.readline().strip() == "ready"
    start = capture_starttime(process.pid)
    assert start
    state_index.update(
        [
            {
                "pid": process.pid,
                "start": start,
                "task": str(completed),
                "session_id": "session",
                "claude_pid": None,
                "workspace": str(home),
                "kind": "job",
                "origin": "user",
                "worker_task": None,
                "cmd": "codex",
                "route_key": "session",
            }
        ],
        maintenance=True,
    )
    output, error = process.communicate("done\n", timeout=10)
    assert process.returncode == 0, (output, error)
    state_index.update([], maintenance=True)
    assert (completed / ".th_adopt/crosscheck.json").is_file()
    inboxes = list(home.glob("**/.claude/inbox.md"))
    assert sum(p.read_text().count("자동 독립 검증 시작 —") for p in inboxes) == 1


@pytest.mark.parametrize("job_only", [False, True])
def test_registered_watchd_completion_preflight(
    completed: Path, job_only: bool
) -> None:
    """Real watchd dispatch and child startup, with model launch preflight only."""
    import ctypes
    import select
    import time

    root = Path(__file__).resolve().parents[2]
    home = completed.parent
    watch = Path(os.environ["TH_WATCH_DIR"])
    watch.mkdir(parents=True, exist_ok=True)
    (watch / "tasks.txt").write_text(str(completed) + "\n")
    (completed / "DONE").touch()
    (completed / "exec_failure_evidence.json").write_text("{}")
    if job_only:
        (completed / ".th_job_only").touch()
        (completed / ".th_job_exec_event").write_text(
            '"ended_at": "2026-12-02T00:00:00+00:00"'
        )
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    assert fd >= 0
    # Block on inbox filesystem events instead of polling or sleeping for a child.
    assert (
        libc.inotify_add_watch(
            fd, os.fsencode(home / ".claude"), 0x00000002 | 0x00000100
        )
        >= 0
    )
    try:
        result = subprocess.run(
            [str(root / "scripts/th-watchd.sh")],
            env=dict(
                os.environ,
                TH_ONCE="1",
                TH_PREFLIGHT_ONLY="1",
                TEAM_HARNESS_JEV="0",
                TH_JEV_WATCH="off",
            ),
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr
        # The first pass waits for the digest; the next applies continuation policy.
        result = subprocess.run(
            [str(root / "scripts/th-watchd.sh")],
            env=dict(
                os.environ,
                TH_ONCE="1",
                TH_PREFLIGHT_ONLY="1",
                TEAM_HARNESS_JEV="0",
                TH_JEV_WATCH="off",
            ),
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr
        deadline = time.monotonic() + 20
        inbox = home / ".claude/inbox.md"
        while True:
            text = inbox.read_text() if inbox.exists() else ""
            if "자동 독립 검증 시작 —" in text:
                break
            remaining = deadline - time.monotonic()
            assert remaining > 0 and select.select([fd], [], [], remaining)[0], text
            os.read(fd, 65536)
        manifest = completed / ".th_adopt/crosscheck.json"
        assert json.loads(manifest.read_text())["names"] == ["terra"]
        assert text.count("자동 독립 검증 시작 —") == 1
        assert not (completed / ".th_adopt/terra/LAUNCH_FAILED").exists()
        subprocess.run(
            [str(root / "scripts/th-watchd.sh")],
            env=dict(
                os.environ,
                TH_ONCE="1",
                TH_PREFLIGHT_ONLY="1",
                TEAM_HARNESS_JEV="0",
                TH_JEV_WATCH="off",
            ),
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
        assert inbox.read_text().count("자동 독립 검증 시작 —") == 1
    finally:
        os.close(fd)


def test_auto_adopt_copies_source_without_symlinks(completed: Path) -> None:
    from team_harness import crosscheck

    source = completed.parent / ".claude" / "restricted_source"
    source.mkdir()
    outside = completed.parent / "outside"
    outside.mkdir()
    (outside / "secret").write_text("secret")
    (source / "file").write_text("source")
    (source / "folder_link").symlink_to(outside, target_is_directory=True)
    (source / "file_link").symlink_to(outside / "secret")
    (source / "broken").symlink_to("missing")
    (source / "restricted").symlink_to(
        completed.parent / ".claude", target_is_directory=True
    )
    (completed / ".th_worktree").write_text(str(source))
    post(completed)
    folder = completed / ".th_adopt"
    data = crosscheck.load(folder)
    item = data["source"][0]
    copied = folder / "terra" / "source" / item["copy"]
    assert sorted(p.name for p in copied.iterdir()) == ["file"]
    brief = (folder / "terra" / "task.md").read_text()
    for name in ("folder_link", "file_link", "broken", "restricted"):
        assert name in brief
        assert item["hashes"][name].startswith("symlink:")
    assert not crosscheck.adopt_changed(source, data)
    (source / "broken").unlink()
    (source / "broken").symlink_to("other")
    assert crosscheck.adopt_changed(source, data)
    results, _ = crosscheck.evaluate(folder, data)
    assert "원본 변경" in results["terra"][1]


@pytest.mark.parametrize("code", [130, 143])
def test_signal_stops_are_not_verified(completed: Path, code: int) -> None:
    (completed / "REPORT.md").unlink()
    log = completed / "job.log"
    log.write_text("stopped")
    exec_pipeline.run_post(
        exec_pipeline.ExecEvent(
            task=str(completed),
            route="th_job_start",
            exit_code=code,
            ended_at="now",
            output_paths=[str(log)],
        )
    )
    assert (
        json.loads((completed / ".th_auto_adopt_decision.json").read_text())["reason"]
        == "stopped_by_signal"
    )
    assert not (completed / ".th_adopt").exists()
    (completed / "REPORT.md").write_text("결과: 2\n")
    (completed / "FAILED").touch()
    from team_harness.auto_adopt import launch

    assert not launch(completed)
    assert (
        json.loads((completed / ".th_auto_adopt_decision.json").read_text())["reason"]
        == "stopped_by_signal"
    )


def test_success_after_failed_evidence_does_not_verify(completed: Path) -> None:
    from team_harness.auto_adopt import launch

    (completed / "REPORT.md").unlink()
    log = completed / "job.log"
    log.write_text("failed")
    (completed / "exec_failure_evidence.json").write_text(
        json.dumps(
            {
                "task": str(completed),
                "exit_code": 127,
                "ended_at": "now",
                "output_paths": [str(log)],
            }
        )
    )
    (completed / "DONE").touch()
    exec_pipeline.run_post(
        exec_pipeline.ExecEvent(
            task=str(completed),
            route="th_job_start",
            exit_code=0,
            ended_at="now",
            output_paths=[str(log)],
        )
    )
    assert not launch(completed)
    assert not (completed / ".th_adopt").exists()


def test_multiple_failure_events_start_only_once(completed: Path) -> None:
    (completed / "REPORT.md").unlink()
    log = completed / "job.log"
    log.write_text("failed")
    for code in (137, 127):
        exec_pipeline.run_post(
            exec_pipeline.ExecEvent(
                task=str(completed),
                route="th_job_start",
                exit_code=code,
                ended_at="now",
                output_paths=[str(log)],
            )
        )
    data = json.loads((completed / ".th_adopt/crosscheck.json").read_text())
    assert "exit 137" in data["claim"]
    assert (
        json.loads((completed / ".th_auto_adopt_decision.json").read_text())["reason"]
        == "duplicate"
    )


def test_running_worker_failure_is_deferred(completed: Path) -> None:
    (completed / "REPORT.md").unlink()
    (completed / "worker.pid").write_text(str(os.getpid()))
    (completed / "STATUS").write_text("START step=tests replay=safe\n")
    log = completed / "job.log"
    log.write_text("one test failed")
    exec_pipeline._auto_adopt(
        exec_pipeline.ExecEvent(
            task=str(completed),
            route="th_job_start",
            exit_code=1,
            ended_at="now",
            output_paths=[str(log)],
        )
    )
    assert not (completed / ".th_auto_adopt").exists()
    assert (
        json.loads((completed / ".th_auto_adopt_decision.json").read_text())["reason"]
        == "task_still_running"
    )


def test_quota_failure_is_excluded(completed: Path) -> None:
    (completed / "REPORT.md").unlink()
    log = completed / "codex.log"
    log.write_text("ERROR: You've hit your usage limit.")
    exec_pipeline._auto_adopt(
        exec_pipeline.ExecEvent(
            task=str(completed),
            route="th_launch",
            exit_code=1,
            ended_at="now",
            output_paths=[str(log)],
        )
    )
    assert not (completed / ".th_auto_adopt").exists()
    assert (
        json.loads((completed / ".th_auto_adopt_decision.json").read_text())["reason"]
        == "quota_or_auth"
    )


def test_old_worklog_failure_is_not_reverified(completed: Path) -> None:
    from team_harness.auto_adopt import launch

    (completed / "REPORT.md").unlink()
    (completed / "WORKLOG.md").write_text("old work")
    (completed / "FAILED").write_text("old failure")
    assert not launch(completed)
    assert not (completed / ".th_auto_adopt").exists()


def test_worker_launch_waits_for_final_watch_decision(
    completed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from team_harness import auto_adopt

    (completed / "REPORT.md").unlink()
    (completed / "FAILED").write_text("failed")
    log = completed / "codex.log"
    log.write_text("execution failed")
    calls: list[object] = []
    monkeypatch.setattr(
        auto_adopt.subprocess, "Popen", lambda *a, **kw: calls.append(a)
    )
    exec_pipeline._auto_adopt(
        exec_pipeline.ExecEvent(
            task=str(completed),
            route="th_launch",
            exit_code=1,
            ended_at="now",
            output_paths=[str(log)],
        )
    )
    assert not calls
    assert not (completed / ".th_auto_adopt").exists()
    (completed / ".th_daemon.auto_continue").touch()
    assert auto_adopt.launch(completed)
    assert len(calls) == 1
    assert not auto_adopt.launch(completed)
    assert len(calls) == 1


def test_unfinished_status_without_worker_is_deferred(completed: Path) -> None:
    (completed / "REPORT.md").unlink()
    (completed / "STATUS").write_text(
        "2020-01-01 00:00:00 START step=tests replay=safe\n"
    )
    log = completed / "job.log"
    log.write_text("test failed")
    exec_pipeline._auto_adopt(
        exec_pipeline.ExecEvent(
            task=str(completed),
            route="th_job_start",
            exit_code=1,
            ended_at="now",
            output_paths=[str(log)],
        )
    )
    assert not (completed / ".th_auto_adopt").exists()
    assert (
        json.loads((completed / ".th_auto_adopt_decision.json").read_text())["reason"]
        == "task_still_running"
    )


def test_watchd_does_not_reverify_old_failed_worklog(completed: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    (completed / "REPORT.md").unlink()
    (completed / "WORKLOG.md").write_text("old work\n")
    (completed / "FAILED").write_text("old failure\n")
    watch = Path(os.environ["TH_WATCH_DIR"])
    watch.mkdir(parents=True, exist_ok=True)
    (watch / "tasks.txt").write_text(str(completed) + "\n")
    env = dict(os.environ, TH_ONCE="1", TH_JEV_WATCH="off", TEAM_HARNESS_JEV="0")
    for _ in range(2):
        subprocess.run(
            [str(root / "scripts/th-watchd.sh")],
            env=env,
            check=True,
            capture_output=True,
            timeout=20,
        )
    assert not (completed / ".th_auto_adopt").exists()
    assert not (completed / ".th_adopt").exists()


@pytest.mark.parametrize("case", ["done", "experiment", "worklog", "log_only"])
def test_launch_unknown_exit_watchd_final_event(tmp_path: Path, case: str) -> None:
    """Exercise the real launch pre, watchd post, and final decision path."""
    root = Path(__file__).resolve().parents[2]
    home = tmp_path / "home"
    owner = tmp_path / "owner"
    watch = tmp_path / "watch"
    task = tmp_path / "task"
    for path in (home, owner / ".claude", watch, task):
        path.mkdir(parents=True, exist_ok=True)
    (task / ".th_owner").write_text(str(owner))
    kind = "experiment" if case == "experiment" else "code"
    (task / "task.md").write_text(f"---\nkind: {kind}\ntask_key: example\n---\n")
    (task / "codex.log").write_text("worker failed normally\n")
    (watch / "tasks.txt").write_text(str(task) + "\n")
    (watch / "quota_lock.codex").write_text("hold expires=9999999999\n")
    env = dict(
        os.environ,
        HOME=str(home),
        TH_WATCH_DIR=str(watch),
        TH_INBOX_OWNER=str(owner),
        TH_WORKSPACE=str(owner),
        TH_ONCE="1",
        TH_JEV_WATCH="off",
        TEAM_HARNESS_JEV="0",
        TH_QUOTA_LOCK="1",
    )
    for key in (
        "TH_EXEC_ID",
        "TH_EXEC_EVENT_ID",
        "TH_AUTO_ADOPT",
        "TH_OBSERVED_VERIFY",
    ):
        env.pop(key, None)
    pipeline = [str(root / "scripts/th-env.sh"), "-m", "team_harness.launch_pipeline"]
    subprocess.run(
        [*pipeline, "pre", str(task), "th_launch", "codex", "codex"],
        env=env,
        check=True,
    )
    if case in ("done", "experiment"):
        (task / "REPORT.md").write_text(f"결과: {0 if case == 'experiment' else 2}\n")
        (task / "DONE").touch()
    else:
        (task / "FAILED").write_text("failed\n")
        if case == "worklog":
            (task / "WORKLOG.md").write_text("failure details\n")
    for index in range(3):
        subprocess.run(
            [str(root / "scripts/th-watchd.sh")],
            env=env,
            check=True,
            capture_output=True,
            timeout=20,
        )
        if index == 1 and case in ("worklog", "log_only"):
            (task / ".th_daemon.auto_continue").touch()
    evidence = json.loads((task / "exec_failure_evidence.json").read_text())
    assert evidence["exit_code"] is None
    assert (task / ".th_auto_adopt_quota").exists()
    inbox = (owner / ".claude/inbox.md").read_text()
    assert inbox.count("자동 검증 대기(쿼터)") == 1


def test_launch_pre_clears_previous_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from team_harness import launch_pipeline

    monkeypatch.delenv("TH_EXEC_ID", raising=False)
    monkeypatch.delenv("TH_EXEC_EVENT_ID", raising=False)
    monkeypatch.setattr(launch_pipeline, "run_pre", lambda event: None)
    evidence = tmp_path / "exec_failure_evidence.json"
    evidence.write_text("old")
    launch_pipeline.pre(str(tmp_path), "th_launch", "codex", ["codex"])
    assert not evidence.exists()


@pytest.mark.parametrize("code", [130, 143])
def test_signal_only_blocks_failure_without_done(completed: Path, code: int) -> None:
    from team_harness.auto_adopt import _stopped_by_signal

    (completed / "exec_failure_evidence.json").write_text(
        json.dumps({"task": str(completed), "exit_code": code})
    )
    assert _stopped_by_signal(completed)
    (completed / "DONE").touch()
    assert not _stopped_by_signal(completed)


def test_capacity_rejection_waits_then_retries(
    completed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from team_harness import auto_adopt
    from team_harness import crosscheck

    monkeypatch.setenv("TH_NO_DAEMON", "1")
    real_run = subprocess.run
    calls = []

    def admission(args: Any, **kwargs: Any) -> Any:
        if str(args[0]).endswith("/th-launch.sh"):
            calls.append(args)
            if len(calls) == 1:
                return subprocess.CompletedProcess(
                    args, 4, "", "codex 동시 실행 2개 상한"
                )
            return subprocess.CompletedProcess(args, 0, "launched", "")
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", admission)
    post(completed)
    folder = completed / ".th_adopt"
    pending = folder / ".admission_pending"
    assert pending.is_file()
    assert crosscheck.adopt_history(completed) == []
    assert crosscheck.verdict(folder)[1]["terra"][0] == "RUNNING"
    data = json.loads(pending.read_text())
    auto_adopt.retry(folder)
    assert len(calls) == 1
    data["next"] = 0
    pending.write_text(json.dumps(data))
    auto_adopt.retry(folder)
    assert len(calls) == 2
    assert not pending.exists()
    assert not (folder / "terra/LAUNCH_FAILED").exists()


def test_capacity_retry_cancels_if_task_restarted(
    completed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from team_harness import auto_adopt

    monkeypatch.setenv("TH_NO_DAEMON", "1")
    real_run = subprocess.run
    calls = []

    def admission(args: Any, **kwargs: Any) -> Any:
        if str(args[0]).endswith("/th-launch.sh"):
            calls.append(args)
            return subprocess.CompletedProcess(args, 4, "", "codex 동시 실행 2개 상한")
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", admission)
    post(completed)
    folder = completed / ".th_adopt"
    (completed / "worker.pid").write_text("99999999")
    auto_adopt.retry(folder)
    assert (folder / ".admission_cancelled").exists()
    assert len(calls) == 1


@pytest.mark.parametrize(
    "route", ["th_job_start", "path_shim", "claude_hook", "agy_hook", "", "session-id"]
)
def test_worker_subjob_excluded_before_evidence(completed: Path, route: str) -> None:
    log = completed / "job.log"
    log.write_text("failure")
    exec_pipeline._auto_adopt(
        exec_pipeline.ExecEvent(
            task=str(completed),
            role="worker",
            route=route,
            exit_code=1,
            ended_at="now",
            output_paths=[str(log)],
        )
    )
    assert not (completed / "exec_failure_evidence.json").exists()
    assert not (completed / ".th_auto_adopt").exists()
    assert (
        json.loads((completed / ".th_auto_adopt_decision.json").read_text())["reason"]
        == "worker_subjob"
    )


def test_job_only_watcher_rechecks_worker_role(completed: Path) -> None:
    from team_harness.auto_adopt import launch

    (completed / ".th_job_only").touch()
    (completed / ".th_job_exec_event").write_text(
        json.dumps({"role": "worker", "route": "th_job_start"})
    )
    assert not launch(completed)
    assert (
        json.loads((completed / ".th_auto_adopt_decision.json").read_text())["reason"]
        == "worker_subjob"
    )


@pytest.mark.parametrize("done", [False, True])
def test_taken_over_failure_excluded_but_done_allowed(
    completed: Path, monkeypatch: pytest.MonkeyPatch, done: bool
) -> None:
    from team_harness import auto_adopt

    (completed / "FAILED").touch()
    (completed / ".th_taken_over").touch()
    if done:
        (completed / "FAILED").unlink()
        (completed / "DONE").touch()
    calls: list[object] = []
    monkeypatch.setattr(
        auto_adopt.subprocess, "Popen", lambda *a, **kw: calls.append(a)
    )
    assert auto_adopt.launch(completed) == done
    if not done:
        assert (
            json.loads((completed / ".th_auto_adopt_decision.json").read_text())[
                "reason"
            ]
            == "coordinator_took_over"
        )
