"""Tests for operational shell scripts (th-launch.sh, th-watch.sh, th-status.sh).

Ensures isolated execution via tmp_path, TH_WATCH_DIR, TH_WORKSPACE,
and mocked worker CLI binaries (codex, agy, claude) on PATH.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import time

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"


def _watchd_pids_for(watch_dir: Path) -> list[int]:
    """Return th-watchd processes whose environment targets ``watch_dir``."""
    expected = f"TH_WATCH_DIR={watch_dir}".encode()
    pids = []
    for proc_dir in Path("/proc").iterdir():
        if not proc_dir.name.isdigit():
            continue
        try:
            cmdline = (proc_dir / "cmdline").read_bytes()
            environ = (proc_dir / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"th-watchd.sh" in cmdline and expected in environ:
            pids.append(int(proc_dir.name))
    return pids


def _stop_watchd_for(watch_dir: Path) -> None:
    """Stop the session-owning daemon process for one isolated watch directory."""
    for pid in _watchd_pids_for(watch_dir):
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


@pytest.fixture
def test_env(tmp_path: Path):
    """Sets up an isolated environment with stub binaries and test directories."""
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir(parents=True, exist_ok=True)
    (watch_dir / "report.last").write_text(str(time.time()))
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    suffix_file = tmp_path / "worker_suffix.md"
    suffix_file.write_text(
        "## Test worker rules\nFollow instructions.\n", encoding="utf-8"
    )

    # Stub scripts for worker CLIs
    for cli_name in ("codex", "agy", "claude"):
        stub_path = bin_dir / cli_name
        stub_content = f"""#!/usr/bin/env bash
echo "{cli_name} invoked with $@"
"""
        stub_path.write_text(stub_content, encoding="utf-8")
        stub_path.chmod(
            stub_path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH
        )

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("CODEX_")
        and key not in ("ORCA_PANE_KEY", "CLAUDE_CODE_SESSION_ID", "TH_SESSION_KEY")
    }
    env["CLAUDECODE"] = "1"
    env["TH_WATCH_DIR"] = str(watch_dir)
    env["TH_WORKSPACE"] = str(workspace)
    env["TH_WORKER_SUFFIX"] = str(suffix_file)
    sessions_dir = tmp_path / "codex_sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    env["TH_CODEX_SESSIONS_DIR"] = str(sessions_dir)
    for override_key in (
        "TH_MAX_PARALLEL",
        "TH_HIGH_REASON",
        "TH_CODEX_REASON",
        "TH_IGNORE_BUDGET",
    ):
        env.pop(override_key, None)
    # Individual daemon-start tests opt in; ordinary th-launch tests must not leak one.
    env["TH_NO_DAEMON"] = "1"
    env["TH_DIGEST_COMMAND"] = "/bin/true"
    env["TH_TEST_MOCK_JEV"] = "1"
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

    yield {
        "watch_dir": watch_dir,
        "workspace": workspace,
        "bin_dir": bin_dir,
        "suffix_file": suffix_file,
        "env": env,
        "tmp_path": tmp_path,
    }

    _stop_watchd_for(watch_dir)
    for pid_file in tmp_path.rglob("worker.pid"):
        try:
            pid = int(pid_file.read_text().strip())
            environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
            if (
                f"TH_WATCH_DIR={watch_dir}".encode() in environ
                and os.getpgid(pid) == pid
            ):
                os.killpg(pid, signal.SIGTERM)
        except (OSError, ValueError):
            pass


def _create_task_dir(
    parent: Path, name: str = "task_1", title: str = "Test Task"
) -> Path:
    task_dir = parent / name
    task_dir.mkdir(parents=True, exist_ok=True)
    task_md = task_dir / "task.md"
    task_md.write_text(
        f"---\ntask_key: {name}\nfollow_up: normal\nkind: code\n---\n# {title}\nTask description.\n",
        encoding="utf-8",
    )
    return task_dir


def test_th_launch_appends_deterministic_step_recovery_summary(test_env: dict):
    task_dir = _create_task_dir(test_env["tmp_path"], "task_step_recovery")
    (task_dir / "STATUS").write_text(
        "\n".join(
            (
                "2026-10-23 10:00:00 START step=prepare replay=safe",
                "2026-10-23 10:01:00 END step=prepare rc=0 out=out/prepare",
                "2026-10-23 10:02:00 START step=eval replay=safe",
                "2026-10-23 10:03:00 START step=push replay=never",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    prompt_fifo = task_dir / "prompt.fifo"
    test_env["bin_dir"].joinpath("codex").write_text(
        f"#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > {prompt_fifo}\n",
        encoding="utf-8",
    )
    test_env["bin_dir"].joinpath("codex").chmod(0o755)

    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task_dir)],
        env=test_env["env"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    recovery = (task_dir / "RECOVERY.md").read_text(encoding="utf-8")
    assert "prepare(out=out/prepare)" in recovery
    assert "중단 replay=safe" in recovery and "eval" in recovery
    assert "중단 replay=never/inspect" in recovery and "push(replay=never)" in recovery
    assert len(recovery.splitlines()) <= 20
    deadline = time.time() + 3
    while not prompt_fifo.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert recovery in prompt_fifo.read_text(encoding="utf-8")

    test_env["bin_dir"].joinpath("codex").write_text("#!/bin/sh\nexit 0\n")
    no_steps = _create_task_dir(test_env["tmp_path"], "task_no_step_recovery")
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(no_steps)],
        env=test_env["env"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert not (no_steps / "RECOVERY.md").exists()
    assert "이전 시도 복구 요약" not in (no_steps / "codex.log").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("replay", "expected"),
    (("never", "증거 확인 필요, 자동 재실행 금지"), ("safe", "다시 실행 가능")),
)
def test_watch_reports_open_step_replay_policy(
    test_env: dict, replay: str, expected: str
):
    task_dir = _create_task_dir(test_env["tmp_path"], f"task_open_{replay}")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "STATUS").write_text(
        f"2026-10-23 10:00:00 START step=publish replay={replay}\n", encoding="utf-8"
    )
    (task_dir / "worker.pid").write_text("999999\n", encoding="utf-8")
    (task_dir / "job.pid").write_text("999998\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-watch.sh"), "2"],
        env={**test_env["env"], "TH_POLL_SEC": "1", "TH_HANDOFF_STALL_MIN": "0"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "워커 중단(인계 없음)" in result.stdout
    assert "중단 단계=publish" in result.stdout
    assert f"replay={replay}" in result.stdout
    assert expected in result.stdout


def test_watch_keeps_existing_dead_reason_without_step_records(test_env: dict):
    task_dir = _create_task_dir(test_env["tmp_path"], "task_no_open_step")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "worker.pid").write_text("999999\n", encoding="utf-8")
    (task_dir / "job.pid").write_text("999998\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-watch.sh"), "2"],
        env={**test_env["env"], "TH_POLL_SEC": "1", "TH_HANDOFF_STALL_MIN": "0"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert (
        "워커 중단(인계 없음) — job.pid(999998) 종료, DONE/FAILED 없음; STATUS: 없음"
        in result.stdout
    )
    assert "중단 단계=" not in result.stdout


def test_th_launch_retains_th_owner(test_env: dict):
    """ops-07: Verify th-launch leaves .th_owner in task directory pointing to TH_WORKSPACE."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_launch")
    for stale in (
        "FAILED.quota",
        "VERIFY_FAILED",
        "VERIFIED",
        "verify_result.json",
        "digest.md",
    ):
        (task_dir / stale).write_text("stale", encoding="utf-8")
    launch_script = SCRIPTS_DIR / "th-launch.sh"

    cmd = [
        str(launch_script),
        str(task_dir),
        "codex",
        "gpt-6.1-terra",
        "medium",
        str(task_dir),
    ]
    test_env["env"]["ORCA_PANE_KEY"] = "launch-session"
    res = subprocess.run(cmd, env=test_env["env"], capture_output=True, text=True)
    assert (task_dir / ".th_session").read_text().strip() == "launch-session"
    assert res.returncode == 0, f"th-launch failed: {res.stderr}\n{res.stdout}"

    owner_file = task_dir / ".th_owner"
    assert owner_file.is_file(), ".th_owner must exist after th-launch"
    for stale in (
        "FAILED.quota",
        "VERIFY_FAILED",
        "VERIFIED",
        "verify_result.json",
        "digest.md",
    ):
        assert not (task_dir / stale).exists()
    assert owner_file.read_text(encoding="utf-8").strip() == str(test_env["workspace"])

    # Worker pid and registration in tasks.txt must also exist
    worker_pid_file = task_dir / "worker.pid"
    assert worker_pid_file.is_file(), "worker.pid must exist"
    tasks_txt = test_env["watch_dir"] / "tasks.txt"
    assert str(task_dir) in tasks_txt.read_text(encoding="utf-8")
    launch = json.loads(
        (test_env["watch_dir"] / "usage.jsonl").read_text(encoding="utf-8")
    )
    assert launch["task"] == str(task_dir)
    assert launch["attempt"] == 1
    assert launch["worker"] == "codex"


def test_th_launch_appends_launch_status_and_avoids_prior_status_failure(
    test_env: dict,
):
    """A relaunch must mask a previous STATUS-only failure until this run reports one."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_relaunch_status")
    (task_dir / "STATUS").write_text(
        "2026-10-21 14:08:00 FAILED gpu_unavailable old attempt\n", encoding="utf-8"
    )
    codex_stub = test_env["bin_dir"] / "codex"
    codex_stub.write_text("#!/usr/bin/env bash\nexec sleep 30\n", encoding="utf-8")
    codex_stub.chmod(codex_stub.stat().st_mode | stat.S_IEXEC)

    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task_dir), str(task_dir)],
        env=test_env["env"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert re.search(
        r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} LAUNCH worker=codex ",
        (task_dir / "STATUS").read_text(encoding="utf-8").splitlines()[-1],
    )

    try:
        watched = subprocess.run(
            [str(SCRIPTS_DIR / "th-watch.sh"), "1"],
            env={**test_env["env"], "TH_POLL_SEC": "1"},
            capture_output=True,
            text=True,
        )
        assert watched.returncode == 0
        assert "실패" not in watched.stdout
    finally:
        worker_pid = int((task_dir / "worker.pid").read_text(encoding="utf-8"))
        try:
            os.killpg(os.getpgid(worker_pid), signal.SIGTERM)
        except ProcessLookupError:
            pass


def test_th_launch_uses_explicit_worktree_as_owner(test_env: dict):
    main = test_env["tmp_path"] / "main"
    subprocess.run(["git", "init", str(main)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(main), "config", "user.email", "test@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(main), "config", "user.name", "Test"], check=True)
    (main / "README").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(main), "add", "README"], check=True)
    subprocess.run(
        ["git", "-C", str(main), "commit", "-m", "base"],
        check=True,
        capture_output=True,
    )
    worktree = test_env["tmp_path"] / "linked"
    subprocess.run(
        ["git", "-C", str(main), "worktree", "add", str(worktree)],
        check=True,
        capture_output=True,
    )
    task_dir = _create_task_dir(test_env["tmp_path"], "task_worktree_owner")
    result = subprocess.run(
        [
            str(SCRIPTS_DIR / "th-launch.sh"),
            str(task_dir),
            "codex",
            "gpt-6.1-terra",
            "medium",
            str(worktree),
        ],
        env={**test_env["env"], "TH_WORKSPACE": str(worktree)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (task_dir / ".th_owner").read_text(encoding="utf-8").strip() == str(worktree)


@pytest.mark.parametrize(
    "arguments", [[], ["codex"], ["codex", "worktree"], ["explicit"]]
)
def test_th_launch_passes_terra_model_and_effort_to_codex(
    test_env: dict, arguments: list[str]
):
    """PATH stub verifies explicit and omitted Codex Terra model/effort arguments."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_sol_arguments")
    launch_script = SCRIPTS_DIR / "th-launch.sh"
    captured_args = test_env["tmp_path"] / "codex-args.txt"
    codex_stub = test_env["bin_dir"] / "codex"
    codex_stub.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{captured_args}"\n',
        encoding="utf-8",
    )
    codex_stub.chmod(codex_stub.stat().st_mode | stat.S_IEXEC)

    result = subprocess.run(
        [
            str(launch_script),
            str(task_dir),
            *(
                ["codex", "gpt-6.1-terra", "medium", str(task_dir)]
                if arguments == ["explicit"]
                else [str(task_dir) if a == "worktree" else a for a in arguments]
            ),
        ],
        env=test_env["env"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    time.sleep(0.1)
    assert captured_args.read_text(encoding="utf-8").splitlines()[:5] == [
        "exec",
        "-m",
        "gpt-6.1-terra",
        "-c",
        "model_reasoning_effort=medium",
    ]


def test_th_launch_resolves_relative_worktree_before_chdir(test_env: dict):
    root = test_env["tmp_path"]
    task_dir = _create_task_dir(root, "relative_task")
    worktree = root / "relative_worktree"
    worktree.mkdir()
    captured_args = root / "codex-relative-args.txt"
    stub = test_env["bin_dir"] / "codex"
    stub.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{captured_args}"\n',
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)

    result = subprocess.run(
        [
            str(SCRIPTS_DIR / "th-launch.sh"),
            task_dir.name,
            "codex",
            "gpt-6.1-terra",
            "medium",
            worktree.name,
        ],
        cwd=root,
        env=test_env["env"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    deadline = time.time() + 3
    while not captured_args.exists() and time.time() < deadline:
        time.sleep(0.05)
    argv = captured_args.read_text(encoding="utf-8").splitlines()
    assert argv[argv.index("-C") + 1] == str(worktree.resolve())


def test_th_launch_rejects_missing_worktree(test_env: dict):
    root = test_env["tmp_path"]
    task_dir = _create_task_dir(root, "missing_worktree_task")
    result = subprocess.run(
        [
            str(SCRIPTS_DIR / "th-launch.sh"),
            task_dir.name,
            "codex",
            "gpt-6.1-terra",
            "medium",
            "missing_worktree",
        ],
        cwd=root,
        env=test_env["env"],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "error: worktree not found: missing_worktree" in result.stderr
    assert not (task_dir / "worker.pid").exists()


def test_th_launch_marks_codex_as_worker_and_ends_option_parsing(test_env: dict):
    task_dir = _create_task_dir(test_env["tmp_path"], "task_role_codex")
    captured_args = test_env["tmp_path"] / "codex-args.txt"
    captured_env = test_env["tmp_path"] / "codex-env.txt"
    codex_stub = test_env["bin_dir"] / "codex"
    codex_stub.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{captured_args}"\nprintf "%s" "$TH_ROLE" > "{captured_env}"\n',
        encoding="utf-8",
    )
    codex_stub.chmod(codex_stub.stat().st_mode | stat.S_IEXEC)

    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task_dir)],
        env=test_env["env"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    deadline = time.time() + 3
    while not captured_args.exists() and time.time() < deadline:
        time.sleep(0.05)
    argv = captured_args.read_text(encoding="utf-8").splitlines()
    assert captured_env.read_text(encoding="utf-8") == "worker"
    assert argv[argv.index("project_doc_max_bytes=0") - 1] == "-c"
    separator = argv.index("--")
    assert argv[separator + 1].startswith("너는 team-harness 워커다")


@pytest.mark.parametrize("worker_type", ["codex", "claude"])
def test_th_launch_sets_image_permission_to_blocked_by_default(
    test_env: dict, worker_type: str
):
    task_dir = _create_task_dir(test_env["tmp_path"], f"task_image_{worker_type}")
    permission_dump = test_env["tmp_path"] / f"{worker_type}-image-permission.txt"
    stub = test_env["bin_dir"] / worker_type
    stub.write_text(
        f'#!/usr/bin/env bash\nprintf "%s" "$TH_ALLOW_IMAGES" > "{permission_dump}"\n',
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)

    result = subprocess.run(
        [
            str(SCRIPTS_DIR / "th-launch.sh"),
            str(task_dir),
            worker_type,
            "test-model",
            "medium",
            str(task_dir),
        ],
        env={
            **test_env["env"],
            **({"TH_USER_REQUESTED_CLAUDE": "1"} if worker_type == "claude" else {}),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    deadline = time.time() + 3
    while not permission_dump.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert permission_dump.read_text(encoding="utf-8") == "0"


def test_th_launch_rejects_claude_without_user_request(test_env: dict):
    """Claude workers require a user-request marker before any CLI runs."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_claude_rejected")

    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task_dir), "claude"],
        env=test_env["env"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 4
    assert (
        result.stdout.strip()
        == "Claude 워커는 사용자 명령 시에만: TH_USER_REQUESTED_CLAUDE=1"
    )
    assert not (task_dir / "worker.pid").exists()


def test_th_launch_allows_user_requested_claude_with_sonnet_default(test_env: dict):
    """The marker permits the default Sonnet launch through the PATH stub only."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_claude_allowed")
    captured_args = test_env["tmp_path"] / "claude-args.txt"
    claude_stub = test_env["bin_dir"] / "claude"
    claude_stub.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{captured_args}"\n',
        encoding="utf-8",
    )
    claude_stub.chmod(claude_stub.stat().st_mode | stat.S_IEXEC)

    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task_dir), "claude"],
        env={**test_env["env"], "TH_USER_REQUESTED_CLAUDE": "1"},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    deadline = time.time() + 3
    while not captured_args.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert captured_args.read_text(encoding="utf-8").splitlines()[:4] == [
        "-p",
        "--dangerously-skip-permissions",
        "--model",
        "claude-sonnet-5",
    ]


