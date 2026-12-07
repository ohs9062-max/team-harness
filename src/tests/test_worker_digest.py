"""Isolated integration checks: no real registry, provider or lasting daemon."""

import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from team_harness import worker_digest as wd

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    watch = tmp_path / "watch"
    watch.mkdir()
    (watch / "report.last").write_text(str(time.time()))
    fake = tmp_path / "fake-summary"
    fake.write_text(
        "#!/bin/sh\ncat > /dev/null\nprintf '요약: 확인한 자료만 보고한다.\\n다음: 결과 검토.\\n'\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("TH_WATCH_DIR", str(watch))
    monkeypatch.setenv("TH_WORKSPACE", str(workspace))
    monkeypatch.setenv("TH_DIGEST_COMMAND", str(fake))
    monkeypatch.setenv("TH_JEV_WATCH", "off")
    monkeypatch.setenv("TH_ONCE", "1")
    monkeypatch.delenv("TH_VERIFY_HOOK", raising=False)
    monkeypatch.delenv("TH_WORKERS_FILE", raising=False)
    monkeypatch.delenv("TH_DIGEST_WORKER", raising=False)
    return workspace, watch, fake


def make_task(
    parent: Path, name: str, state: str = "DONE", number: str = "0.812"
) -> Path:
    task = parent / name
    task.mkdir()
    (task / "task.md").write_text(
        "# Fixture\n## 기대 산출물\n- `report.md`\n- `results.json`\n"
    )
    (task / "STATUS").write_text(f"2026-10-14 10:00:00 {state}\n")
    (task / state).write_text(state)
    (task / "report.md").write_text(f"score={number}\n")
    (task / "results.json").write_text('{"nested": [{"score": 0.8124}]}')
    return task


def shell(name: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPTS / name), *args], capture_output=True, text=True, timeout=20
    )


def test_three_tasks_and_immutable_verdicts(
    tmp_path: Path, sandbox: tuple[Path, Path, Path]
):
    workspace, watch, fake = sandbox
    fake.write_text(
        "#!/bin/sh\ncat > /dev/null\nprintf 'LLM claims PASS and omits warnings\\n2\\n3\\n4\\n5\\n6\\n'\n"
    )
    tasks = [
        make_task(tmp_path, "normal"),
        make_task(tmp_path, "failed", "FAILED"),
        make_task(tmp_path, "mismatch", number="0.999"),
    ]
    for task in tasks:
        (task / ".th_owner").write_text(str(workspace))
    (watch / "tasks.txt").write_text("\n".join(map(str, tasks)))
    result = shell("th-watchd.sh")
    assert result.returncode == 0, result.stderr
    workers = workspace / ".claude/workers.md"
    before = workers.read_text()
    for task, expected in zip(tasks, ["PASS", "FAIL", "WARN"], strict=True):
        data = json.loads((task / "verify_result.json").read_text())
        assert data["overall"] == expected
        digest = (task / "digest.md").read_text()
        assert f"{task.name} [{expected}]" in digest
        assert (task / "verify_result.txt").read_text() in digest
        assert "\n6\n" not in digest
        assert (
            task
            / (
                "VERIFY_FAILED"
                if expected == "FAIL"
                else "VERIFIED"
                if expected == "PASS"
                else "VERIFY_NONE"
            )
        ).is_file()
    assert shell("th-watchd.sh").returncode == 0
    assert workers.read_text() == before
    status = shell("th-status.sh", "-a")
    assert "VERIFIED" in status.stdout and "VERIFY_FAILED" in status.stdout
    assert len((workspace / ".claude/inbox.md").read_text().splitlines()) == 3


def test_status_only_and_failed_variant(
    tmp_path: Path, sandbox: tuple[Path, Path, Path]
):
    task = make_task(tmp_path, "status")
    (task / "DONE").unlink()
    assert wd.terminal_status(task) == "DONE"
    (task / "FAILED.quota").write_text("quota")
    assert wd.verify(task)[0]["overall"] == "FAIL"
    _, watch, _ = sandbox
    (watch / "tasks.txt").write_text(str(task) + "\n")
    status = shell("th-status.sh", "-a").stdout
    assert "실패" in status and "VERIFY_FAILED" in status
    (task / "FAILED.quota").unlink()
    (task / "STATUS").write_text("DONE\nRUN later\n")
    assert wd.terminal_status(task) == ""
    assert wd.verify(task)[0]["overall"] == "FAIL"


