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