def test_th_launch_uses_one_image_envelope_and_project_python_for_each_worker_type() -> (
    None
):
    source = (SCRIPTS_DIR / "th-launch.sh").read_text(encoding="utf-8")
    assert source.count('env -u TH_JOB_TASK "${worker_env[@]}" setsid nohup') == 3
    assert '"TH_WORKER_ALLOW_PATHS=$worker_allow_paths"' in source
    assert "TH_CODEX_PROJECT_DOC" in source
    assert source.count("project_doc_max_bytes=0") == 1
    # Codex and Claude receive a positional prompt. agy uses an unambiguous
    # --print=<value> option, so it has no separate positional prompt token.
    assert source.count('"$@" -- "$prompt"') == 2
    assert '"$@" --print="$prompt"' in source
    assert "context_python=(th_python)" in source
    assert source.count('"${context_python[@]}"') == 4
    assert 'PYTHONPATH="$py_src${PYTHONPATH:+:$PYTHONPATH}"' not in source


def test_watch_scripts_import_team_harness_via_project_python() -> None:
    lib = (SCRIPTS_DIR / "th-watch-lib.sh").read_text(encoding="utf-8")
    status = (SCRIPTS_DIR / "th-status.sh").read_text(encoding="utf-8")
    assert 'th_python -m team_harness.watch_inspect "$task"' in lib
    assert 'python3 - "$task"' not in lib
    assert "th_python -m team_harness.status " in status
    assert "python3 - " not in status
    assert "team_harness import failed" in (
        REPO_ROOT / "src/team_harness/status.py"
    ).read_text(encoding="utf-8")
    assert "context inspection failed" in lib