def test_numeric_evidence_is_not_configuration(
    tmp_path: Path, sandbox: tuple[Path, Path, Path]
):
    task = make_task(tmp_path, "numbers", number="0.123")
    (task / "config.json").write_text('{"score": 0.123}')
    assert wd.check_numeric(task)["verdict"] == "WARN"
    (task / "results.json").unlink()
    assert wd.check_numeric(task)["verdict"] == "SKIP"
    (task / "report.md").rename(task / "RESULTS.md")
    (task / "results.json").write_text('{"score": "0.12349"}')
    assert wd.check_numeric(task)["verdict"] == "PASS"
    (task / "results.json").write_text("broken")
    assert wd.check_numeric(task)["verdict"] == "WARN"


def test_artifacts_and_parent_hook(
    tmp_path: Path, sandbox: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
):
    task = make_task(tmp_path, "hooks")
    (task / "task.md").write_text(
        "## 기대 산출물\n- `images/`: 2개 파일\n## Other\n`not_required`\n"
    )
    images = task / "images"
    images.mkdir()
    (images / "a.png").touch()
    assert wd.check_artifacts(task)["verdict"] == "FAIL"
    (images / "b.png").touch()
    assert wd.check_artifacts(task)["verdict"] == "PASS"
    hook = tmp_path / "verify_hooks.py"
    hook.write_text(
        'print(\'{"items":{"domain":{"verdict":"WARN","reason":"domain warning"}}}\')'
    )
    data, text = wd.verify(task)
    assert data["overall"] == "WARN" and "domain warning" in text
    hook.write_text('print("invalid")')
    assert wd.verify(task)[0]["overall"] == "FAIL"
    monkeypatch.setenv("TH_VERIFY_HOOK", str(tmp_path / "missing.py"))
    assert wd.verify(task)[0]["overall"] == "FAIL"


def test_verify_script_is_one_item_and_reruns_without_declared_inputs(
    tmp_path: Path, sandbox: tuple[Path, Path, Path]
):
    task = make_task(tmp_path, "script")
    (task / "verify.sh").write_text("echo run >> attempts\nexit 1\n")
    assert wd.verify(task)[0]["items"]["verify"]["verdict"] == "FAIL"
    assert wd.verify(task)[0]["overall"] == "FAIL"
    assert (task / "attempts").read_text().splitlines() == ["run", "run"]


@pytest.mark.parametrize("mode", ["quota", "failure", "timeout"])
def test_summary_fallback(
    tmp_path: Path,
    sandbox: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
):
    workspace, watch, fake = sandbox
    task = make_task(tmp_path, "fallback")
    if mode == "quota":
        (watch / "quota_lock.agy").write_text("locked")
        fake.write_text("#!/bin/sh\nexit 99\n")
    elif mode == "failure":
        fake.write_text("#!/bin/sh\nexit 1\n")
    else:
        fake.write_text("#!/bin/sh\ncat > /dev/null\nsleep 20\n")
        monkeypatch.setenv("TH_DIGEST_TIMEOUT", "0.1")
    wd.digest(task)
    content = (task / "digest.md").read_text()
    assert content == (workspace / ".claude/workers.md").read_text()
    assert "[PASS]" in content
    assert "요약:" not in content


def test_output_override_and_archive(tmp_path: Path, sandbox: tuple[Path, Path, Path]):
    workspace, _, _ = sandbox
    task = make_task(tmp_path, "archive")
    target = workspace / "custom/workers.md"
    target.parent.mkdir()
    old = "".join(f"## old {i}\n" + "line\n" * 8 + "\n" for i in range(25))
    target.write_text(old)
    (task / ".th_workers_file").write_text(str(target))
    wd.digest(task)
    content = target.read_text()
    archived = target.with_name("workers_archive.md").read_text()
    assert len(content.splitlines()) <= 200
    assert content.startswith("## ") and "archive [PASS]" in content
    assert "## old 24" in archived
    assert content[content.index("## old 0") :] + archived == old


def test_provider_flags_and_fixed_prompt(sandbox: tuple[Path, Path, Path]):
    assert wd.FIXED_PROMPT.startswith("verify 결과")
    os.environ.pop("TH_DIGEST_COMMAND")
    agy = wd.summary_command("agy", "", Path("output"))
    assert "--sandbox" in agy and agy[agy.index("--mode") + 1] == "plan"
    claude = wd.summary_command("claude", "", Path("output"))
    assert claude[claude.index("--tools") + 1] == ""
    codex = wd.summary_command("codex", "", Path("output"))
    assert codex[codex.index("--sandbox") + 1] == "read-only"
    assert all("dangerously" not in arg for arg in agy + claude + codex)


def test_reparented_agy_and_zombie(tmp_path: Path, sandbox: tuple[Path, Path, Path]):
    task = make_task(tmp_path, "pid")
    (task / "DONE").unlink()
    (task / "STATUS").write_text("RUN")
    fake = tmp_path / "agy"
    fake.write_text("#!/bin/sh\nsleep 20\n")
    fake.chmod(0o755)
    process = subprocess.Popen([str(fake), str(task)], start_new_session=True)
    try:
        assert process.pid in wd.live_pids(task)
        assert wd.check_state(task)["verdict"] == "WARN"
        _, watch, _ = sandbox
        (watch / "tasks.txt").write_text(str(task) + "\n")
        assert "중단?" not in shell("th-status.sh").stdout
    finally:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    assert process.pid not in wd.live_pids(task)


@pytest.mark.parametrize("event", ["done", "failed", "dead", "quota", "stall"])
@pytest.mark.usefixtures("quota_enabled")
def test_watch_events_and_no_duplicate(
    tmp_path: Path,
    sandbox: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    event: str,
):
    workspace, watch, _ = sandbox
    task = make_task(tmp_path, event)
    (task / ".th_owner").write_text(str(workspace))
    (task / "DONE").unlink()
    (task / "STATUS").write_text(
        {"done": "DONE ok", "failed": "FAILED reason"}.get(event, "RUN")
    )
    process = None
    if event == "quota":
        (task / "agy.log").write_text("ERROR: quota exceeded\n")
    elif event == "stall":
        process = subprocess.Popen(["sleep", "20"])
        (task / "job.pid").write_text(str(process.pid))
        monkeypatch.setenv("TH_STALL_SEC", "1")
        script = f'source "{SCRIPTS / "th-watch-lib.sh"}"; printf "%s:%s|%s\\n" "$(cpu_ticks {process.pid})" "$(latest_signature \'{task}\')" "$(($(date +%s)-2))" > "{task}/.th_sig"'
        subprocess.run(["bash", "-c", script], check=True)
    (watch / "tasks.txt").write_text(str(task) + "\n")
    try:
        assert shell("th-watchd.sh").returncode == 0
        content = (task / "digest.md").read_text()
        assert (task / f".th_digest.{event}").is_file()
        assert shell("th-watchd.sh").returncode == 0
        assert (task / "digest.md").read_text() == content
        if event == "quota":
            assert (watch / "quota_lock.agy").is_file()
            assert "요약:" not in content
    finally:
        if process:
            process.terminate()
            process.wait(timeout=5)


def test_digest_serializes_requests(tmp_path: Path, sandbox: tuple[Path, Path, Path]):
    workspace, _, fake = sandbox
    activity = tmp_path / "activity"
    fake.write_text(
        f"#!/bin/sh\ncat > /dev/null\necho start >> '{activity}'\nsleep 0.1\necho end >> '{activity}'\necho summary\n"
    )
    tasks = [make_task(tmp_path, f"parallel{i}") for i in range(3)]
    processes = [
        subprocess.Popen(
            [sys.executable, wd.__file__, "digest", str(task), "--event", "done"]
        )
        for task in tasks
    ]
    try:
        for process in processes:
            assert process.wait(timeout=10) == 0
        content = (workspace / ".claude/workers.md").read_text()
        assert content.count("## ") == 3
        assert activity.read_text().splitlines() == ["start", "end"] * 3
        for task in tasks:
            assert task.name in content
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)