def test_install_journal_rule_replaces_existing_block_and_keeps_surroundings(
    tmp_path: Path,
):
    home = tmp_path / "home"
    claude = home / ".claude" / "CLAUDE.md"
    codex = home / ".codex" / "AGENTS.md"
    old = (
        "before\n<!-- TEAM-HARNESS-COORDINATOR-JOURNAL:BEGIN -->\nold rule\n"
        "<!-- TEAM-HARNESS-COORDINATOR-JOURNAL:END -->\nafter\n"
    )
    claude.parent.mkdir(parents=True)
    codex.parent.mkdir(parents=True)
    claude.write_text(old, encoding="utf-8")
    codex.write_text(old, encoding="utf-8")

    result = subprocess.run(
        [str(SCRIPTS_DIR / "install-journal-rule.sh")],
        env={**os.environ, "HOME": str(home)},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    for target in (claude, codex):
        text = target.read_text(encoding="utf-8")
        assert text.startswith("before\n")
        assert text.endswith("\nafter\n")
        assert text.count("TEAM-HARNESS-COORDINATOR-JOURNAL:BEGIN") == 1
        assert "TH_ROLE=worker" in text
        assert "old rule" not in text
        assert (
            text.index("TEAM-HARNESS-COORDINATOR-JOURNAL:END")
            < text.index("TEAM-HARNESS-CAUSE-CHECK:BEGIN")
            < text.index("\nafter\n")
        )


def test_journal_hook_is_noop_for_worker(tmp_path: Path):
    result = subprocess.run(
        [str(SCRIPTS_DIR / "journal-hook.sh")],
        cwd=tmp_path,
        env={**os.environ, "TH_ROLE": "worker"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout == ""


def test_journal_hook_prompt_emits_each_new_inbox_line_once(tmp_path: Path):
    workspace = tmp_path / "workspace"
    inbox = workspace / ".claude" / "inbox.md"
    inbox.parent.mkdir(parents=True)
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(workspace), "TH_ROLE": ""}
    result = subprocess.run(
        [str(SCRIPTS_DIR / "journal-hook.sh")],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    first = subprocess.run(
        [str(SCRIPTS_DIR / "journal-hook.sh"), "prompt"],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
    )
    assert first.returncode == 0 and first.stdout == ""
    inbox.write_text("new event\n", encoding="utf-8")
    second = subprocess.run(
        [str(SCRIPTS_DIR / "journal-hook.sh"), "prompt"],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
    )
    assert "## 새 사건" in second.stdout and "new event" in second.stdout
    third = subprocess.run(
        [str(SCRIPTS_DIR / "journal-hook.sh"), "prompt"],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
    )
    assert third.stdout == ""


def test_th_watch_owner_filtering(test_env: dict):
    """ops-07: Verify th-watch filters events by workspace owner (.th_owner)."""
    task_my = _create_task_dir(test_env["tmp_path"], "task_my")
    (task_my / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_my / "DONE").write_text("Finished\n", encoding="utf-8")

    other_workspace = test_env["tmp_path"] / "other_workspace"
    other_workspace.mkdir(parents=True, exist_ok=True)
    task_other = _create_task_dir(test_env["tmp_path"], "task_other")
    (task_other / ".th_owner").write_text(str(other_workspace), encoding="utf-8")
    (task_other / "DONE").write_text("Finished other\n", encoding="utf-8")

    # Register only task_other first to ensure th-watch skips it and exits on deadline
    tasks_txt = test_env["watch_dir"] / "tasks.txt"
    tasks_txt.write_text(f"{task_other}\n", encoding="utf-8")

    watch_script = SCRIPTS_DIR / "th-watch.sh"
    # Run with max_wait=1 sec and poll_sec=1
    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    res = subprocess.run(
        [str(watch_script), "1"], env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    # Should not notify for other workspace
    assert str(task_other) not in res.stdout
    # task_other should remain in tasks.txt
    assert str(task_other) in tasks_txt.read_text(encoding="utf-8")

    # Now add task_my
    tasks_txt.write_text(f"{task_other}\n{task_my}\n", encoding="utf-8")
    res2 = subprocess.run(
        [str(watch_script), "2"], env=env, capture_output=True, text=True
    )
    assert res2.returncode == 0
    assert "완료" in res2.stdout
    assert str(task_my.name) in res2.stdout


def test_th_watch_owner_inference_from_work_log(test_env: dict):
    """ops-07: Verify owner inference from work_log*.md when .th_owner is missing."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_legacy")
    (task_dir / "DONE").write_text("Done legacy\n", encoding="utf-8")

    # Record in workspace's .claude/work_log.md
    work_log = test_env["workspace"] / ".claude" / "work_log.md"
    work_log.parent.mkdir(parents=True, exist_ok=True)
    work_log.write_text(
        f"2026-10-13 10:00 | 지시 | {task_dir} | worker=codex | {test_env['workspace']}\n",
        encoding="utf-8",
    )

    tasks_txt = test_env["watch_dir"] / "tasks.txt"
    tasks_txt.write_text(f"{task_dir}\n", encoding="utf-8")

    watch_script = SCRIPTS_DIR / "th-watch.sh"
    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    res = subprocess.run(
        [str(watch_script), "2"], env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "완료" in res.stdout
    assert str(task_dir.name) in res.stdout


def test_th_watch_quota_lock_for_other_workspace(test_env: dict):
    """ops-07: Verify quota error from another workspace creates global quota_lock."""
    other_workspace = test_env["tmp_path"] / "other_workspace"
    other_workspace.mkdir(parents=True, exist_ok=True)
    task_other = _create_task_dir(test_env["tmp_path"], "task_other_quota")
    (task_other / ".th_owner").write_text(str(other_workspace), encoding="utf-8")

    # Write quota error in codex.log
    (task_other / "codex.log").write_text(
        "ERROR: rate limit exceeded. Please wait.\n", encoding="utf-8"
    )

    tasks_txt = test_env["watch_dir"] / "tasks.txt"
    tasks_txt.write_text(f"{task_other}\n", encoding="utf-8")

    watch_script = SCRIPTS_DIR / "th-watch.sh"
    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    res = subprocess.run(
        [str(watch_script), "1"], env=env, capture_output=True, text=True
    )
    assert res.returncode == 0

    quota_lock = test_env["watch_dir"] / "quota_lock.codex"
    assert quota_lock.is_file(), "quota_lock.codex must be created across workspaces"


def test_tasks_flock_concurrency(test_env: dict):
    """ops-02: Verify tasks.txt concurrent appends and removals do not lose entries."""
    watch_dir = test_env["watch_dir"]
    registry = watch_dir / "tasks.txt"
    tasks_count = 30

    task_dirs = []
    for i in range(tasks_count):
        t = _create_task_dir(test_env["tmp_path"], f"task_flock_{i}")
        task_dirs.append(t)

    # Concurrently launch/register half of them while launching scripts
    script = f"""#!/usr/bin/env bash
set -e
watch_dir="{watch_dir}"
for t in "$@"; do
  (
    flock -x 200
    grep -qxF "$t" "$watch_dir/tasks.txt" 2>/dev/null || printf '%s\\n' "$t" >> "$watch_dir/tasks.txt"
  ) 200>"$watch_dir/tasks.lock"
done
"""
    helper = test_env["tmp_path"] / "append_helper.sh"
    helper.write_text(script, encoding="utf-8")
    helper.chmod(helper.stat().st_mode | stat.S_IEXEC)

    import concurrent.futures

    # Split tasks into chunks and append concurrently
    chunks = [task_dirs[i : i + 5] for i in range(0, len(task_dirs), 5)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        futures = [
            executor.submit(
                subprocess.run, [str(helper)] + [str(t) for t in chunk], check=True
            )
            for chunk in chunks
        ]
        for f in futures:
            f.result()

    lines = [
        line.strip()
        for line in registry.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == tasks_count
    for t in task_dirs:
        assert str(t) in lines


def test_th_launch_concurrent_registry_integrity(test_env: dict):
    """ops-02: Concurrently execute th-launch.sh and verify all tasks exist in tasks.txt."""
    launch_script = SCRIPTS_DIR / "th-launch.sh"
    tasks_count = 10
    task_dirs = [
        _create_task_dir(test_env["tmp_path"], f"conc_launch_{i}")
        for i in range(tasks_count)
    ]

    import concurrent.futures

    def launch_one(t: Path):
        cmd = [str(launch_script), str(t), "codex", "gpt-6.1-terra", "medium", str(t)]
        res = subprocess.run(
            cmd,
            env={**test_env["env"], "TH_MAX_PARALLEL": "20"},
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, f"launch failed: {res.stderr}"

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        list(executor.map(launch_one, task_dirs))

    tasks_txt = test_env["watch_dir"] / "tasks.txt"
    lines = [
        line.strip()
        for line in tasks_txt.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for t in task_dirs:
        assert str(t) in lines


def test_th_watch_quota_error_keeps_task_for_later_completion(test_env: dict):
    """ops-05: A quota notice is non-terminal; a later DONE is still reported."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_quota_rm")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "codex.log").write_text("ERROR: 429 quota exceeded\n", encoding="utf-8")

    tasks_txt = test_env["watch_dir"] / "tasks.txt"
    tasks_txt.write_text(f"{task_dir}\n", encoding="utf-8")

    watch_script = SCRIPTS_DIR / "th-watch.sh"
    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    res = subprocess.run(
        [str(watch_script), "2"], env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "워커 오류(쿼터·용량)" in res.stdout

    # Keep it registered: the CLI can recover after reporting quota exhaustion.
    assert str(task_dir) in tasks_txt.read_text(encoding="utf-8")

    (task_dir / "DONE").write_text("recovered\n", encoding="utf-8")
    res = subprocess.run(
        [str(watch_script), "2"], env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "완료" in res.stdout
    assert str(task_dir) not in tasks_txt.read_text(encoding="utf-8")


def test_th_watch_dead_process_removes_task(test_env: dict):
    """ops-05: Missing/dead process without DONE/FAILED removes task from registry."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_dead_rm")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "worker.pid").write_text("999999\n", encoding="utf-8")

    tasks_txt = test_env["watch_dir"] / "tasks.txt"
    tasks_txt.write_text(f"{task_dir}\n", encoding="utf-8")

    watch_script = SCRIPTS_DIR / "th-watch.sh"
    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    res = subprocess.run(
        [str(watch_script), "2"], env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "중단 — 실행 중인 프로세스 없음" in res.stdout

    # Must be removed from registry
    assert str(task_dir) not in tasks_txt.read_text(encoding="utf-8")


def test_th_watch_status_failure_keeps_live_task_and_reports_later_failed_file(
    test_env: dict,
):
    """STATUS-only failures are deduplicated but do not unregister a live worker."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_live_status_failure")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "STATUS").write_text(
        "2026-10-21 15:00:00 FAILED status-only reason\n", encoding="utf-8"
    )
    worker = subprocess.Popen(["sleep", "30"], start_new_session=True)
    (task_dir / "worker.pid").write_text(f"{worker.pid}\n", encoding="utf-8")
    tasks_txt = test_env["watch_dir"] / "tasks.txt"
    tasks_txt.write_text(f"{task_dir}\n", encoding="utf-8")
    env = {**test_env["env"], "TH_POLL_SEC": "1"}
    try:
        first = subprocess.run(
            [str(SCRIPTS_DIR / "th-watch.sh"), "1"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert first.returncode == 0
        assert "실패 — FAILED status-only reason" in first.stdout
        assert str(task_dir) in tasks_txt.read_text(encoding="utf-8")

        duplicate = subprocess.run(
            [str(SCRIPTS_DIR / "th-watch.sh"), "1"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert duplicate.returncode == 0
        assert "실패" not in duplicate.stdout

        time.sleep(0.02)
        (task_dir / "FAILED").write_text("later marker reason\n", encoding="utf-8")
        later = subprocess.run(
            [str(SCRIPTS_DIR / "th-watch.sh"), "1"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert later.returncode == 0
        assert "later marker reason" in later.stdout
        assert str(task_dir) in tasks_txt.read_text(encoding="utf-8")
    finally:
        worker.terminate()
        worker.wait(timeout=5)


def test_watchers_filter_completed_job_handoffs_and_report_unhanded_worker(
    test_env: dict,
):
    """A completed job is quiet unless its dead worker fails to hand off."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_silent_job_watch")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "STATUS").write_text(
        "2026-10-21 15:10:00 processing\n", encoding="utf-8"
    )
    (task_dir / "worker.pid").write_text("999999\n", encoding="utf-8")
    (task_dir / "job.pid").write_text("999998\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")

    watched = subprocess.run(
        [str(SCRIPTS_DIR / "th-watch.sh"), "1"],
        env={**test_env["env"], "TH_POLL_SEC": "1", "TH_HANDOFF_STALL_MIN": "0"},
        capture_output=True,
        text=True,
    )
    assert watched.returncode == 0
    assert "워커 중단(인계 없음)" in watched.stdout
    assert "job.pid(999998) 종료, DONE/FAILED 없음" in watched.stdout
    assert "STATUS: processing" in watched.stdout

    handoff_task = _create_task_dir(test_env["tmp_path"], "task_job_handoff")
    (handoff_task / ".th_owner").write_text(
        str(test_env["workspace"]), encoding="utf-8"
    )
    handoff_worker = subprocess.Popen(["sleep", "30"], start_new_session=True)
    (handoff_task / "worker.pid").write_text(
        f"{handoff_worker.pid}\n", encoding="utf-8"
    )
    (handoff_task / "job.pid").write_text("999995\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(
        f"{handoff_task}\n", encoding="utf-8"
    )
    try:
        handoff = subprocess.run(
            [str(SCRIPTS_DIR / "th-watch.sh"), "1"],
            env={**test_env["env"], "TH_POLL_SEC": "1"},
            capture_output=True,
            text=True,
        )
        assert handoff.returncode == 0
        assert handoff.stdout == ""
        assert "worker 생존" in (test_env["watch_dir"] / "events.log").read_text(
            encoding="utf-8"
        )
        assert str(handoff_task) in (test_env["watch_dir"] / "tasks.txt").read_text(
            encoding="utf-8"
        )
    finally:
        handoff_worker.terminate()
        handoff_worker.wait(timeout=5)

    daemon_task = _create_task_dir(test_env["tmp_path"], "task_silent_job_daemon")
    (daemon_task / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (daemon_task / "STATUS").write_text(
        "2026-10-21 15:10:00 processing\n", encoding="utf-8"
    )
    (daemon_task / "worker.pid").write_text("999997\n", encoding="utf-8")
    (daemon_task / "job.pid").write_text("999996\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(
        f"{daemon_task}\n", encoding="utf-8"
    )
    daemon = subprocess.run(
        [str(SCRIPTS_DIR / "th-watchd.sh")],
        env={**test_env["env"], "TH_ONCE": "1", "TH_HANDOFF_STALL_MIN": "0"},
        capture_output=True,
        text=True,
    )
    assert daemon.returncode == 0, daemon.stderr
    inbox = (test_env["workspace"] / ".claude" / "inbox.md").read_text(encoding="utf-8")
    assert "워커 중단(인계 없음)" in inbox


def test_watchd_handoff_stall_grace_dedup_and_terminal_markers(test_env: dict):
    """Handoff waits stay out of inbox, then notify once; DONE/FAILED stay terminal."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_handoff_grace")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "STATUS").write_text(
        "2026-10-23 10:00:00 START step=report replay=inspect\n", encoding="utf-8"
    )
    (task_dir / "worker.pid").write_text("999997\n", encoding="utf-8")
    (task_dir / "job.pid").write_text("999996\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")
    env = {**test_env["env"], "TH_ONCE": "1", "TH_HANDOFF_STALL_MIN": "5"}

    before = subprocess.run(
        [str(SCRIPTS_DIR / "th-watchd.sh")], env=env, capture_output=True, text=True
    )
    assert before.returncode == 0, before.stderr
    inbox_file = test_env["workspace"] / ".claude" / "inbox.md"
    assert (
        not inbox_file.exists()
        or "워커 중단(인계 없음)" not in inbox_file.read_text(encoding="utf-8")
    )
    wait_marker = task_dir / ".th_daemon.handoff_wait.999996"
    assert wait_marker.is_file()
    wait_marker.write_text(f"{int(time.time()) - 301}\n", encoding="utf-8")
    for _ in range(2):
        after = subprocess.run(
            [str(SCRIPTS_DIR / "th-watchd.sh")], env=env, capture_output=True, text=True
        )
        assert after.returncode == 0, after.stderr
    assert inbox_file.read_text(encoding="utf-8").count("| 워커 중단(인계 없음) |") == 1
    assert (task_dir / ".th_daemon.handoff_stall.999996").is_file()
    status = subprocess.run(
        [str(SCRIPTS_DIR / "th-status.sh"), "-a"],
        env={**env, "COLUMNS": "100", "NO_COLOR": "1"},
        capture_output=True,
        text=True,
    )
    assert status.returncode == 0, status.stderr
    assert "인계 없음" in status.stdout

    # A replacement job is normal progress, even if the prior job has already
    # exited; it must not wake the coordinator.
    next_task = _create_task_dir(test_env["tmp_path"], "task_handoff_next_job")
    (next_task / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    worker = subprocess.Popen(["sleep", "30"], start_new_session=True)
    next_job = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        (next_task / "STATUS").write_text(
            "2026-10-23 10:01:00 START step=evaluate replay=safe\n", encoding="utf-8"
        )
        (next_task / "worker.pid").write_text(f"{worker.pid}\n", encoding="utf-8")
        (next_task / "job.pid").write_text(f"{next_job.pid}\n", encoding="utf-8")
        (test_env["watch_dir"] / "tasks.txt").write_text(
            f"{next_task}\n", encoding="utf-8"
        )
        progressing = subprocess.run(
            [str(SCRIPTS_DIR / "th-watchd.sh")], env=env, capture_output=True, text=True
        )
        assert progressing.returncode == 0, progressing.stderr
        assert (
            inbox_file.read_text(encoding="utf-8").count("| 워커 중단(인계 없음) |")
            == 1
        )
    finally:
        worker.terminate()
        next_job.terminate()
        worker.wait(timeout=5)
        next_job.wait(timeout=5)

    for marker, event in (("DONE", "완료"), ("FAILED", "실패")):
        terminal = _create_task_dir(test_env["tmp_path"], f"task_terminal_{marker}")
        (terminal / ".th_owner").write_text(
            str(test_env["workspace"]), encoding="utf-8"
        )
        (terminal / marker).write_text("runner terminal state\n", encoding="utf-8")
        (terminal / "worker.pid").write_text("999995\n", encoding="utf-8")
        (terminal / "job.pid").write_text("999994\n", encoding="utf-8")
        (test_env["watch_dir"] / "tasks.txt").write_text(
            f"{terminal}\n", encoding="utf-8"
        )
        result = subprocess.run(
            [str(SCRIPTS_DIR / "th-watchd.sh")], env=env, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
        assert inbox_file.read_text(encoding="utf-8").count(f"| {event} |") == 1


def test_th_watch_stall_retains_task_in_registry(test_env: dict):
    """ops-05: Stalled task (alive process, no changes) must remain in registry."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_stall_keep")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")

    # Start a live background sleep process
    proc = subprocess.Popen(["sleep", "30"], env=test_env["env"])
    try:
        (task_dir / "worker.pid").write_text(f"{proc.pid}\n", encoding="utf-8")

        # Seed the actual idle signature with an elapsed threshold. A made-up
        # signature resets the timer and depends on a second poll fitting into
        # the short watcher deadline (which uses whole seconds).
        state_file = task_dir / ".th_sig"
        signature = subprocess.check_output(
            [
                "bash",
                "-c",
                'source "$1"; printf "%s:%s" "$(cpu_ticks "$2")" "$(latest_signature "$3")"',
                "bash",
                str(SCRIPTS_DIR / "th-watch-lib.sh"),
                str(proc.pid),
                str(task_dir),
            ],
            text=True,
        )
        state_file.write_text(f"{signature}|1000000000\n", encoding="utf-8")

        tasks_txt = test_env["watch_dir"] / "tasks.txt"
        tasks_txt.write_text(f"{task_dir}\n", encoding="utf-8")

        watch_script = SCRIPTS_DIR / "th-watch.sh"
        env = dict(test_env["env"])
        env["TH_POLL_SEC"] = "1"
        env["TH_STALL_SEC"] = "1"  # stall threshold 1s
        res = subprocess.run(
            [str(watch_script), "2"], env=env, capture_output=True, text=True
        )
        assert res.returncode == 0
        assert "멈춤" in res.stdout

        # Registry must RETAIN the task
        assert str(task_dir) in tasks_txt.read_text(encoding="utf-8")
    finally:
        proc.terminate()
        proc.wait()


def test_th_status_worker_pid_alive_shows_running(test_env: dict):
    """ops-03: th-status shows '진행' if worker_pid is alive even if job_pid is dead."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_status_alive")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")

    proc = subprocess.Popen(["sleep", "30"], env=test_env["env"])
    try:
        (task_dir / "job.pid").write_text("999999\n", encoding="utf-8")
        (task_dir / "worker.pid").write_text(f"{proc.pid}\n", encoding="utf-8")

        tasks_txt = test_env["watch_dir"] / "tasks.txt"
        tasks_txt.write_text(f"{task_dir}\n", encoding="utf-8")

        status_script = SCRIPTS_DIR / "th-status.sh"
        res = subprocess.run(
            [str(status_script)], env=test_env["env"], capture_output=True, text=True
        )
        assert res.returncode == 0
        assert "실행 중" in res.stdout
        assert "중단" not in res.stdout
    finally:
        proc.terminate()
        proc.wait()


def test_th_status_both_pids_dead_shows_stopped(test_env: dict):
    """ops-03: th-status shows '중단?' if both job_pid and worker_pid are dead."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_status_dead")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "job.pid").write_text("999998\n", encoding="utf-8")
    (task_dir / "worker.pid").write_text("999999\n", encoding="utf-8")

    tasks_txt = test_env["watch_dir"] / "tasks.txt"
    tasks_txt.write_text(f"{task_dir}\n", encoding="utf-8")

    status_script = SCRIPTS_DIR / "th-status.sh"
    res = subprocess.run(
        [str(status_script), "-a"], env=test_env["env"], capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "중단?" in res.stdout


def test_th_status_default_hides_old_completed_tasks_but_all_shows_them(test_env: dict):
    """The compact default stays within 12 lines; -a retains the full table."""
    tasks = []
    old_time = time.time() - 48 * 60 * 60
    for index in range(12):
        task_dir = _create_task_dir(test_env["tmp_path"], f"old_done_{index}")
        (task_dir / "DONE").write_text("done\n", encoding="utf-8")
        for path in task_dir.iterdir():
            os.utime(path, (old_time, old_time))
        tasks.append(task_dir)

    tasks_txt = test_env["watch_dir"] / "tasks.txt"
    tasks_txt.write_text("\n".join(map(str, tasks)) + "\n", encoding="utf-8")
    status_script = SCRIPTS_DIR / "th-status.sh"

    site = test_env["tmp_path"] / "sitecustomize.py"
    site.write_text(
        "import team_harness.coordinator_identity as i\ni.live_coordinators = lambda: []\n"
        "import team_harness.proc_observer as p\np.observe = lambda: []\n"
    )
    isolated_env = {**test_env["env"], "PYTHONPATH": str(test_env["tmp_path"])}

    compact = subprocess.run(
        [str(status_script)], env=isolated_env, capture_output=True, text=True
    )
    assert compact.returncode == 0
    assert len(compact.stdout.splitlines()) <= 12
    assert "old_done_0" not in compact.stdout
    assert "다시 출력" in compact.stdout.splitlines()[-1]

    full = subprocess.run(
        [str(status_script), "-a"], env=isolated_env, capture_output=True, text=True
    )
    assert full.returncode == 0
    assert len(full.stdout.splitlines()) > 12
    assert "old_done_0" in full.stdout


def test_quota_error_line_ignores_echoed_prompt_but_matches_cli_error(test_env: dict):
    """Prompt/suffix quota wording must not create a lock; CLI errors still do."""
    suffix_line = "Quota/permission/license error → `FAILED` immediately"
    test_env["suffix_file"].write_text(suffix_line + "\n", encoding="utf-8")
    log = test_env["tmp_path"] / "codex.log"
    log.write_text(
        suffix_line + "\n- stream error: rate limit exceeded\n> RESOURCE_EXHAUSTED\n",
        encoding="utf-8",
    )
    library = SCRIPTS_DIR / "th-watch-lib.sh"
    command = f'source "{library}"; quota_error_line "{log}"'
    res = subprocess.run(
        ["bash", "-c", command], env=test_env["env"], capture_output=True, text=True
    )
    assert res.returncode == 0
    assert res.stdout == ""

    log.write_text("stream error: rate limit exceeded\n", encoding="utf-8")
    res = subprocess.run(
        ["bash", "-c", command], env=test_env["env"], capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "rate limit exceeded" in res.stdout


def test_th_launch_claude_worker(test_env: dict):
    """ops-04: th-launch correctly launches claude worker with flags and writes claude.log."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_launch_claude")
    launch_script = SCRIPTS_DIR / "th-launch.sh"

    cmd = [
        str(launch_script),
        str(task_dir),
        "claude",
        "claude-sonnet-5",
        "high",
        str(task_dir),
    ]
    res = subprocess.run(
        cmd,
        env={**test_env["env"], "TH_USER_REQUESTED_CLAUDE": "1"},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"launch failed: {res.stderr}\n{res.stdout}"
    assert "launched [claude]" in res.stdout

    claude_log = task_dir / "claude.log"
    deadline = time.time() + 3
    log_content = ""
    while time.time() < deadline:
        if claude_log.is_file():
            log_content = claude_log.read_text(encoding="utf-8")
            if "claude invoked with" in log_content:
                break
        time.sleep(0.1)
    assert "claude invoked with" in log_content
    assert (
        "-p --dangerously-skip-permissions --model claude-sonnet-5 --strict-mcp-config"
        in log_content
    )


@pytest.mark.usefixtures("quota_enabled")
def test_th_watch_recognizes_claude_log_quota(test_env: dict):
    """ops-04: th-watch recognizes quota/rate-limit error in claude.log."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_claude_quota")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "claude.log").write_text(
        "ERROR: 429 rate limit exceeded\n", encoding="utf-8"
    )

    tasks_txt = test_env["watch_dir"] / "tasks.txt"
    tasks_txt.write_text(f"{task_dir}\n", encoding="utf-8")

    watch_script = SCRIPTS_DIR / "th-watch.sh"
    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    res = subprocess.run(
        [str(watch_script), "2"], env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "워커 오류(쿼터·용량)" in res.stdout
    assert "새 claude 실행 잠금" in res.stdout

    quota_lock = test_env["watch_dir"] / "quota_lock.claude"
    assert quota_lock.is_file(), "quota_lock.claude must be created"


def test_th_status_recognizes_claude_log_quota(test_env: dict):
    """ops-04: th-status recognizes quota error in claude.log."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_claude_status_quota")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "claude.log").write_text(
        "ERROR: 429 rate limit reached\n", encoding="utf-8"
    )

    tasks_txt = test_env["watch_dir"] / "tasks.txt"
    tasks_txt.write_text(f"{task_dir}\n", encoding="utf-8")

    status_script = SCRIPTS_DIR / "th-status.sh"
    res = subprocess.run(
        [str(status_script)], env=test_env["env"], capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "주의 필요" in res.stdout
    assert "쿼터오류" in res.stdout

    res_all = subprocess.run(
        [str(status_script), "-a"], env=test_env["env"], capture_output=True, text=True
    )
    assert res_all.returncode == 0
    assert "워커 오" in res_all.stdout


def test_th_watch_cpu_ticks_includes_grandchild_processes():
    """ops-14: cpu_ticks counts CPU used by a descendant outside the root session."""
    root = subprocess.Popen(
        ["bash", "-c", "setsid bash -c 'yes > /dev/null & wait' & wait"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_pid = None
    hog_pid = None
    try:
        time.sleep(0.2)
        child_pid = int(
            subprocess.check_output(
                ["pgrep", "-P", str(root.pid)], text=True
            ).splitlines()[0]
        )
        hog_pid = int(
            subprocess.check_output(
                ["pgrep", "-P", str(child_pid)], text=True
            ).splitlines()[0]
        )
        hog_ticks = int(
            Path(f"/proc/{hog_pid}/stat").read_text().split(") ", 1)[1].split()[11]
        )

        command = 'source <(sed -n \'/^cpu_ticks() {/,/^}$/p\' "$1"); cpu_ticks "$2"'
        result = subprocess.run(
            [
                "bash",
                "-c",
                command,
                "bash",
                str(SCRIPTS_DIR / "th-watch.sh"),
                str(root.pid),
            ],
            check=True,
            capture_output=True,
            text=True,
        )

        assert int(result.stdout.strip()) >= hog_ticks
    finally:
        for pid in (hog_pid, child_pid, root.pid):
            if pid is not None:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        root.wait(timeout=5)


def test_th_watch_failed_reason_preserves_utf8_boundaries(test_env: dict):
    """ops-08: FAILED notifications stay decodable when the reason exceeds 200 bytes."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_utf8_failed")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "FAILED").write_text("가" * 70, encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")

    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-watch.sh"), "2"],
        env=env,
        check=True,
        capture_output=True,
    )

    output = result.stdout.decode("utf-8")
    assert "실패" in output
    assert "가" in output


def test_th_watch_signature_ignores_deep_files(test_env: dict):
    """ops-09: watcher signatures inspect only operational files within three levels."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_bounded_signature")
    status_file = task_dir / "STATUS"
    status_file.write_text("working\n", encoding="utf-8")
    deep_log = task_dir / "one" / "two" / "three" / "deep.log"
    deep_log.parent.mkdir(parents=True)
    deep_log.write_text("large dataset worker output\n", encoding="utf-8")
    os.utime(task_dir / "task.md", (50, 50))
    os.utime(status_file, (100, 100))
    os.utime(deep_log, (200, 200))

    command = (
        "source <(sed -n '/^latest_signature() {/,/^}$/p' \"$1\"); "
        'latest_signature "$2"'
    )
    result = subprocess.run(
        [
            "bash",
            "-c",
            command,
            "bash",
            str(SCRIPTS_DIR / "th-watch.sh"),
            str(task_dir),
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    assert result.stdout.strip() == "100"


def test_th_launch_reads_each_agy_cmdline_once():
    """ops-15: agy reparenting detection parses each /proc cmdline from one read."""
    launch_source = (SCRIPTS_DIR / "th-launch.sh").read_text(encoding="utf-8")
    agy_search = launch_source.split("for p in /proc/[0-9]*/cmdline; do", 1)[1].split(
        "done", 1
    )[0]

    assert "IFS= read -r -d '' exe < \"$p\"" not in agy_search
    assert agy_search.count('< "$p"') == 1


def test_th_watch_skips_owner_inference_without_work_logs(test_env: dict):
    """ops-25: an empty work_log glob is not forwarded as a literal grep file."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_without_owner")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")
    grep_args = test_env["tmp_path"] / "grep-args.txt"
    grep_stub = test_env["bin_dir"] / "grep"
    grep_stub.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{grep_args}"\nexec /usr/bin/grep "$@"\n',
        encoding="utf-8",
    )
    grep_stub.chmod(grep_stub.stat().st_mode | stat.S_IEXEC)

    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    subprocess.run(
        [str(SCRIPTS_DIR / "th-watch.sh"), "1"],
        env=env,
        check=True,
        capture_output=True,
    )

    assert not grep_args.exists()


def test_th_launch_extracts_verify_sh(test_env: dict):
    """B. 보조 검수: task.md의 ## 검수 블록을 verify.sh로 저장하고 .th_worktree를 기록."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_verify_extract")
    task_md = task_dir / "task.md"
    task_md.write_text(
        "---\ntask_key: task_verify_extract\nfollow_up: normal\nkind: code\n---\n# Test Task\nSome description.\n\n## 검수\n```bash\npytest -q\n```\n",
        encoding="utf-8",
    )
    worktree_dir = test_env["tmp_path"] / "fake_worktree"
    worktree_dir.mkdir(parents=True, exist_ok=True)

    launch_script = SCRIPTS_DIR / "th-launch.sh"
    cmd = [
        str(launch_script),
        str(task_dir),
        "codex",
        "gpt-6.1-terra",
        "medium",
        str(worktree_dir),
    ]
    res = subprocess.run(cmd, env=test_env["env"], capture_output=True, text=True)
    assert res.returncode == 0, f"launch failed: {res.stderr}\n{res.stdout}"

    verify_sh = task_dir / "verify.sh"
    assert verify_sh.is_file(), "verify.sh must be extracted from task.md"
    assert "pytest -q" in verify_sh.read_text(encoding="utf-8")
    assert bool(verify_sh.stat().st_mode & stat.S_IXUSR), "verify.sh must be executable"

    worktree_file = task_dir / ".th_worktree"
    assert worktree_file.is_file()
    assert worktree_file.read_text(encoding="utf-8").strip() == str(worktree_dir)


def test_th_launch_warns_when_no_verify_block(test_env: dict):
    """B. 보조 검수: ## 검수 블록이 없으면 경고만 하고 정상 진행."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_no_verify")
    launch_script = SCRIPTS_DIR / "th-launch.sh"
    cmd = [
        str(launch_script),
        str(task_dir),
        "codex",
        "gpt-6.1-terra",
        "medium",
        str(task_dir),
    ]
    res = subprocess.run(cmd, env=test_env["env"], capture_output=True, text=True)
    assert res.returncode == 0
    assert not (task_dir / "verify.sh").exists()
    assert "경고" in res.stderr or "warning" in res.stderr.lower()


def test_th_watch_runs_verify_success(test_env: dict):
    """B. 보조 검수: DONE 시 verify.sh 성공하면 VERIFIED 생성 및 알림 문구에 검수 통과 반영."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_verify_ok")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / ".th_worktree").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "DONE").write_text("Completed\n", encoding="utf-8")

    verify_sh = task_dir / "verify.sh"
    verify_sh.write_text(
        "#!/usr/bin/env bash\necho 'tests passed'\nexit 0\n", encoding="utf-8"
    )
    verify_sh.chmod(verify_sh.stat().st_mode | stat.S_IEXEC)

    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")

    watch_script = SCRIPTS_DIR / "th-watch.sh"
    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    res = subprocess.run(
        [str(watch_script), "2"], env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "완료" in res.stdout
    assert "검수 통과" in res.stdout
    assert (task_dir / "VERIFIED").is_file()
    assert not (task_dir / "VERIFY_FAILED").exists()


def test_th_watch_runs_verify_failure(test_env: dict):
    """B. 보조 검수: DONE 시 verify.sh 실패하면 VERIFY_FAILED 생성 및 알림 문구에 검수 실패 반영."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_verify_fail")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / ".th_worktree").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "DONE").write_text("Completed\n", encoding="utf-8")

    verify_sh = task_dir / "verify.sh"
    verify_sh.write_text(
        "#!/usr/bin/env bash\necho 'assertion error'\nexit 1\n", encoding="utf-8"
    )
    verify_sh.chmod(verify_sh.stat().st_mode | stat.S_IEXEC)

    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")

    watch_script = SCRIPTS_DIR / "th-watch.sh"
    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    res = subprocess.run(
        [str(watch_script), "2"], env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "완료" in res.stdout
    assert "검수 실패" in res.stdout
    assert (task_dir / "VERIFY_FAILED").is_file()
    content = (task_dir / "VERIFY_FAILED").read_text(encoding="utf-8")
    assert "assertion error" in content


def test_th_watch_runs_verify_none(test_env: dict):
    """B. 보조 검수: verify.sh가 없으면 알림 문구에 검수 없음 반영."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_verify_none")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "DONE").write_text("Completed\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")

    watch_script = SCRIPTS_DIR / "th-watch.sh"
    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    res = subprocess.run(
        [str(watch_script), "2"], env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "완료" in res.stdout
    assert "검수 없음" in res.stdout


def test_th_watch_verify_common_checks_root_md(test_env: dict):
    """B. 보조 검수 공통 검사: 저장소 루트에 새 *.md/RESULTS.md/WORKLOG.md 생성 시 VERIFY_FAILED."""
    repo_dir = test_env["tmp_path"] / "git_repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "--allow-empty", "-m", "init"],
        check=True,
        capture_output=True,
    )

    # Place untracked RESULTS.md at repository root
    (repo_dir / "RESULTS.md").write_text("leak at root\n", encoding="utf-8")

    task_dir = _create_task_dir(test_env["tmp_path"], "task_verify_leak")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / ".th_worktree").write_text(str(repo_dir), encoding="utf-8")
    (task_dir / "DONE").write_text("Completed\n", encoding="utf-8")

    verify_sh = task_dir / "verify.sh"
    verify_sh.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    verify_sh.chmod(verify_sh.stat().st_mode | stat.S_IEXEC)

    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")

    watch_script = SCRIPTS_DIR / "th-watch.sh"
    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    res = subprocess.run(
        [str(watch_script), "2"], env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "검수 실패" in res.stdout
    assert (task_dir / "VERIFY_FAILED").is_file()
    content = (task_dir / "VERIFY_FAILED").read_text(encoding="utf-8")
    assert "RESULTS.md" in content


def test_th_watch_verify_uv_lock_warning_not_failure(test_env: dict):
    """B. 보조 검수 공통 검사: uv.lock 변경은 금지가 아니라 '검토 필요' 경고로 VERIFY_NONE 처리."""
    repo_dir = test_env["tmp_path"] / "git_repo_lock"
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True
    )
    (repo_dir / "uv.lock").write_text("lock v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "uv.lock"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "add lock"], check=True)

    # Modify uv.lock
    (repo_dir / "uv.lock").write_text("lock v2 modified\n", encoding="utf-8")

    task_dir = _create_task_dir(test_env["tmp_path"], "task_verify_uv_lock")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / ".th_worktree").write_text(str(repo_dir), encoding="utf-8")
    (task_dir / "DONE").write_text("Completed\n", encoding="utf-8")

    verify_sh = task_dir / "verify.sh"
    verify_sh.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    verify_sh.chmod(verify_sh.stat().st_mode | stat.S_IEXEC)

    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")

    watch_script = SCRIPTS_DIR / "th-watch.sh"
    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    res = subprocess.run(
        [str(watch_script), "2"], env=env, capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "검수 통과" in res.stdout
    assert (task_dir / "VERIFY_NONE").is_file()
    assert not (task_dir / "VERIFIED").exists()
    content = (task_dir / "VERIFY_NONE").read_text(encoding="utf-8")
    assert "uv.lock" in content
    assert "검토 필요" in content or "warning" in content.lower()


def test_th_status_shows_verify_column(test_env: dict):
    """B. 보조 검수: th-status.sh에 '검수' 열이 추가되고 상태가 표시됨."""
    task_ok = _create_task_dir(test_env["tmp_path"], "status_task_ok")
    (task_ok / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_ok / "DONE").write_text("Done\n", encoding="utf-8")
    (task_ok / "VERIFIED").write_text("All passed\n", encoding="utf-8")

    task_fail = _create_task_dir(test_env["tmp_path"], "status_task_fail")
    (task_fail / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_fail / "DONE").write_text("Done\n", encoding="utf-8")
    (task_fail / "VERIFY_FAILED").write_text("Failed\n", encoding="utf-8")

    task_none = _create_task_dir(test_env["tmp_path"], "status_task_none")
    (task_none / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_none / "DONE").write_text("Done\n", encoding="utf-8")

    tasks_txt = test_env["watch_dir"] / "tasks.txt"
    tasks_txt.write_text(f"{task_ok}\n{task_fail}\n{task_none}\n", encoding="utf-8")

    status_script = SCRIPTS_DIR / "th-status.sh"
    res = subprocess.run(
        [str(status_script), "-a"], env=test_env["env"], capture_output=True, text=True
    )
    assert res.returncode == 0
    assert "검수" in res.stdout
    assert "통과" in res.stdout
    assert "실패" in res.stdout


def test_th_watchd_notifies_inbox_and_events_log(test_env: dict):
    """A. 상시 감시 데몬: inbox.md에 기록, events.log에 기록, 같은 사건 1회만."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_daemon_done")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "DONE").write_text("Completed\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")

    watchd_script = SCRIPTS_DIR / "th-watchd.sh"
    env = dict(test_env["env"])
    env["TH_POLL_SEC"] = "1"
    env["TH_ONCE"] = "1"  # Test flag: run one loop iteration then exit

    res = subprocess.run([str(watchd_script)], env=env, capture_output=True, text=True)
    assert res.returncode == 0

    inbox_file = test_env["workspace"] / ".claude" / "inbox.md"
    assert inbox_file.is_file(), "inbox.md must be created in owner workspace"
    inbox_content = inbox_file.read_text(encoding="utf-8").strip()
    # verify format: time, task, event, summary, verify
    assert "task_daemon_done" in inbox_content
    assert "완료" in inbox_content
    assert "검수 없음" in inbox_content or "없음" in inbox_content

    events_log = test_env["watch_dir"] / "events.log"
    assert events_log.is_file()
    assert "task_daemon_done" in events_log.read_text(encoding="utf-8")

    # Second run: must not duplicate inbox line
    res2 = subprocess.run([str(watchd_script)], env=env, capture_output=True, text=True)
    assert res2.returncode == 0
    lines = [
        line
        for line in inbox_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1, "Same event must be recorded only once"


def test_th_inbox_wait_reads_only_new_complete_lines_and_handles_rotation(
    test_env: dict,
):
    """Inbox waiter initializes at EOF, emits each new line once, and resets after shrink."""
    owner = test_env["tmp_path"] / "inbox-owner"
    inbox_dir = owner / ".claude"
    inbox_dir.mkdir(parents=True)
    inbox = inbox_dir / "inbox.md"
    inbox.write_text("old event\n", encoding="utf-8")
    script = SCRIPTS_DIR / "th-inbox-wait.sh"
    env = {**test_env["env"], "TH_INBOX_OWNER": str(owner), "TH_POLL_SEC": "1"}

    initial = subprocess.run(
        [str(script), "0"], env=env, capture_output=True, text=True
    )
    assert initial.returncode == 0
    assert initial.stdout == (
        "[th-inbox-wait] 대기 시간 만료(사건 없음) — 다시 백그라운드로 실행할 것\n"
    )
    cursor = inbox_dir / ".inbox_cursor"
    assert cursor.read_text(encoding="utf-8").strip() == str(len(inbox.read_bytes()))

    breaker = (
        "2026-11-20 15:52 | workspace | 차단기(관찰) | 최근 10회 중 재실행·실패 8회 | -"
    )
    inbox.write_text(f"old event\nnew one\n{breaker}\n", encoding="utf-8")
    woke = subprocess.run([str(script), "0"], env=env, capture_output=True, text=True)
    assert woke.returncode == 0
    assert "[th-inbox-wait] 새 사건 2건" in woke.stdout
    assert woke.stdout.splitlines()[-2:] == ["new one", breaker]
    assert cursor.read_text(encoding="utf-8").strip() == str(len(inbox.read_bytes()))

    repeated = subprocess.run(
        [str(script), "0"], env=env, capture_output=True, text=True
    )
    assert repeated.returncode == 0
    assert repeated.stdout == (
        "[th-inbox-wait] 대기 시간 만료(사건 없음) — 다시 백그라운드로 실행할 것\n"
    )

    inbox.write_text("rotated event\n", encoding="utf-8")
    rotated = subprocess.run(
        [str(script), "0"], env=env, capture_output=True, text=True
    )
    assert rotated.returncode == 0
    assert rotated.stdout.splitlines()[-1] == "rotated event"
    assert cursor.read_text(encoding="utf-8").strip() == str(len(inbox.read_bytes()))


def test_th_inbox_wait_resolves_script_dir_through_symlink(test_env: dict):
    owner = test_env["tmp_path"] / "symlink-inbox-owner"
    inbox_dir = owner / ".claude"
    inbox_dir.mkdir(parents=True)
    inbox = inbox_dir / "inbox.md"
    inbox.write_text("old event\n", encoding="utf-8")
    linked_script = test_env["tmp_path"] / "bin" / "th-inbox-wait.sh"
    linked_script.parent.mkdir(exist_ok=True)
    linked_script.symlink_to(SCRIPTS_DIR / "th-inbox-wait.sh")
    env = {**test_env["env"], "TH_INBOX_OWNER": str(owner), "TH_POLL_SEC": "1"}

    initial = subprocess.run(
        [str(linked_script), "0"], env=env, capture_output=True, text=True
    )
    assert initial.returncode == 0, initial.stderr
    inbox.write_text("old event\nnew event\n", encoding="utf-8")

    woke = subprocess.run(
        [str(linked_script), "0"], env=env, capture_output=True, text=True
    )
    assert woke.returncode == 0, woke.stderr
    assert woke.stdout.splitlines()[-1] == "new event"


def test_th_inbox_wait_rejects_unresolved_owner(test_env: dict):
    script = SCRIPTS_DIR / "th-inbox-wait.sh"
    script_text = script.read_text(encoding="utf-8")
    injected = script_text.replace(
        "max_wait=${1:-21600}", "project_owner() { return 1; }\n\nmax_wait=${1:-21600}"
    )
    isolated = test_env["tmp_path"] / "isolated-inbox-wait.sh"
    isolated.write_text(injected, encoding="utf-8")
    isolated.chmod(0o755)
    (test_env["tmp_path"] / "th-watch-lib.sh").symlink_to(
        SCRIPTS_DIR / "th-watch-lib.sh"
    )

    failed = subprocess.run(
        [str(isolated), "0"], env=test_env["env"], capture_output=True, text=True
    )
    assert failed.returncode == 2
    assert "inbox owner를 해석할 수 없습니다" in failed.stderr


def test_th_inbox_wait_instances_coexist(test_env: dict):
    """Concurrent waiters retain independent registrations for different sessions of one owner."""
    owner = test_env["tmp_path"] / "one-waiter-owner"
    (owner / ".claude").mkdir(parents=True)
    script = SCRIPTS_DIR / "th-inbox-wait.sh"
    env = {**test_env["env"], "TH_INBOX_OWNER": str(owner), "TH_POLL_SEC": "1"}

    first = subprocess.Popen(
        [str(script), "30"],
        env={**env, "ORCA_PANE_KEY": "session-first"},
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        time.sleep(0.1)
        second = subprocess.Popen(
            [str(script), "1"],
            env={**env, "ORCA_PANE_KEY": "session-second"},
            stdout=subprocess.PIPE,
            text=True,
        )
        assert second.wait(timeout=3) == 0
        assert first.poll() is None
        assert (owner / ".claude" / ".inbox_wait.d" / str(first.pid)).is_file()
    finally:
        for proc in (first, locals().get("second")):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=3)


def test_th_launch_warns_when_no_inbox_waiter_exists(test_env: dict):
    """Registration warns on stderr when the owner has no inbox waiter."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_launch_inbox_wait")
    codex_stub = test_env["bin_dir"] / "codex"
    codex_stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    codex_stub.chmod(0o755)
    owner = test_env["tmp_path"] / "launch-owner"
    owner.mkdir()

    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task_dir)],
        env={**test_env["env"], "TH_INBOX_OWNER": str(owner)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "코디네이터 inbox 대기 없음" in result.stderr


def test_th_watchd_does_not_renotify_rewritten_done_in_same_attempt(test_env: dict):
    """A DONE report rewrite is still the same launch attempt and emits once."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_done_rewritten")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    done = task_dir / "DONE"
    done.write_text("initial completion\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")
    env = {**test_env["env"], "TH_ONCE": "1"}
    watchd = SCRIPTS_DIR / "th-watchd.sh"

    for contents in (
        "initial completion\n",
        "final report rewrite\n",
        "final digest rewrite\n",
    ):
        if contents != "initial completion\n":
            time.sleep(0.02)
            done.write_text(contents, encoding="utf-8")
        result = subprocess.run([str(watchd)], env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr

    inbox_lines = (
        (test_env["workspace"] / ".claude" / "inbox.md")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    event_lines = (
        (test_env["watch_dir"] / "events.log").read_text(encoding="utf-8").splitlines()
    )
    assert (
        sum("task_done_rewritten" in line and "완료" in line for line in inbox_lines)
        == 1
    )
    assert (
        sum("task_done_rewritten" in line and "[완료]" in line for line in event_lines)
        == 1
    )


def test_th_watchd_normalizes_legacy_worktree_owner(test_env: dict):
    main = test_env["tmp_path"] / "owner-main"
    subprocess.run(["git", "init", str(main)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(main), "config", "user.email", "test@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(main), "config", "user.name", "Test"], check=True)
    (main / "README").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(main), "add", "README"], check=True)
    subprocess.run(
        ["git", "-C", str(main), "commit", "-m", "base"],
        check=True,
        capture_output=True,
    )
    linked = test_env["tmp_path"] / "owner-linked"
    subprocess.run(
        ["git", "-C", str(main), "worktree", "add", str(linked)],
        check=True,
        capture_output=True,
    )
    task_dir = _create_task_dir(test_env["tmp_path"], "task_legacy_linked")
    (task_dir / ".th_owner").write_text(str(linked), encoding="utf-8")
    (task_dir / "DONE").write_text("done\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-watchd.sh")],
        env={**test_env["env"], "TH_ONCE": "1"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "task_legacy_linked" in (main / ".claude" / "inbox.md").read_text(
        encoding="utf-8"
    )


def test_th_watchd_notifies_done_after_prior_failed_marker(test_env: dict):
    task_dir = _create_task_dir(test_env["tmp_path"], "task_rerun")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "FAILED").write_text("first failure\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")
    env = {**test_env["env"], "TH_ONCE": "1"}
    assert (
        subprocess.run(
            [str(SCRIPTS_DIR / "th-watchd.sh")], env=env, capture_output=True, text=True
        ).returncode
        == 0
    )
    (task_dir / "FAILED").unlink()
    time.sleep(0.02)
    (task_dir / "DONE").write_text("rerun done\n", encoding="utf-8")
    assert (
        subprocess.run(
            [str(SCRIPTS_DIR / "th-watchd.sh")], env=env, capture_output=True, text=True
        ).returncode
        == 0
    )
    inbox = (test_env["workspace"] / ".claude" / "inbox.md").read_text(encoding="utf-8")
    assert "실패" in inbox and "완료" in inbox


def test_th_watchd_ignores_quota_log_older_than_worker_pid(test_env: dict):
    task_dir = _create_task_dir(test_env["tmp_path"], "task_stale_quota")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    log = task_dir / "agy.log"
    log.write_text("ERROR: rate limit exceeded\n", encoding="utf-8")
    time.sleep(0.02)
    (task_dir / "worker.pid").write_text("999999\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-watchd.sh")],
        env={**test_env["env"], "TH_ONCE": "1"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert not (test_env["watch_dir"] / "quota_lock.agy").exists()


def test_th_watchd_relaunches_only_a_dead_safe_open_step(test_env: dict):
    task_dir = _create_task_dir(test_env["tmp_path"], "task_safe_auto_retry")
    (task_dir / "STATUS").write_text(
        "2026-10-23 10:00:00 START step=collect replay=safe\n", encoding="utf-8"
    )
    invocations = test_env["tmp_path"] / "codex_invocations.txt"
    test_env["bin_dir"].joinpath("codex").write_text(
        f'#!/usr/bin/env bash\nprintf "%s|%s\\n" "$TZ" "$*" >> "{invocations}"\n',
        encoding="utf-8",
    )
    test_env["bin_dir"].joinpath("codex").chmod(0o755)
    launch = subprocess.run(
        [
            str(SCRIPTS_DIR / "th-launch.sh"),
            str(task_dir),
            "codex",
            "gpt-6.1-terra",
            "medium",
            str(task_dir),
        ],
        env={**test_env["env"], "TZ": "Asia/Seoul"},
        capture_output=True,
        text=True,
    )
    assert launch.returncode == 0, launch.stderr
    time.sleep(0.05)

    watched = subprocess.run(
        [str(SCRIPTS_DIR / "th-watchd.sh")],
        env={**test_env["env"], "TH_ONCE": "1", "TZ": "Asia/Seoul"},
        capture_output=True,
        text=True,
    )

    assert watched.returncode == 0, watched.stderr
    ledger = [
        json.loads(line)
        for line in (test_env["watch_dir"] / "usage.jsonl").read_text().splitlines()
    ]
    assert len(ledger) == 2
    assert ledger[-1]["worker"] == "codex"
    assert ledger[-1]["model"] == "gpt-6.1-terra"
    assert "TH_AUTO_RETRY" not in (task_dir / "codex.log").read_text(encoding="utf-8")
    calls = [
        line
        for line in invocations.read_text(encoding="utf-8").splitlines()
        if line.startswith("Asia/Seoul|")
    ]
    assert len(calls) == 2
    inbox = (test_env["workspace"] / ".claude/inbox.md").read_text(encoding="utf-8")
    assert "자동 재시도 1/2 — 단계=collect" in inbox


@pytest.mark.parametrize(
    "condition",
    (
        "failed",
        "never",
        "inspect",
        "no_steps",
        "quota",
        "quota_error",
        "cap",
        "recent",
        "disabled",
    ),
)
@pytest.mark.usefixtures("quota_enabled")
def test_th_watchd_does_not_auto_retry_unsafe_or_limited_cases(
    test_env: dict, condition: str
):
    task_dir = _create_task_dir(test_env["tmp_path"], f"no_auto_{condition}")
    status = "2026-10-23 10:00:00 START step=collect replay=safe\n"
    if condition == "never":
        status = status.replace("safe", "never")
    elif condition == "inspect":
        status = status.replace("safe", "inspect")
    elif condition == "no_steps":
        status = "2026-10-23 10:00:00 running\n"
    (task_dir / "STATUS").write_text(status, encoding="utf-8")
    if condition == "failed":
        (task_dir / "FAILED").write_text("permission denied\n", encoding="utf-8")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / ".th_worktree").write_text(str(task_dir), encoding="utf-8")
    (task_dir / "worker.pid").write_text("999999\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")
    count = 3 if condition == "cap" else 1
    rows = [
        {
            "v": 1,
            "at": f"2026-10-23T00:0{index}:00Z",
            "task": str(task_dir),
            "attempt": index + 1,
            "worker": "codex",
            "model": "gpt-6.1-terra",
            "effort": "medium",
            "owner": str(test_env["workspace"]),
            "override": None,
        }
        for index in range(count)
    ]
    (test_env["watch_dir"] / "usage.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )
    if condition == "quota":
        (test_env["watch_dir"] / "quota_lock.codex").write_text("locked\n")
    if condition == "quota_error":
        (task_dir / "codex.log").write_text("ERROR: rate limit exceeded\n")
    if condition == "recent":
        (test_env["watch_dir"] / "auto_retries.tsv").write_text(
            f"{int(time.time())}\t{task_dir}\tcollect\n", encoding="utf-8"
        )
    marker = test_env["tmp_path"] / "unexpected_launch"
    test_env["bin_dir"].joinpath("codex").write_text(
        f'#!/usr/bin/env bash\ntouch "{marker}"\n', encoding="utf-8"
    )
    test_env["bin_dir"].joinpath("codex").chmod(0o755)
    env = {**test_env["env"], "TH_ONCE": "1"}
    if condition == "disabled":
        env["TH_AUTO_RETRY"] = "0"
    if condition == "quota_error":
        env["TH_QUOTA_LOCK"] = "0"

    watched = subprocess.run(
        [str(SCRIPTS_DIR / "th-watchd.sh")], env=env, capture_output=True, text=True
    )

    assert watched.returncode == 0, watched.stderr
    assert not marker.exists()
    assert (
        len((test_env["watch_dir"] / "usage.jsonl").read_text().splitlines()) == count
    )


@pytest.mark.usefixtures("quota_enabled")
def test_th_launch_expired_capacity_lock_does_not_block_but_quota_does(test_env: dict):
    task_dir = _create_task_dir(test_env["tmp_path"], "task_expired_capacity")
    lock = test_env["watch_dir"] / "quota_lock.codex"
    lock.write_text("capacity exceeded | expires=1\n", encoding="utf-8")
    env = {**test_env["env"], "TH_IGNORE_QUOTA_LOCK": "0"}
    allowed = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task_dir)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert allowed.returncode == 0, allowed.stderr
    lock.write_text("rate limit exceeded\n", encoding="utf-8")
    blocked = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task_dir)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert blocked.returncode == 3


def test_th_watchd_notify_send_desktop(test_env: dict):
    """A. 상시 감시 데몬: notify-send가 있으면 데스크톱 알림, 없으면 건너뜀."""
    notify_log = test_env["tmp_path"] / "notify.log"
    notify_stub = test_env["bin_dir"] / "notify-send"
    notify_stub.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{notify_log}"\n',
        encoding="utf-8",
    )
    notify_stub.chmod(notify_stub.stat().st_mode | stat.S_IEXEC)

    task_dir = _create_task_dir(test_env["tmp_path"], "task_daemon_notify")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "DONE").write_text("Completed\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")

    watchd_script = SCRIPTS_DIR / "th-watchd.sh"
    env = dict(test_env["env"])
    env["TH_ONCE"] = "1"
    res = subprocess.run([str(watchd_script)], env=env, capture_output=True, text=True)
    assert res.returncode == 0
    assert notify_log.is_file(), "notify-send must be invoked"
    assert "task_daemon_notify" in notify_log.read_text(encoding="utf-8")


def test_th_watchd_and_th_watch_marker_separation(test_env: dict):
    """A. 상시 감시 데몬과 th-watch의 표시 파일 분리 (.th_daemon.* vs .th_notified.*)."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_separation")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "DONE").write_text("Completed\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")

    watchd_script = SCRIPTS_DIR / "th-watchd.sh"
    env = dict(test_env["env"])
    env["TH_ONCE"] = "1"
    res_d = subprocess.run(
        [str(watchd_script)], env=env, capture_output=True, text=True
    )
    assert res_d.returncode == 0
    assert (task_dir / ".th_daemon.done").is_file(), "Daemon uses .th_daemon.* marker"
    assert not (task_dir / ".th_notified.done").exists(), "th-watch marker untouched"

    # Now run th-watch.sh; it should still detect DONE because .th_notified.done is absent
    watch_script = SCRIPTS_DIR / "th-watch.sh"
    env["TH_POLL_SEC"] = "1"
    res_w = subprocess.run(
        [str(watch_script), "2"], env=env, capture_output=True, text=True
    )
    assert res_w.returncode == 0
    assert "완료" in res_w.stdout
    assert (task_dir / ".th_notified.done").is_file()


def test_th_watchd_single_instance_flock(test_env: dict):
    """A. 상시 감시 데몬은 flock으로 단일 인스턴스만 실행."""
    watch_dir = test_env["watch_dir"]
    lock_file = watch_dir / "watchd.lock"

    # Hold the lock in a background process
    proc = subprocess.Popen(
        ["bash", "-c", f"exec 201>'{lock_file}'; flock 201; sleep 10"]
    )
    try:
        time.sleep(0.2)
        watchd_script = SCRIPTS_DIR / "th-watchd.sh"
        env = dict(test_env["env"])
        env["TH_ONCE"] = "1"
        res = subprocess.run(
            [str(watchd_script)], env=env, capture_output=True, text=True
        )
        assert res.returncode == 0, "Second instance should exit cleanly"
        assert "already running" in res.stderr.lower() or res.stdout == ""
    finally:
        proc.terminate()
        proc.wait()


def test_th_launch_starts_daemon_if_not_running(test_env: dict):
    """A. Relative th-launch invocation starts a daemon from the repository cwd."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_launch_daemon")

    cmd = [
        "bash",
        "scripts/th-launch.sh",
        str(task_dir),
        "codex",
        "gpt-6.1-terra",
        "medium",
        str(task_dir),
    ]
    env = dict(test_env["env"])
    env.pop("TH_NO_DAEMON")
    res = subprocess.run(cmd, cwd=REPO_ROOT, env=env, capture_output=True, text=True)
    assert res.returncode == 0

    lock_file = test_env["watch_dir"] / "watchd.lock"
    assert lock_file.is_file(), (
        "Daemon lock file should be touched/created by daemon launch"
    )
    assert _watchd_pids_for(test_env["watch_dir"]), "Daemon should be running"


def test_watch_cli_completed_verified_records_jev_decision(test_env: dict):
    """C. Jev 관찰: 완료+검수통과 시 DecisionRouter로 판단 후 jev_decisions.log 기록."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_jev_done")
    (task_dir / "STATUS").write_text(
        "[2026-10-13 14:00] Step 1\n[2026-10-13 14:05] Step 2\n", encoding="utf-8"
    )
    (task_dir / "WORKLOG.md").write_text("## Goal\nComplete task\n", encoding="utf-8")
    (task_dir / "VERIFIED").write_text("=== 검수 통과 ===\n", encoding="utf-8")

    watch_dir = test_env["watch_dir"]
    jev_log = watch_dir / "jev_decisions.log"

    env = dict(test_env["env"])
    env["TYPESAFE_API_KEY"] = "fake-key-for-test"
    cmd = [
        "python3",
        "-m",
        "team_harness.decisions.watch_cli",
        str(task_dir),
        "완료",
        str(watch_dir),
    ]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert res.returncode == 0
    assert jev_log.is_file(), "jev_decisions.log must be created"
    log_content = jev_log.read_text(encoding="utf-8")
    assert "task_jev_done" in log_content
    assert "완료" in log_content
    assert "choice=" in log_content


def test_watch_cli_stalled_records_jev_decision(test_env: dict):
    """C. Jev 관찰: 멈춤 시 WAIT_MORE, KILL, NOTIFY 선택지 중 판단."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_jev_stall")
    (task_dir / "STATUS").write_text("Working\n", encoding="utf-8")
    (task_dir / "WORKLOG.md").write_text("Long operation\n", encoding="utf-8")

    watch_dir = test_env["watch_dir"]
    jev_log = watch_dir / "jev_decisions.log"

    env = dict(test_env["env"])
    env["TYPESAFE_API_KEY"] = "fake-key"
    cmd = [
        "python3",
        "-m",
        "team_harness.decisions.watch_cli",
        str(task_dir),
        "멈춤",
        str(watch_dir),
    ]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert res.returncode == 0
    assert jev_log.is_file()
    log_content = jev_log.read_text(encoding="utf-8")
    assert "task_jev_stall" in log_content
    assert "멈춤" in log_content


def test_watch_cli_skips_unsupported_events(test_env: dict):
    """C. Jev 관찰: 그 외 사건(실패 등)은 호출/기록하지 않고 스킵."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_jev_fail")
    (task_dir / "FAILED").write_text("Some error\n", encoding="utf-8")

    watch_dir = test_env["watch_dir"]
    jev_log = watch_dir / "jev_decisions.log"
    if jev_log.exists():
        jev_log.unlink()

    env = dict(test_env["env"])
    cmd = [
        "python3",
        "-m",
        "team_harness.decisions.watch_cli",
        str(task_dir),
        "실패",
        str(watch_dir),
    ]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert res.returncode == 0
    assert not jev_log.exists(), "Unsupported events should not produce decisions"