def test_daemon_loop_does_not_wait_for_summary(
    tmp_path: Path, sandbox: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
):
    workspace, watch, fake = sandbox
    gate = tmp_path / "gate"
    fake.write_text(f"#!/bin/sh\ncat > /dev/null\nread line < '{gate}'\necho summary\n")
    os.mkfifo(gate)
    task = make_task(tmp_path, "background")
    (task / ".th_owner").write_text(str(workspace))
    (watch / "tasks.txt").write_text(str(task) + "\n")
    monkeypatch.setenv("TH_ONCE", "0")
    monkeypatch.setenv("TH_POLL_SEC", "1")
    daemon = subprocess.Popen(
        [str(SCRIPTS / "th-watchd.sh")],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # Opening a FIFO waits on the actual summary process instead of polling.
        with gate.open("w") as stream:
            assert (workspace / ".claude/inbox.md").is_file()
            assert daemon.poll() is None
            stream.write("release\n")
        daemon.terminate()
        daemon.wait(timeout=5)
        # Kill any group member still completing after daemon shutdown.
    finally:
        try:
            os.killpg(daemon.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        if daemon.poll() is None:
            daemon.wait(timeout=5)


@pytest.mark.usefixtures("quota_enabled")
def test_summary_quota_locks_remaining_requests(
    tmp_path: Path, sandbox: tuple[Path, Path, Path]
):
    _, watch, fake = sandbox
    calls = tmp_path / "calls"
    fake.write_text(
        f"#!/bin/sh\ncat > /dev/null\necho call >> '{calls}'\necho 'ERROR: rate limit exceeded' >&2\nexit 1\n"
    )
    for name in ("first", "remaining"):
        wd.digest(make_task(tmp_path, name))
    assert (watch / "quota_lock.agy").is_file()
    assert calls.read_text().splitlines() == ["call"]


def test_new_event_id_and_artifact_activity(
    tmp_path: Path, sandbox: tuple[Path, Path, Path]
):
    workspace, _, _ = sandbox
    task = make_task(tmp_path, "episodes")
    wd.digest(task, "stall", "episode1")
    wd.digest(task, "stall", "episode1")
    wd.digest(task, "stall", "episode2")
    assert (workspace / ".claude/workers.md").read_text().count("## ") == 2
    command = [
        "bash",
        "-c",
        f'source "{SCRIPTS / "th-watch-lib.sh"}"; latest_signature "$1"',
        "bash",
        str(task),
    ]
    before = subprocess.check_output(command, text=True)
    (task / "predictions.bin").write_bytes(b"artifact")
    after = subprocess.check_output(command, text=True)
    assert before != after
    (task / "digest.md").write_text("bookkeeping")
    assert subprocess.check_output(command, text=True) == after


def test_summary_isolation_failure_keeps_verdict(
    tmp_path: Path, sandbox: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
):
    task = make_task(tmp_path, "isolation")
    monkeypatch.delenv("TH_DIGEST_COMMAND")
    monkeypatch.setattr(wd.shutil, "which", lambda _command: None)
    wd.digest(task)
    assert (task / "verify_result.txt").read_text() in (task / "digest.md").read_text()
    assert "[PASS]" in (task / "digest.md").read_text()


def test_quota_without_error_prefix(tmp_path: Path, sandbox: tuple[Path, Path, Path]):
    _, watch, _ = sandbox
    task = make_task(tmp_path, "resource_error")
    (task / "DONE").unlink()
    (task / "STATUS").write_text("RUN")
    (task / "agy.log").write_text("API response: RESOURCE_EXHAUSTED: quota exceeded\n")
    (watch / "tasks.txt").write_text(str(task) + "\n")
    assert shell("th-watchd.sh").returncode == 0
    assert (watch / "quota_lock.agy").is_file()
    assert (task / ".th_digest.quota").is_file()


def test_artifacts_resolve_repo_relative_path_and_verify_clears_pythonpath(
    tmp_path: Path, sandbox: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
):
    workspace, _, _ = sandbox
    task = make_task(tmp_path, "repo_relative")
    (task / "task.md").write_text(
        "# Fixture\n## 기대 산출물\n- `_outputs/repo_relative/RESULTS.md`\n",
        encoding="utf-8",
    )
    output = workspace / "_outputs" / "repo_relative"
    output.mkdir(parents=True)
    (output / "RESULTS.md").write_text("ok\n", encoding="utf-8")
    (task / ".th_worktree").write_text(str(workspace), encoding="utf-8")
    assert wd.check_artifacts(task)["verdict"] == "PASS"

    verify = task / "verify.sh"
    verify.write_text(
        '#!/usr/bin/env bash\ntest -z "${PYTHONPATH-}"\n', encoding="utf-8"
    )
    monkeypatch.setenv("PYTHONPATH", "/opt/ros/jazzy")
    assert wd.check_script(task)["verdict"] == "PASS"


def test_none_marker_exclusive_and_status(
    tmp_path: Path, sandbox: tuple[Path, Path, Path]
):
    task = tmp_path / "empty"
    task.mkdir()
    (task / "DONE").touch()
    (task / "VERIFIED").touch()
    (task / "VERIFY_FAILED").touch()
    assert wd.verify(task)[0]["overall"] == "WARN 검증 없음"
    assert (task / "VERIFY_NONE").is_file()
    assert not (task / "VERIFIED").exists() and not (task / "VERIFY_FAILED").exists()
    (sandbox[1] / "tasks.txt").write_text(str(task) + "\n")
    assert "검증 없음" in shell("th-status.sh", "-a").stdout
    (task / "verify.sh").write_text("#!/bin/sh\nexit 0\n")
    (task / "verify.sh").chmod(0o755)
    assert wd.verify(task)[0]["overall"] == "PASS"
    assert (task / "VERIFIED").exists() and not (task / "VERIFY_NONE").exists()
    (task / "verify.sh").write_text("#!/bin/sh\nexit 1\n")
    assert wd.verify(task)[0]["overall"] == "FAIL"
    assert (task / "VERIFY_FAILED").exists() and not (task / "VERIFIED").exists()


def test_reclassify_dry_run_and_apply(tmp_path: Path, sandbox: tuple[Path, Path, Path]):
    tasks = []
    for name, verdict in [("target", "SKIP"), ("keep", "PASS")]:
        task = tmp_path / name
        task.mkdir()
        (task / "VERIFIED").write_text("old")
        (task / "verify_result.json").write_text(
            json.dumps(
                {
                    "overall": "PASS",
                    "items": {
                        "상태": {"verdict": "PASS"},
                        "verify": {"verdict": verdict},
                    },
                }
            )
        )
        tasks.append(task)
    registry = sandbox[1] / "tasks.txt"
    registry.write_text("\n".join(map(str, tasks)))
    before = (tasks[0] / "verify_result.json").read_bytes()
    dry = shell(
        "th-verify.sh", "--reclassify", "--dry-run", "--registry", str(registry)
    )
    assert (
        dry.returncode == 0
        and str(tasks[0]) in dry.stdout
        and str(tasks[1]) not in dry.stdout
    )
    assert (tasks[0] / "verify_result.json").read_bytes() == before
    assert sorted(p.name for p in tasks[0].iterdir()) == [
        "VERIFIED",
        "verify_result.json",
    ]
    result = shell("th-verify.sh", "--reclassify", "--registry", str(registry))
    assert result.returncode == 0 and str(tasks[0]) in result.stdout
    assert (
        json.loads((tasks[0] / "verify_result.json").read_text())["overall"]
        == "WARN 검증 없음"
    )
    assert (tasks[0] / "VERIFY_NONE").exists() and not (tasks[0] / "VERIFIED").exists()
    assert (tasks[1] / "VERIFIED").exists()


def test_failed_check_reports_raw_tail_and_log(tmp_path: Path):
    (tmp_path / "verify.sh").write_text(
        "printf 'one\\ntwo\\nthree\\nfour\\nfive\\n'\n"
        "printf 'FAILED t.py::test_x'\n"
        "printf '[a b] - error\\n' >&2\nexit 1\n"
    )
    result = wd.check_script(tmp_path)
    assert result["verdict"] == "FAIL"
    assert result["script_exit_code"] == "1"
    assert f"출력: {tmp_path / 'verify_output.log'}" in result["reason"]
    assert result["reason"].endswith(
        "two ⏎ three ⏎ four ⏎ five ⏎ FAILED t.py::test_x[a b] - error"
    )
    assert len(result["reason"].splitlines()) == 1
    assert (tmp_path / "verify_output.log").read_text().startswith("one\n")


def test_failed_check_reason_is_one_line_with_newline_in_task_path(tmp_path: Path):
    task = tmp_path / "task\nname"
    task.mkdir()
    (task / "verify.sh").write_text("printf 'failure\\n'\nexit 1\n")
    result = wd.check_script(task)
    assert result["verdict"] == "FAIL"
    assert len(result["reason"].splitlines()) == 1
    assert "task ⏎ name/verify_output.log" in result["reason"]


def test_failed_check_tail_limits_line_length(tmp_path: Path):
    (tmp_path / "verify.sh").write_text("printf '%0205d\\n' 0\nexit 1\n")
    result = wd.check_script(tmp_path)
    assert result["reason"].endswith("0" * 205)
    assert (tmp_path / "verify_output.log").read_text() == "0" * 205 + "\n"


@pytest.mark.parametrize("declared", [False, True])
def test_changed_verification_input_invalidates_pass(tmp_path: Path, declared: bool):
    (tmp_path / "DONE").touch()
    (tmp_path / "value.txt").write_text("good")
    (tmp_path / "verify.sh").write_text('test "$(cat value.txt)" = good\n')
    if declared:
        (tmp_path / "verify_inputs.json").write_text('["value.txt"]')
    assert wd.check_script(tmp_path)["verdict"] == "PASS"
    (tmp_path / "value.txt").write_text("bad")
    assert wd.check_script(tmp_path)["verdict"] == "FAIL"


@pytest.mark.parametrize(
    "prefix",
    [
        b"verification-evidence-v5\0",
        b"verification-evidence-v4\0",
        b"verification-evidence-v3\0",
        b"verification-evidence-v2\0",
        b"",
    ],
)
def test_old_verification_cache_is_not_reused(tmp_path: Path, prefix: bytes):
    script = tmp_path / "verify.sh"
    script.write_text("echo run >> attempts\n")
    manifest = tmp_path / "verify_inputs.json"
    manifest.write_text('["input"]')
    input_path = tmp_path / "input"
    input_path.write_text("stable")
    digest = hashlib.sha256(prefix + script.read_bytes())
    digest.update(str(tmp_path).encode())
    digest.update(manifest.read_bytes())
    digest.update(b"0")
    digest.update(str(input_path).encode())
    digest.update(input_path.read_bytes())
    (tmp_path / ".th_verify_script.json").write_text(
        json.dumps({"key": digest.hexdigest(), "item": {"verdict": "FAIL"}})
    )
    assert wd.check_script(tmp_path)["verdict"] == "PASS"
    assert (tmp_path / "attempts").read_text().splitlines() == ["run"]
    assert wd.check_script(tmp_path)["verdict"] == "PASS"
    assert (tmp_path / "attempts").read_text().splitlines() == ["run"]


def test_force_verification_bypasses_declared_cache(tmp_path: Path):
    (tmp_path / "input").write_text("stable")
    (tmp_path / "verify_inputs.json").write_text('["input"]')
    (tmp_path / "verify.sh").write_text("echo run >> attempts\n")
    assert wd.check_script(tmp_path)["verdict"] == "PASS"
    assert wd.check_script(tmp_path)["verdict"] == "PASS"
    assert (tmp_path / "attempts").read_text().splitlines() == ["run"]
    wd.check_script(tmp_path, force=True)
    assert (tmp_path / "attempts").read_text().splitlines() == ["run", "run"]


def test_cause_warnings_th_verify(tmp_path: Path, sandbox: tuple[Path, Path, Path]):
    task = make_task(tmp_path, "cause")
    (task / "task.md").write_text("## 원인 가설\n설정 오류\n")
    result = shell("th-verify.sh", str(task))
    assert result.returncode == 0
    text = (task / "verify_result.txt").read_text()
    assert "- 지시 원인: [WARN]" in text
    assert "- 증상 재현: [WARN]" in text
    (task / "task.md").write_text("## 원인 가설\n설정 오류\n## 증상 재현\n명령\n")
    (task / "REPORT.md").write_text("지시 원인: 지지\n")
    shell("th-verify.sh", str(task))
    text = (task / "verify_result.txt").read_text()
    assert "- 지시 원인: [WARN]" not in text
    assert "- 증상 재현: [WARN]" not in text


def test_failure_reason_routes_only_to_target_session(tmp_path: Path):
    task = tmp_path / "task"
    task.mkdir()
    (task / "verify.sh").write_text("printf 'secret-one\\nsecret-two\\n'\nexit 1\n")
    reason = wd.check_script(task)["reason"]
    owner = tmp_path / "owner"
    journal = owner / ".claude"
    journal.mkdir(parents=True)
    (journal / "inbox.md").write_text(f"event: {reason}\n")
    (journal / "inbox.routes").write_text("0\tsession-a\n")
    reader = SCRIPTS / "th-inbox-read.py"

    def read_session(key: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "TH_SESSION_KEY": key}
        return subprocess.run(
            [sys.executable, str(reader), str(owner), "0", "peek"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    a, b = read_session("session-a"), read_session("session-b")
    assert b.stdout == "" and b.returncode == 1
    assert len((journal / "inbox.md").read_text().splitlines()) == 1
    assert "secret-one ⏎ secret-two" in a.stdout


def test_reason_control_characters_and_tail_limit(tmp_path: Path):
    (tmp_path / "verify.sh").write_text(
        "printf 'first\\tvalue\\rtext\\n'; printf '%0700d\\n' 0; exit 1\n"
    )
    result = wd.check_script(tmp_path)
    tail = result["reason"].split("; ")[-1]
    assert len(tail) == 600
    assert tail.startswith("first value ⏎ text ⏎ ")
    assert "\t" not in result["reason"] and "\r" not in result["reason"]
    assert (
        (tmp_path / "verify_output.log")
        .read_bytes()
        .startswith(b"first\tvalue\ntext\n")
    )


def test_verify_capture_normalizes_crlf_and_replaces_invalid_bytes(tmp_path: Path):
    (tmp_path / "verify.sh").write_text("printf 'a\\r\\nb\\n\\377\\n'\n")
    assert wd.check_script(tmp_path)["verdict"] == "PASS"
    assert (tmp_path / "verify_output.log").read_bytes() == "a\nb\n�\n".encode()


@pytest.mark.parametrize(
    ("items", "expected"),
    [
        (
            {
                "status": {"verdict": "FAIL", "reason": "status failed"},
                "verify": {"verdict": "PASS", "reason": "verify passed"},
            },
            "FAIL: status failed",
        ),
        (
            {"verify": {"verdict": "FAIL", "reason": "verify failed"}},
            "FAIL: verify failed",
        ),
        (
            {
                "status": {"verdict": "FAIL", "reason": "status failed"},
                "verify": {"verdict": "FAIL", "reason": "verify failed"},
            },
            "FAIL: status failed; verify failed",
        ),
        ({"status": {"verdict": "FAIL"}}, "FAIL"),
    ],
)
def test_deliver_verification_fail_reason(
    tmp_path: Path, sandbox: tuple[Path, Path, Path], items: dict, expected: str
):
    workspace, watch, _ = sandbox
    task = make_task(tmp_path, "notice")
    (task / ".th_owner").write_text(str(workspace))
    (task / ".th_daemon.done").touch()
    (task / ".th_digest.done").touch()
    (task / "verify_result.json").write_text(
        json.dumps({"overall": "FAIL", "items": items})
    )
    (watch / "tasks.txt").write_text(str(task) + "\n")
    assert shell("th-watchd.sh").returncode == 0
    assert shell("th-watchd.sh").returncode == 0
    inbox = (workspace / ".claude/inbox.md").read_text()
    assert inbox.count("검증 결과") == 1
    assert f" | 완료 | {expected}\n" in inbox
    assert "verify passed" not in inbox


@pytest.mark.parametrize(
    ("event", "expected", "marker"),
    [
        ("stall", "WARN", "VERIFY_NONE"),
        ("done", "PASS", "VERIFIED"),
        ("dead", "FAIL", "VERIFY_FAILED"),
    ],
)
def test_verification_marker_matches_verdict(
    tmp_path: Path,
    sandbox: tuple[Path, Path, Path],
    event: str,
    expected: str,
    marker: str,
):
    task = make_task(tmp_path, "marker")
    result, _ = wd.verify(task, event)
    assert result["overall"] == expected
    assert {p.name for p in task.iterdir()} & {
        "VERIFIED",
        "VERIFY_NONE",
        "VERIFY_FAILED",
    } == {marker}


def test_pass_wins_skip_tie(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    task = tmp_path / "tie"
    task.mkdir()
    monkeypatch.setattr(wd, "check_state", lambda task: wd.item("SKIP", "skip"))
    monkeypatch.setattr(wd, "check_artifacts", lambda task: wd.item("PASS", "pass"))
    monkeypatch.setattr(wd, "check_numeric", lambda task: wd.item("SKIP", "skip"))
    monkeypatch.setattr(
        wd, "check_script", lambda task, force=False: wd.item("SKIP", "skip")
    )
    monkeypatch.setattr(wd, "check_hooks", lambda task: {})
    assert wd.verify(task)[0]["overall"] == "PASS"
    assert (task / "VERIFIED").is_file()