def test_watch_cli_failure_does_not_break_daemon(test_env: dict):
    """C. Jev 관찰: Jev 관찰 실패(API 키 없음/에러 등) 시에도 감시 지속."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_daemon_jev_fail")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "DONE").write_text("Done\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")

    watchd_script = SCRIPTS_DIR / "th-watchd.sh"
    env = dict(test_env["env"])
    env["TH_ONCE"] = "1"
    env["TYPESAFE_API_KEY"] = ""
    env.pop("JEV_API_KEY", None)

    res = subprocess.run([str(watchd_script)], env=env, capture_output=True, text=True)
    assert res.returncode == 0

    inbox_file = test_env["workspace"] / ".claude" / "inbox.md"
    assert inbox_file.is_file(), "Daemon must still record to inbox despite Jev errors"


def test_watch_cli_quota_records_jev_decision(test_env: dict):
    """C. Jev 관찰: 쿼터 시 LOCK_AND_WAIT, NOTIFY 선택지 중 판단."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_jev_quota")
    (task_dir / "STATUS").write_text("Quota error\n", encoding="utf-8")

    watch_dir = test_env["watch_dir"]
    jev_log = watch_dir / "jev_decisions.log"
    if jev_log.exists():
        jev_log.unlink()

    env = dict(test_env["env"])
    env["TYPESAFE_API_KEY"] = "fake-key"
    cmd = [
        "python3",
        "-m",
        "team_harness.decisions.watch_cli",
        str(task_dir),
        "워커 오류(쿼터·용량)",
        str(watch_dir),
    ]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert res.returncode == 0
    assert jev_log.is_file()
    log_content = jev_log.read_text(encoding="utf-8")
    assert "task_jev_quota" in log_content
    assert "choice=" in log_content


def test_th_watchd_jev_watch_off(test_env: dict):
    """C. Jev 관찰: TH_JEV_WATCH=off 설정 시 Jev 결정을 기록하지 않음."""
    task_dir = _create_task_dir(test_env["tmp_path"], "task_daemon_jev_off")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "DONE").write_text("Done\n", encoding="utf-8")
    (task_dir / "VERIFIED").write_text("Passed\n", encoding="utf-8")
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")

    jev_log = test_env["watch_dir"] / "jev_decisions.log"
    if jev_log.exists():
        jev_log.unlink()

    watchd_script = SCRIPTS_DIR / "th-watchd.sh"
    env = dict(test_env["env"])
    env["TH_ONCE"] = "1"
    env["TH_JEV_WATCH"] = "off"
    env["TYPESAFE_API_KEY"] = "fake-key"

    res = subprocess.run([str(watchd_script)], env=env, capture_output=True, text=True)
    assert res.returncode == 0

    assert not jev_log.exists(), (
        "jev_decisions.log must not be written when TH_JEV_WATCH=off"
    )


def test_quota_error_line_ignores_code_and_diff_lines(test_env: dict):
    """Regression (10-16): source/diff lines containing quota regexes must not lock."""
    log = test_env["tmp_path"] / "codex.log"
    log.write_text(
        "\n".join(
            [
                "      if (lower ~ /(hit your usage limit|usage limit reached|rate limit exceeded|resource_exhausted|quota exceeded|at capacity|capacity exceeded)/) last = $0",
                "+      if (lower ~ /(hit your usage limit|usage limit reached|rate limit exceeded)/) last = $0",
                "-      if (lower ~ /(hit your usage limit|usage limit reached)/) last = $0",
                'if re.search(r"ERROR[: ]|RESOURCE_EXHAUSTED|quota exceeded|rate limit exceeded", line):',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    library = SCRIPTS_DIR / "th-watch-lib.sh"
    command = f'source "{library}"; quota_error_line "{log}"'
    res = subprocess.run(
        ["bash", "-c", command], env=test_env["env"], capture_output=True, text=True
    )
    assert res.returncode == 0
    assert res.stdout == ""

    # th-status must also ignore code/diff lines in codex.log
    task_dir = _create_task_dir(test_env["tmp_path"], "task_code_diff_no_quota")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "codex.log").write_text(
        log.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (task_dir / "context_exit_requested.json").write_text(
        '{"action":"rollover","reason":"context_cap_exceeded"}\n', encoding="utf-8"
    )
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")
    status_res = subprocess.run(
        [str(SCRIPTS_DIR / "th-status.sh"), "-a"],
        env=test_env["env"],
        capture_output=True,
        text=True,
    )
    assert status_res.returncode == 0
    assert "워커 오류" not in status_res.stdout

    # Real Codex and agy CLI error forms must still match independently.
    for quota_line in (
        "ERROR: You've hit your usage limit. Please try again later.",
        "error: Individual quota reached. Please retry later.",
        'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED: quota exceeded"}',
        "stream error: unexpected status 429 Too Many Requests",
    ):
        log.write_text(quota_line + "\n", encoding="utf-8")
        res_match = subprocess.run(
            ["bash", "-c", command], env=test_env["env"], capture_output=True, text=True
        )
        assert res_match.returncode == 0
        assert quota_line in res_match.stdout


def test_th_launch_and_watch_context_rollover_resume_and_status(test_env: dict):
    """Stage 3a: th-launch dispatches, rejects active conflict, parks on exit, resumes short, and renders status."""
    import json

    from team_harness.worker_context import registry_path_for_workspace

    env = dict(test_env["env"])
    env["HOME"] = str(test_env["tmp_path"])
    env["TEAM_HARNESS_WORKER_CONTEXT_ENABLED"] = "1"
    env["TH_POLL_SEC"] = "1"

    # Stub codex that records argv and emits thread.started JSON
    args_file = test_env["tmp_path"] / "codex_args.txt"
    codex_stub = test_env["bin_dir"] / "codex"
    codex_stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$@" > "{args_file}"\n'
        'printf \'{"type":"thread.started","thread_id":"sid-stage3a-1"}\\n\'\n'
        'sleep "${STUB_SLEEP:-0.2}"\n',
        encoding="utf-8",
    )
    codex_stub.chmod(0o755)

    rollout = (
        test_env["tmp_path"]
        / ".codex"
        / "sessions"
        / "2026"
        / "10"
        / "rollout-sid-stage3a-1.jsonl"
    )
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_text(
        json.dumps(
            {
                "type": "event_msg",
                "session_id": "sid-stage3a-1",
                "payload": {
                    "call_id": "call-1",
                    "info": {"last_token_usage": {"input_tokens": 58000}},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    task_dir = _create_task_dir(test_env["tmp_path"], "task_ctx_3a")
    (task_dir / "task.md").write_text(
        "---\ntask_key: exp/stage3a\nfollow_up: normal\nkind: code\n---\n# Stage 3a Task\nRun step 1.\n",
        encoding="utf-8",
    )
    (task_dir / "STATUS").write_text("2026-10-16T10:00:00Z STEP1\n", encoding="utf-8")
    (task_dir / "WORKLOG.md").write_text(
        "key: exp/stage3a\ngoal: step 1\nnext step: step 2\n", encoding="utf-8"
    )

    launch_script = SCRIPTS_DIR / "th-launch.sh"
    res1 = subprocess.run(
        [str(launch_script), str(task_dir), "codex", str(test_env["workspace"])],
        env={**env, "STUB_SLEEP": "5"},
        capture_output=True,
        text=True,
    )
    assert res1.returncode == 0, res1.stderr

    # While active worker is alive, launching same task_key must be rejected
    res_conflict = subprocess.run(
        [str(launch_script), str(task_dir), "codex", str(test_env["workspace"])],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res_conflict.returncode == 75
    assert res_conflict.stdout.strip() == "이미 실행 중"

    # Check th-status shows active context tag on running row in default view and full line in -a
    status_active = subprocess.run(
        [str(SCRIPTS_DIR / "th-status.sh")],
        # Relaunch STATUS now records worker/model/effort; reserve enough
        # terminal width to exercise the context tag rather than truncating it.
        env={**env, "COLUMNS": "180"},
        capture_output=True,
        text=True,
    )
    assert status_active.returncode == 0
    assert "▶ 실행 중" in status_active.stdout
    assert "맥락 58k/60k" in status_active.stdout, status_active.stdout
    assert "unknown" not in status_active.stdout

    status_active_all = subprocess.run(
        [str(SCRIPTS_DIR / "th-status.sh"), "-a"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert status_active_all.returncode == 0
    assert "exp/stage3a |" in status_active_all.stdout
    assert "| active |" in status_active_all.stdout

    # Kill the sleep worker and mark DONE so th-watch reaps and parks it
    w_pid = int((task_dir / "worker.pid").read_text(encoding="utf-8").strip())
    try:
        os.killpg(os.getpgid(w_pid), signal.SIGTERM)
    except OSError:
        pass
    time.sleep(0.2)
    (task_dir / "DONE").write_text("Step 1 done\n", encoding="utf-8")

    watch_res = subprocess.run(
        [str(SCRIPTS_DIR / "th-watch.sh"), "2"], env=env, capture_output=True, text=True
    )
    assert watch_res.returncode == 0
    assert "완료" in watch_res.stdout

    reg_path = registry_path_for_workspace(test_env["workspace"])
    reg_data = json.loads(reg_path.read_text(encoding="utf-8"))
    sessions = reg_data["sessions"]
    assert len(sessions) == 1
    assert sessions[0]["state"] == "parked"
    assert sessions[0]["session_id"] == "sid-stage3a-1"
    assert sessions[0]["input_tokens"] == 58000
    assert sessions[0]["measurement_status"] == "measured"

    # Re-add task to tasks.txt and check th-status renders 58k(measured) | parked | resume
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")
    (task_dir / "task.md").write_text(
        "---\ntask_key: exp/stage3a\nfollow_up: short\nkind: code\n---\n# Stage 3a Task\nQuick fix.\n",
        encoding="utf-8",
    )
    status_parked = subprocess.run(
        [str(SCRIPTS_DIR / "th-status.sh"), "-a"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert status_parked.returncode == 0
    assert "맥락 58k(measured) | parked | resume" in status_parked.stdout

    # Launching with follow_up: short resumes sid-stage3a-1
    res_resume = subprocess.run(
        [str(launch_script), str(task_dir), "codex", str(test_env["workspace"])],
        env={**env, "STUB_SLEEP": "0.1"},
        capture_output=True,
        text=True,
    )
    assert res_resume.returncode == 0, res_resume.stderr
    time.sleep(0.3)
    recorded_args = args_file.read_text(encoding="utf-8").splitlines()
    assert "resume" in recorded_args
    assert "sid-stage3a-1" in recorded_args


def test_th_watch_long_running_wait_detection_and_job_preservation(test_env: dict):
    """Stage 3a: detect consecutive sleep polls while job.pid is alive, ignore prompt/false-positives, terminate only worker after grace, and notify on job completion."""
    env = dict(test_env["env"])
    env["HOME"] = str(test_env["tmp_path"])
    env["TEAM_HARNESS_WORKER_CONTEXT_ENABLED"] = "1"
    env["TH_POLL_SEC"] = "1"

    task_dir = _create_task_dir(test_env["tmp_path"], "task_long_job")
    (task_dir / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (task_dir / "task.md").write_text(
        "---\ntask_key: exp/long-job\nfollow_up: normal\nkind: code\n---\n# Long Job\nDo not sleep in a loop.\n",
        encoding="utf-8",
    )
    (task_dir / "STATUS").write_text(
        "2026-10-16T10:00:00Z TRAINING\n", encoding="utf-8"
    )
    (test_env["watch_dir"] / "tasks.txt").write_text(f"{task_dir}\n", encoding="utf-8")

    # Spawn detached long job and separate worker in distinct process groups
    job_proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    worker_proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        # 1. False positive check: when job.pid == worker.pid, it is NOT a detached job
        (task_dir / "worker.pid").write_text(f"{worker_proc.pid}\n", encoding="utf-8")
        from team_harness.agents.process_identity import capture_starttime

        (task_dir / "worker.pid.start").write_text(
            json.dumps(
                {"pid": worker_proc.pid, "start": capture_starttime(worker_proc.pid)}
            )
        )
        (task_dir / "job.pid").write_text(f"{worker_proc.pid}\n", encoding="utf-8")
        (task_dir / "codex.log").write_text(
            "Do not poll in a loop (sleep -> check -> sleep)\n"
            '{"type":"item.completed","item":{"id":"1","type":"command_execution","command":"sleep 5"}}\n'
            '{"type":"item.completed","item":{"id":"2","type":"command_execution","command":"sleep 5"}}\n',
            encoding="utf-8",
        )
        subprocess.run(
            [str(SCRIPTS_DIR / "th-watch.sh"), "1"],
            env={**env, "TH_HANDOFF_STALL_MIN": "0"},
            capture_output=True,
            text=True,
        )
        assert not (task_dir / "context_exit_requested.json").exists()

        # 2. Distinct job.pid, but only prompt echo / prose mentioning sleep -> no false positive
        (task_dir / "job.pid").write_text(f"{job_proc.pid}\n", encoding="utf-8")
        (task_dir / "codex.log").write_text(
            "Prompt echo: sleep 10 && ps -ef\n"
            "- sleep 30\n"
            '{"type":"item.completed","item":{"id":"1","type":"command_execution","command":"sleep 5"}}\n',
            encoding="utf-8",
        )
        subprocess.run(
            [str(SCRIPTS_DIR / "th-watch.sh"), "1"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert not (task_dir / "context_exit_requested.json").exists()

        # 3. Second consecutive sleep+status poll without artifact change triggers warning + exit request
        with (task_dir / "codex.log").open("a", encoding="utf-8") as lf:
            lf.write(
                '{"type":"item.completed","item":{"id":"2","type":"command_execution","command":"sleep 5 && ps -p '
                + str(job_proc.pid)
                + '"}}\n'
            )
        watch_warn = subprocess.run(
            [str(SCRIPTS_DIR / "th-watch.sh"), "2"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert watch_warn.returncode == 0
        assert "긴 실행 대기" in watch_warn.stdout
        assert (task_dir / "context_exit_requested.json").is_file()

        # 4. After grace timeout (TH_EXIT_GRACE_SEC=0), harness writes minimal worklog, kills worker group, preserves job.pid
        watch_kill = subprocess.run(
            [str(SCRIPTS_DIR / "th-watch.sh"), "2"],
            env={**env, "TH_EXIT_GRACE_SEC": "0", "TH_KILL_GRACE_SEC": "1"},
            capture_output=True,
            text=True,
        )
        assert watch_kill.returncode == 0
        assert (task_dir / "WORKLOG.md").is_file()
        assert worker_proc.poll() is not None, "worker process must be terminated"
        assert job_proc.poll() is None, "detached job.pid must remain alive"

        # 5. A dead detached job with no terminal marker is a suspected failure.
        job_proc.terminate()
        job_proc.wait(timeout=5)
        watch_job_done = subprocess.run(
            [str(SCRIPTS_DIR / "th-watch.sh"), "2"],
            env={**env, "TH_HANDOFF_STALL_MIN": "0"},
            capture_output=True,
            text=True,
        )
        assert watch_job_done.returncode == 0
        assert "워커 중단(인계 없음)" in watch_job_done.stdout
        assert not (task_dir / "DONE").exists()
        assert (task_dir / ".th_job_completed").is_file()

        # 6. Result analysis launch forces fresh even when follow_up is short
        args_file = test_env["tmp_path"] / "post_job_args.txt"
        codex_stub = test_env["bin_dir"] / "codex"
        codex_stub.write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{args_file}"\n',
            encoding="utf-8",
        )
        codex_stub.chmod(0o755)
        (task_dir / "task.md").write_text(
            "---\ntask_key: exp/long-job\nfollow_up: short\nkind: code\n---\n# Analyze Long Job\n",
            encoding="utf-8",
        )
        res_post = subprocess.run(
            [
                str(SCRIPTS_DIR / "th-launch.sh"),
                str(task_dir),
                "codex",
                str(test_env["workspace"]),
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert res_post.returncode == 0, res_post.stderr
        time.sleep(0.2)
        post_args = args_file.read_text(encoding="utf-8").splitlines()
        assert "resume" not in post_args
    finally:
        for proc in (job_proc, worker_proc):
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)


def test_th_launch_handoff_preserves_job_pid_and_embeds_experiment_and_minimal_worklog(
    test_env: dict,
):
    """Stage 3a: handoff preserves job.pid/WORKLOG/EXPERIMENT, generates minimal worklog on invalid doc, and defers kill when pgid is shared."""
    env = dict(test_env["env"])
    env["HOME"] = str(test_env["tmp_path"])
    env["TEAM_HARNESS_WORKER_CONTEXT_ENABLED"] = "1"
    env["TH_POLL_SEC"] = "1"

    args_file = test_env["tmp_path"] / "handoff_args.txt"
    codex_stub = test_env["bin_dir"] / "codex"
    codex_stub.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{args_file}"\n', encoding="utf-8"
    )
    codex_stub.chmod(0o755)

    task_dir = _create_task_dir(test_env["tmp_path"], "task_handoff_exp")
    exp_dir = test_env["tmp_path"] / "experiments" / "resnet-baseline"
    exp_dir.mkdir(parents=True, exist_ok=True)
    exp_file = exp_dir / "EXPERIMENT.md"
    exp_file.write_text(
        "# Experiment resnet-baseline\nbaseline: acc=0.81\n", encoding="utf-8"
    )

    (task_dir / "task.md").write_text(
        "---\ntask_key: experiment/resnet-baseline\nfollow_up: normal\nkind: code\n---\n# ResNet Handoff\nContinue work.\n",
        encoding="utf-8",
    )
    # Write oversized (>60 lines) WORKLOG.md to trigger minimal worklog snapshot while preserving original
    oversized_wl = "\n".join(
        [f"line {i}: experiments/resnet-baseline/EXPERIMENT.md" for i in range(65)]
    )
    (task_dir / "WORKLOG.md").write_text(oversized_wl + "\n", encoding="utf-8")
    (task_dir / "codex.log").write_text(
        "SECRET_PREVIOUS_SESSION_LOG_DO_NOT_INLINE\n", encoding="utf-8"
    )
    (task_dir / "context_exit_requested.json").write_text(
        '{"action":"rollover","reason":"context_cap_exceeded"}\n', encoding="utf-8"
    )

    job_proc = subprocess.Popen(["sleep", "30"])
    same_group_worker = subprocess.Popen(["sleep", "30"])
    try:
        (task_dir / "job.pid").write_text(f"{job_proc.pid}\n", encoding="utf-8")
        (task_dir / "worker.pid").write_text("999997\n", encoding="utf-8")

        res = subprocess.run(
            [
                str(SCRIPTS_DIR / "th-launch.sh"),
                str(task_dir),
                "codex",
                str(test_env["workspace"]),
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        # job.pid and original WORKLOG.md must be preserved; minimal worklog created
        assert (task_dir / "job.pid").read_text(encoding="utf-8").strip() == str(
            job_proc.pid
        )
        assert (
            (task_dir / "WORKLOG.md").read_text(encoding="utf-8").startswith("line 0:")
        )
        assert (task_dir / "WORKLOG.minimal.md").is_file()

        time.sleep(0.2)
        prompt_text = args_file.read_text(encoding="utf-8")
        assert "Handoff WORKLOG" in prompt_text
        assert "Handoff EXPERIMENT" in prompt_text
        assert "baseline: acc=0.81" in prompt_text
        assert "SECRET_PREVIOUS_SESSION_LOG_DO_NOT_INLINE" not in prompt_text

        # When worker and job share the same PGID, forced kill must be deferred
        (task_dir / "worker.pid").write_text(
            f"{same_group_worker.pid}\n", encoding="utf-8"
        )
        (task_dir / "context_exit_requested.json").write_text(
            '{"action":"rollover","reason":"long_running_wait","requested_at_epoch":1}\n',
            encoding="utf-8",
        )
        (test_env["watch_dir"] / "tasks.txt").write_text(
            f"{task_dir}\n", encoding="utf-8"
        )
        watch_defer = subprocess.run(
            [str(SCRIPTS_DIR / "th-watch.sh"), "2"],
            env={**env, "TH_EXIT_GRACE_SEC": "0"},
            capture_output=True,
            text=True,
        )
        assert watch_defer.returncode == 0
        assert "보류" in watch_defer.stdout
        assert same_group_worker.poll() is None
        assert job_proc.poll() is None
    finally:
        for proc in (same_group_worker, job_proc):
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)


@pytest.mark.usefixtures("quota_enabled")
def test_th_status_sectioned_table_and_formatting(test_env: dict):
    """Verify sectioned human-readable table: classification, time units, EAW alignment, narrow width, and NO_COLOR."""
    import unicodedata

    now_ts = time.time()
    status_script = SCRIPTS_DIR / "th-status.sh"

    # 1. Running task (robot_vision3_autolabel -> robot3, started 42m ago, updated <1m ago)
    t_run = _create_task_dir(
        test_env["tmp_path"] / "robot_vision3_autolabel" / "outputs" / "runs",
        "한글작업_실행",
    )
    (t_run / ".th_owner").write_text(str(test_env["workspace"]), encoding="utf-8")
    (t_run / "codex.log").write_text(
        "model: gpt-6.1-terra\nreasoning effort: medium\n", encoding="utf-8"
    )
    (t_run / "STATUS").write_text(
        "2026-10-19T10:20:00+09:00 HUMAN smoke 진행\n", encoding="utf-8"
    )

    # 2. Failed task (updated 38m ago)
    t_fail = _create_task_dir(
        test_env["tmp_path"] / "robot_vision3_autolabel" / "outputs" / "runs", "eval_h1"
    )
    (t_fail / "codex.log").write_text(
        "model: gpt-6.1-terra\nreasoning effort: medium\n", encoding="utf-8"
    )
    (t_fail / "FAILED").write_text("self-check mismatch\n", encoding="utf-8")
    (t_fail / "STATUS").write_text(
        "2026-10-19T10:30:00+09:00 FAILED: self-check mismatch\n", encoding="utf-8"
    )
    fail_ts = now_ts - 38 * 60
    for p in t_fail.iterdir():
        os.utime(p, (fail_ts, fail_ts))

    # 3. Done within 24h (updated 2h ago)
    t_done = _create_task_dir(
        test_env["tmp_path"] / "team-harness" / "_outputs", "worker_read_policy"
    )
    (t_done / "codex.log").write_text(
        "model: gpt-6.1-terra\nreasoning effort: high\n", encoding="utf-8"
    )
    (t_done / "DONE").write_text("1034 passed\n", encoding="utf-8")
    (t_done / "STATUS").write_text(
        "2026-10-19T09:00:00+09:00 DONE: 1034 passed\n", encoding="utf-8"
    )
    done_ts = now_ts - 2 * 3600 - 120
    for p in t_done.iterdir():
        os.utime(p, (done_ts, done_ts))

    # 4. Dead task from 3 days ago (no DONE/FAILED, no live process)
    t_old_dead = _create_task_dir(
        test_env["tmp_path"] / "robot_vision3_autolabel" / "outputs" / "runs",
        "old_dead_task",
    )
    (t_old_dead / "worker.pid").write_text("999996\n", encoding="utf-8")
    (t_old_dead / "STATUS").write_text(
        "2026-10-16T10:00:00+09:00 WAITING_FOR_S_DISTILL\n", encoding="utf-8"
    )
    old_ts = now_ts - 3 * 24 * 3600
    for p in t_old_dead.iterdir():
        os.utime(p, (old_ts, old_ts))

    # 5. Task with only DONE in STATUS (no DONE file, updated 50m ago)
    t_status_done = _create_task_dir(
        test_env["tmp_path"] / "team-harness" / "_outputs", "status_only_done"
    )
    (t_status_done / "STATUS").write_text("상태: DONE\n", encoding="utf-8")
    sd_ts = now_ts - 50 * 60
    for p in t_status_done.iterdir():
        os.utime(p, (sd_ts, sd_ts))

    # Quota lock with a future expiry
    quota_expiry = int(now_ts + 3600)
    (test_env["watch_dir"] / "quota_lock.codex").write_text(
        f"task | expires={quota_expiry}\n", encoding="utf-8"
    )

    proc = subprocess.Popen(["sleep", "30"], env=test_env["env"])
    try:
        (t_run / "worker.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
        start_42m = now_ts - 42 * 60
        os.utime(t_run / "worker.pid", (start_42m, start_42m))
        os.utime(t_run / "STATUS", (now_ts - 10, now_ts - 10))

        tasks_txt = test_env["watch_dir"] / "tasks.txt"
        tasks_txt.write_text(
            "\n".join(map(str, [t_run, t_fail, t_done, t_old_dead, t_status_done]))
            + "\n",
            encoding="utf-8",
        )

        res = subprocess.run(
            [str(status_script)],
            env={**test_env["env"], "COLUMNS": "100", "NO_COLOR": "1"},
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        out = res.stdout
        assert "\033[" not in out

        # Header counts: 실행 1 · 주의 1 · 끝남 2 · 오래된 미정리 1 (숨김)
        assert (
            "실행 1 · 주의 1 (표시 1) · 끝남 2 (표시 2) · 오래된 미정리 1 (숨김)" in out
        )
        assert "▶ 실행 중" in out
        assert "⚠ 주의 필요" in out
        assert "✓ 최근 끝남 (24h)" in out
        assert "old_dead_task" not in out
        assert "status_only_done" in out

        # Time formatting check: 42분, 방금, 38분 전, 2시간 전, 50분 전
        assert "42분" in out
        assert "방금" in out
        assert "38분 전" in out
        assert "2시간 전" in out
        assert "50분 전" in out
        unlock = time.localtime(quota_expiry)
        fmt = "%H:%M" if unlock[:3] == time.localtime()[:3] else "%m-%d %H:%M"
        assert f"codex 잠김({time.strftime(fmt, unlock)} 해제)" in out

        # East Asian Width alignment check across table rows
        def disp_w(s: str) -> int:
            return sum(
                2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in s
            )

        header_line = next(
            line
            for line in out.splitlines()
            if "프로젝트" in line and "워커/모델" in line
        )
        stage_col_offset = disp_w(header_line.split("단계")[0])
        for row_marker in ("한글작업_실행",):
            row_line = next(line for line in out.splitlines() if row_marker in line)
            # Verify the stage column starts at the exact same display width column
            acc_w = 0
            cut_idx = 0
            for idx, ch in enumerate(row_line):
                if acc_w == stage_col_offset:
                    cut_idx = idx
                    break
                acc_w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
            assert acc_w == stage_col_offset, f"Misaligned row: {row_line}"
            assert row_line[cut_idx - 2 : cut_idx] == "  "

        # Narrow terminal (<80 cols) drops 워커/모델 column
        res_narrow = subprocess.run(
            [str(status_script)],
            env={**test_env["env"], "COLUMNS": "72", "NO_COLOR": "1"},
            capture_output=True,
            text=True,
        )
        assert res_narrow.returncode == 0
        assert "워커/모델" not in res_narrow.stdout
        assert "codex terra-med" not in res_narrow.stdout
    finally:
        proc.terminate()
        proc.wait()


def test_th_status_running_section_shows_eta_column(test_env: dict):
    """Running rows render ETA values while completed rows keep their old columns."""
    status_script = SCRIPTS_DIR / "th-status.sh"
    now = time.time()
    stamps = [
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 120)),
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 60)),
    ]

    t_speed = _create_task_dir(test_env["tmp_path"], "eta_speed")
    t_epoch = _create_task_dir(test_env["tmp_path"], "eta_epoch")
    t_none = _create_task_dir(test_env["tmp_path"], "eta_none")
    t_done = _create_task_dir(test_env["tmp_path"], "eta_done")
    (t_speed / "STATUS").write_text(
        f"{stamps[1]} 처리 10/100장 2 s/장\n", encoding="utf-8"
    )
    (t_epoch / "STATUS").write_text(
        f"{stamps[0]} epoch=2/20\n{stamps[1]} epoch=3/20\n", encoding="utf-8"
    )
    (t_none / "STATUS").write_text(f"{stamps[1]} 준비 중\n", encoding="utf-8")
    (t_done / "STATUS").write_text(f"{stamps[1]} DONE\n", encoding="utf-8")
    (t_done / "DONE").write_text("done\n", encoding="utf-8")

    proc = subprocess.Popen(["sleep", "30"], env=test_env["env"])
    try:
        for task_dir in (t_speed, t_epoch, t_none):
            (task_dir / "worker.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
        (test_env["watch_dir"] / "tasks.txt").write_text(
            "\n".join(map(str, (t_speed, t_epoch, t_none, t_done))) + "\n",
            encoding="utf-8",
        )

        for columns in (100, 72):
            res = subprocess.run(
                [str(status_script)],
                env={**test_env["env"], "COLUMNS": str(columns), "NO_COLOR": "1"},
                capture_output=True,
                text=True,
            )
            assert res.returncode == 0, res.stderr
            running_block, done_block = res.stdout.split(
                "✓ 최근 끝남 (24h)", maxsplit=1
            )
            assert "▶ 실행 중" in running_block
            assert "예정" in running_block
            assert "예정" not in done_block
            for task_name in ("eta_speed", "eta_epoch"):
                row = next(
                    line
                    for line in running_block.splitlines()
                    if task_name in line and "코디네이터" not in line
                )
                assert re.search(r"\b\d{2}:\d{2}\b", row)
            no_eta_row = next(
                line
                for line in running_block.splitlines()
                if "eta_none" in line and "코디네이터" not in line
            )
            assert re.search(r"방금\s+-\s+", no_eta_row)
    finally:
        proc.terminate()
        proc.wait()


def test_th_status_ignores_future_status_timestamp_for_eta(test_env: dict):
    task = _create_task_dir(test_env["tmp_path"], "eta_future")
    future = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + 3600))
    (task / "STATUS").write_text(f"{future} 처리 10/100장 2 s/장\n", encoding="utf-8")
    proc = subprocess.Popen(["sleep", "30"], env=test_env["env"])
    try:
        (task / "worker.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
        (test_env["watch_dir"] / "tasks.txt").write_text(f"{task}\n", encoding="utf-8")
        result = subprocess.run(
            [str(SCRIPTS_DIR / "th-status.sh")],
            env={**test_env["env"], "COLUMNS": "100", "NO_COLOR": "1"},
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        row = next(
            line
            for line in result.stdout.splitlines()
            if "eta_future" in line and "코디네이터" not in line
        )
        assert re.search(r"방금\s+-\s+", row)
    finally:
        proc.terminate()
        proc.wait()


def test_th_launch_rejects_codex_without_kind_and_does_not_invoke_cli(
    test_env: dict,
) -> None:
    """th-launch exits 4 and never runs fake codex when task.md has no kind: code."""
    task_dir = test_env["tmp_path"] / "task_missing_kind"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "task.md").write_text(
        "---\ntask_key: task_missing_kind\nfollow_up: normal\n---\n# Missing kind\nBody.\n",
        encoding="utf-8",
    )

    marker = test_env["tmp_path"] / "codex_ran.txt"
    codex_stub = test_env["bin_dir"] / "codex"
    codex_stub.write_text(
        f'#!/usr/bin/env bash\necho "ran" > "{marker}"\nsleep 1\n', encoding="utf-8"
    )
    codex_stub.chmod(codex_stub.stat().st_mode | stat.S_IEXEC)

    res = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task_dir), "codex", str(task_dir)],
        env=test_env["env"],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 4
    assert "kind: code" in res.stderr
    assert not marker.exists()
    assert not (task_dir / "worker.pid").exists()

    res_override = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task_dir), "codex", str(task_dir)],
        env={**test_env["env"], "TH_CODEX_REASON": "긴급 비코드 테스트"},
        capture_output=True,
        text=True,
    )
    assert res_override.returncode == 0, res_override.stderr
    work_log = (test_env["workspace"] / ".claude" / "work_log.md").read_text(
        encoding="utf-8"
    )
    assert " | override: TH_CODEX_REASON=긴급 비코드 테스트" in work_log


def test_jev_tier_launch_shell_advisory_only(test_env: dict):
    task = _create_task_dir(test_env["tmp_path"], "jev_launch")
    env = {**test_env["env"], "TEAM_HARNESS_JEV": "1", "TH_TEST_JEV_CHOICE": "SOL_HIGH"}
    # Exit immediately; the test observes the launcher, never a real model CLI.
    (test_env["bin_dir"] / "codex").write_text("#!/bin/sh\nexit 0\n")
    result = subprocess.run(
        [
            str(SCRIPTS_DIR / "th-launch.sh"),
            str(task),
            "codex",
            "gpt-6.1-terra",
            "medium",
            str(test_env["workspace"]),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "[jev] 등급 권고: SOL_HIGH (0.95)" in result.stdout
    entries = [
        json.loads(line)
        for line in (test_env["watch_dir"] / "jev_decisions.log")
        .read_text()
        .splitlines()
    ]
    assert entries[0]["path"] == "th-launch"
    usage = json.loads(
        (test_env["watch_dir"] / "usage.jsonl").read_text().splitlines()[-1]
    )
    assert usage["model"] == "gpt-6.1-terra"
    assert usage["effort"] == "medium"


def test_jev_watchd_failure_column_and_consumers(test_env: dict):
    task = _create_task_dir(test_env["tmp_path"], "jev_failed")
    owner = test_env["workspace"]
    subprocess.run(["git", "init", str(owner)], check=True, capture_output=True)
    (task / ".th_owner").write_text(str(owner))
    (task / "FAILED").write_text("bad brief")
    (test_env["watch_dir"] / "tasks.txt").write_text(str(task) + "\n")
    env = {
        **test_env["env"],
        "TEAM_HARNESS_JEV": "1",
        "TH_ONCE": "1",
        "TH_TEST_JEV_CHOICE": "BRIEF_ERROR",
    }
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-watchd.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    inbox = owner / ".claude/inbox.md"
    line = inbox.read_text().strip()
    assert line.endswith(" | jev: BRIEF_ERROR 0.95")
    assert len(line.split(" | ")) == 6
    (owner / ".claude/.inbox_cursor").write_text("0")
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-status.sh"), "--all"],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "jev_failed" in result.stdout
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-inbox-wait.sh"), "0"],
        cwd=owner,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0
    assert line in result.stdout


def test_jev_launch_disabled_has_no_audit(test_env: dict):
    task = _create_task_dir(test_env["tmp_path"], "jev_disabled")
    (test_env["bin_dir"] / "codex").write_text("#!/bin/sh\nexit 0\n")
    env = {**test_env["env"], "TEAM_HARNESS_JEV": "0"}
    result = subprocess.run(
        [
            str(SCRIPTS_DIR / "th-launch.sh"),
            str(task),
            "codex",
            "gpt-6.1-terra",
            "medium",
            str(test_env["workspace"]),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "[jev]" not in result.stdout
    assert not (test_env["watch_dir"] / "jev_decisions.log").exists()


def test_watchd_writes_session_route_for_event(test_env: dict) -> None:
    task = _create_task_dir(test_env["tmp_path"], "session_event")
    owner = test_env["workspace"]
    subprocess.run(["git", "init", str(owner)], check=True, capture_output=True)
    (task / ".th_owner").write_text(str(owner))
    (task / ".th_session").write_text("pane-A\n")
    (task / "FAILED").write_text("failure")
    (test_env["watch_dir"] / "tasks.txt").write_text(str(task) + "\n")
    env = {**test_env["env"], "TH_ONCE": "1", "TEAM_HARNESS_JEV": "0"}
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-watchd.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert (owner / ".claude" / "inbox.routes").read_text() == "0\tpane-A\n"
    assert "session_event" in (owner / ".claude" / "inbox.md").read_text()


def test_th_launch_drops_inherited_job_tag(test_env: dict) -> None:
    task = _create_task_dir(test_env["tmp_path"], "tag_worker")
    captured = test_env["tmp_path"] / "job_tag"
    stub = test_env["bin_dir"] / "codex"
    stub.write_text(f'#!/bin/sh\nprintf "%s" "${{TH_JOB_TASK-unset}}" > "{captured}"\n')
    test_env["env"]["TH_JOB_TASK"] = str(test_env["tmp_path"] / "parent")
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task)],
        env=test_env["env"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    deadline = time.time() + 3
    while not captured.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert captured.read_text() == "unset"


def test_retired_task_is_registered_again_on_launch(test_env: dict):
    task = _create_task_dir(test_env["tmp_path"], "retired_relaunch")
    for name in (
        "DONE",
        ".th_daemon.done",
        ".th_digest.done",
        "VERIFIED",
        ".th_daemon.auto_continue",
    ):
        (task / name).touch()
    old = time.time() - 90000
    for path in task.iterdir():
        os.utime(path, (old, old))
    subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; watch_task_signature "$2" > "$2/.th_daemon.settled"',
            "bash",
            str(SCRIPTS_DIR / "th-watch-lib.sh"),
            str(task),
        ],
        check=True,
    )
    os.utime(task / ".th_daemon.settled", (old, old))
    watch = test_env["watch_dir"]
    (watch / "tasks.txt").write_text(f"{task}\n")
    retire = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; watch_retire_settled "$2"',
            "bash",
            str(SCRIPTS_DIR / "th-watch-lib.sh"),
            str(watch),
        ],
        capture_output=True,
        text=True,
    )
    assert retire.returncode == 0, retire.stderr
    assert (watch / "tasks.txt").read_text() == ""
    result = subprocess.run(
        [
            str(SCRIPTS_DIR / "th-launch.sh"),
            str(task),
            "codex",
            "gpt-6.1-terra",
            "medium",
            str(task),
        ],
        env=test_env["env"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (watch / "tasks.txt").read_text().splitlines() == [str(task)]
    assert not (task / ".th_daemon.auto_continue").exists()


def test_launch_serializes_same_task_and_releases_lock(test_env: dict) -> None:
    task = _create_task_dir(test_env["tmp_path"], "dedupe")
    codex = test_env["bin_dir"] / "codex"
    codex.write_text("#!/usr/bin/env bash\nexec sleep 60\n")
    codex.chmod(0o755)
    cmd = [str(SCRIPTS_DIR / "th-launch.sh"), str(task)]
    first = subprocess.Popen(
        cmd, env=test_env["env"], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    second = subprocess.Popen(
        cmd,
        env={**test_env["env"], "TH_AUTO_CONTINUE": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    first.communicate(timeout=40)
    second.communicate(timeout=40)
    assert sorted([first.returncode, second.returncode]) == [0, 75]
    pid = int((task / "worker.pid").read_text())
    before = [(task / name).read_bytes() for name in ("worker.pid", "STATUS")]
    assert (
        sum(" LAUNCH " in line for line in (task / "STATUS").read_text().splitlines())
        == 1
    )
    result = subprocess.run(
        cmd, env=test_env["env"], capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 75 and result.stdout.strip() == "이미 실행 중"
    assert before == [(task / name).read_bytes() for name in ("worker.pid", "STATUS")]
    assert (
        subprocess.run(
            ["flock", "-n", str(task / ".th_launch.lock"), "true"]
        ).returncode
        == 0
    )
    with (task / "STATUS").open("a") as stream:
        stream.write(
            time.strftime("%Y-%m-%d %H:%M:%S") + " START step=collect replay=safe\n"
        )
    ledger = (test_env["watch_dir"] / "usage.jsonl").read_bytes()
    shell = 'source "$1"; callback() { echo "$*"; }; safe_step_auto_retry "$2" "$3" "$2/.th_daemon" callback "$4"'
    retry = subprocess.run(
        [
            "bash",
            "-c",
            shell,
            "_",
            str(SCRIPTS_DIR / "th-watch-lib.sh"),
            str(task),
            str(test_env["watch_dir"]),
            str(test_env["workspace"]),
        ],
        env=test_env["env"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert retry.returncode == 0 and not retry.stdout
    assert (test_env["watch_dir"] / "usage.jsonl").read_bytes() == ledger
    assert not (test_env["watch_dir"] / "auto_retries.tsv").exists()
    os.killpg(pid, signal.SIGTERM)
    dead_restart = subprocess.run(
        cmd, env=test_env["env"], capture_output=True, text=True, timeout=40
    )
    assert dead_restart.returncode == 0, dead_restart.stderr
    os.killpg(int((task / "worker.pid").read_text()), signal.SIGTERM)
    # A changed start token represents a reused PID and must not block a launch.
    (task / "worker.pid.start").write_text(
        json.dumps({"pid": os.getpid(), "start": "old"})
    )
    (task / "worker.pid").write_text(str(os.getpid()))
    again = subprocess.run(
        cmd, env=test_env["env"], capture_output=True, text=True, timeout=40
    )
    assert again.returncode == 0, again.stderr


def test_global_symlink_entrypoints_resolve_canonical_source(tmp_path: Path):
    for name in ("th-verify.sh", "th-crosscheck.sh", "th-adopt.sh"):
        link = tmp_path / name
        link.symlink_to(SCRIPTS_DIR / name)
        result = subprocess.run([str(link), "--help"], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    library = tmp_path / "th-watch-lib.sh"
    library.symlink_to(SCRIPTS_DIR / library.name)
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; th_python -c "print(42)"', "bash", str(library)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "42"


@pytest.mark.parametrize("stage", ["preflight", "launch_check", "final_reserve"])
def test_shared_admission_rejection_preserves_task_state(test_env: dict, stage: str):
    """An SDK-only slot is visible before shell context/attempt/result mutation."""
    from team_harness import resource_slots
    from team_harness.worker_context import registry_path_for_workspace

    task = _create_task_dir(test_env["tmp_path"], "rejected_admission")
    env = dict(test_env["env"], TH_MAX_PARALLEL="1", HOME=str(test_env["tmp_path"]))
    if stage == "preflight":
        env["TH_PREFLIGHT_ONLY"] = "1"
    prior_files = {
        "DONE": "old done",
        "FAILED": "old failure",
        "VERIFIED": "old verification",
        "job.pid": "987654321",
        "STATUS": "old status",
        ".th_digest.done": "old digest",
        ".th_launch_env": "old overrides",
    }
    for name, content in prior_files.items():
        (task / name).write_text(content)
    registry = registry_path_for_workspace(test_env["workspace"])
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps({"schema_version": 1, "sessions": []}))
    before_registry = registry.read_bytes()
    usage = test_env["watch_dir"] / "usage.jsonl"
    usage.write_text("old usage\n")
    launcher = SCRIPTS_DIR / "th-launch.sh"
    if stage == "final_reserve":
        # Simulate capacity changing after the read-only check but before reserve.
        # Keep both the policy check and final admission implementation real.
        harness = test_env["tmp_path"] / "race-harness"
        script_dir = harness / "scripts"
        script_dir.mkdir(parents=True)
        (harness / "src").symlink_to(REPO_ROOT / "src", target_is_directory=True)
        (harness / ".venv").symlink_to(REPO_ROOT / ".venv", target_is_directory=True)
        launcher = script_dir / "th-launch.sh"
        launcher.write_text((SCRIPTS_DIR / "th-launch.sh").read_text())
        launcher.chmod(0o755)
        (script_dir / "th-launch-identity.py").symlink_to(
            SCRIPTS_DIR / "th-launch-identity.py"
        )
        (script_dir / "th-watch-lib.sh").write_text(
            (SCRIPTS_DIR / "th-watch-lib.sh").read_text()
            + "\nth_python() {\n"
            + "  if [[ $1 == -m && $2 == team_harness.resource_slots && $3 == reserve ]]; then\n"
            + f'    TH_MAX_PARALLEL=0 "{REPO_ROOT}/.venv/bin/python" "$@"\n'
            + f'  else "{REPO_ROOT}/.venv/bin/python" "$@"; fi\n'
            + "}\n"
        )
        env["TEAM_HARNESS_JEV"] = "0"
    else:
        resource_slots.reserve(
            test_env["tmp_path"] / "sdk_only", "codex", directory=test_env["watch_dir"]
        )
    result = subprocess.run(
        [str(launcher), str(task)], env=env, capture_output=True, text=True, timeout=15
    )
    assert result.returncode == 4, result.stdout + result.stderr
    assert "상한" in result.stderr
    assert registry.read_bytes() == before_registry
    assert usage.read_text() == "old usage\n"
    assert {name: (task / name).read_text() for name in prior_files} == prior_files
    assert not (task / "worker.pid").exists()


def test_context_preparation_failure_releases_shared_slot(test_env: dict):
    task = _create_task_dir(test_env["tmp_path"], "unavailable_worker")
    env = dict(test_env["env"], TH_FAIL_LAUNCH="1", HOME=str(test_env["tmp_path"]))
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task)],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "worker launch failed" in result.stderr
    assert json.loads((test_env["watch_dir"] / "admission.json").read_text()) == {}
    assert not (test_env["watch_dir"] / "usage.jsonl").exists()


def test_pre_spawn_failure_rolls_back_pending_context(test_env: dict):
    """Failure after register_active cannot permanently lock the task key."""
    from team_harness.worker_context import registry_path_for_workspace

    task = _create_task_dir(test_env["tmp_path"], "pending_rollback")
    env = dict(test_env["env"], HOME=str(test_env["tmp_path"]))
    # journal_append runs after pending registration but before starting a worker.
    # A file in place of its parent causes a real preparation failure.
    (test_env["workspace"] / ".claude").write_text("blocked directory")
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task)],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    registry = registry_path_for_workspace(test_env["workspace"])
    assert json.loads(registry.read_text())["sessions"] == []
    assert json.loads((test_env["watch_dir"] / "admission.json").read_text()) == {}
    assert not (task / "worker.pid").exists()


def test_registration_conflict_does_not_roll_back_another_pending_launch(
    test_env: dict,
):
    """A competing register between dispatch and registration retains ownership."""
    from team_harness.worker_context import registry_path_for_workspace

    task = _create_task_dir(test_env["tmp_path"], "pending_conflict")
    hook = test_env["tmp_path"] / "conflict-hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(
        "from team_harness.worker_context import WorkerContextRegistry\n"
        "original = WorkerContextRegistry.register_active\n"
        "def conflict(self, record):\n"
        "    if record.get('pending_launch'):\n"
        "        original(self, record)  # competing launch won the registration\n"
        "    return original(self, record)\n"
        "WorkerContextRegistry.register_active = conflict\n"
    )
    isolated = test_env["tmp_path"] / "harness-copy"
    shutil.copytree(REPO_ROOT / "scripts", isolated / "scripts")
    shutil.copytree(REPO_ROOT / "src/team_harness", isolated / "src/team_harness")
    (isolated / ".venv").symlink_to(REPO_ROOT / ".venv", target_is_directory=True)
    with (isolated / "src/team_harness/worker_context.py").open("a") as out:
        out.write("\n" + (hook / "sitecustomize.py").read_text())
    env = dict(
        test_env["env"],
        HOME=str(test_env["tmp_path"]),
        PYTHONPATH=str(hook) + os.pathsep + str(REPO_ROOT / "src"),
    )
    result = subprocess.run(
        [str(isolated / "scripts/th-launch.sh"), str(task)],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "worker context conflict" in result.stderr
    sessions = json.loads(
        registry_path_for_workspace(test_env["workspace"]).read_text()
    )["sessions"]
    assert len(sessions) == 1
    assert sessions[0]["pending_launch"] is True
    assert json.loads((test_env["watch_dir"] / "admission.json").read_text()) == {}


def test_user_stopped_launch_requires_direct_launch(test_env: dict):
    task = _create_task_dir(test_env["tmp_path"], "user_stopped_launch")
    (task / "STOPPED_BY_USER").write_text("user stop\n")
    args = [str(SCRIPTS_DIR / "th-launch.sh"), str(task), str(task)]
    automatic = subprocess.run(
        args,
        env={**test_env["env"], "TH_ROLLOVER": "1"},
        capture_output=True,
        text=True,
    )
    assert automatic.returncode != 0
    assert (task / "STOPPED_BY_USER").exists()
    direct = subprocess.run(args, env=test_env["env"], capture_output=True, text=True)
    assert direct.returncode == 0, direct.stderr
    assert not (task / "STOPPED_BY_USER").exists()
    assert "사용자 직접 재실행" in (task / "STATUS").read_text()


def test_agy_default_model_is_shared_with_launch(test_env: dict):
    from team_harness.agent_models import AGY_DEFAULT_MODEL

    task_dir = _create_task_dir(test_env["tmp_path"], "agy_default")
    captured = test_env["tmp_path"] / "agy-args.txt"
    stub = test_env["bin_dir"] / "agy"
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{captured}"\n')
    stub.chmod(0o755)
    env = {**test_env["env"]}
    env.pop("TH_AGY_MODEL", None)
    result = subprocess.run(
        [str(SCRIPTS_DIR / "th-launch.sh"), str(task_dir), "agy"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    args = captured.read_text().splitlines()
    assert args[args.index("--model") + 1] == AGY_DEFAULT_MODEL


def test_obsolete_agy_model_absent_from_production_code():
    root = SCRIPTS_DIR.parent
    paths = (
        subprocess.check_output(["git", "ls-files", "-z"], cwd=root)
        .decode()
        .split("\0")
    )
    obsolete = "Gemini " + "3.8"
    for name in paths:
        path = root / name
        if not name or name.startswith(("src/tests/", "docs/", "design/", "_outputs/")):
            continue
        if path.suffix in {".md", ".rst", ".txt"} or not path.is_file():
            continue
        assert obsolete not in path.read_bytes().decode("utf-8", errors="ignore"), name


@pytest.mark.parametrize(
    ("model", "override", "fail_lookup", "expected", "rc"),
    [
        ("explicit-model", "override-model", True, "explicit-model", 0),
        ("explicit-model", None, True, "explicit-model", 0),
        ("default", "override-model", True, "override-model", 0),
        ("default", None, False, None, 0),
        ("default", None, True, None, 2),
    ],
)
def test_agy_model_lazy_lookup(
    test_env: dict,
    model: str,
    override: str | None,
    fail_lookup: bool,
    expected: str | None,
    rc: int,
) -> None:
    from team_harness.agent_models import AGY_DEFAULT_MODEL

    root = test_env["tmp_path"] / "isolated"
    shutil.copytree(SCRIPTS_DIR, root / "scripts")
    (root / "src").symlink_to(REPO_ROOT / "src", target_is_directory=True)
    (root / ".venv").symlink_to(REPO_ROOT / ".venv", target_is_directory=True)
    lib = root / "scripts/th-watch-lib.sh"
    source = lib.read_text()
    source = source.replace(
        "  local repo\n",
        "  if [[ ${FAIL_MODEL_LOOKUP:-0} == 1 && $1 == -c && $2 == *AGY_DEFAULT_MODEL* ]]; then echo simulated-lookup-failure >&2; return 17; fi\n  local repo\n",
        1,
    )
    lib.write_text(source)
    task = _create_task_dir(test_env["tmp_path"], "lazy_model")
    captured = test_env["tmp_path"] / "agy-args.txt"
    stub = test_env["bin_dir"] / "agy"
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{captured}"\n')
    stub.chmod(0o755)
    env = {
        **test_env["env"],
        "FAIL_MODEL_LOOKUP": str(int(fail_lookup)),
        "HOME": str(test_env["tmp_path"]),
    }
    env.pop("TH_AGY_MODEL", None)
    if override is not None:
        env["TH_AGY_MODEL"] = override
    result = subprocess.run(
        [
            str(root / "scripts/th-launch.sh"),
            str(task),
            "agy",
            model,
            "none",
            str(task),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == rc, result.stdout + result.stderr
    if rc:
        assert "agy 기본 모델 조회 실패:" in result.stderr
        assert "simulated-lookup-failure" in result.stderr
        assert not captured.exists()
    else:
        args = captured.read_text().splitlines()
        assert args[args.index("--model") + 1] == (expected or AGY_DEFAULT_MODEL)
