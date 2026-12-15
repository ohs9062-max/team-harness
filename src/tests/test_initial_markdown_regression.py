import os
from pathlib import Path
import subprocess
import time

from team_harness.worker_digest import check_script
from team_harness.worker_digest import record_initial_markdown


def test_existing_markdown_is_exempt_and_cache_tracks_new_files(tmp_path: Path) -> None:
    repo, task = tmp_path / "repo", tmp_path / "task"
    repo.mkdir()
    task.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "기존 file.md").write_text("user")
    (repo / "input").write_text("stable")
    (task / ".th_worktree").write_text(str(repo))
    (task / "verify.sh").write_text("exit 0\n")
    (task / "verify_inputs.json").write_text('["input"]')
    record_initial_markdown(task, repo)
    assert check_script(task)["verdict"] == "PASS"
    (repo / "새 file.md").write_text("worker")
    assert check_script(task)["verdict"] == "FAIL"
    record_initial_markdown(task, repo)
    assert check_script(task)["verdict"] == "FAIL"
    (task / ".th_initial_markdown.json").write_text("broken")
    assert check_script(task)["verdict"] == "FAIL"


def test_direct_verify_without_launch_fails(tmp_path: Path) -> None:
    repo, task = tmp_path / "repo", tmp_path / "task"
    repo.mkdir()
    task.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "existing.md").touch()
    (task / ".th_worktree").write_text(str(repo))
    (task / "verify.sh").write_text("exit 0\n")
    script = Path(__file__).resolve().parents[2] / "scripts/th-verify.sh"
    result = subprocess.run([str(script), str(task)], capture_output=True, text=True)
    print("th-verify.sh:", result.returncode, result.stdout)
    assert result.returncode == 1
    assert "새 마크다운" in result.stdout


def test_launch_and_relaunch_preserve_original_snapshot(tmp_path: Path) -> None:
    task, repo, fake = (tmp_path / name for name in ("task", "repo", "bin"))
    for path in (task, repo, fake):
        path.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "기존 file.md").touch()
    (task / "task.md").write_text(
        "---\nkind: code\ntask_key: initial_test\n---\n## 검수\n```bash\nexit 0\n```\n"
    )
    (task / "verify.sh").write_text("exit 0\n")
    (tmp_path / "suffix.md").write_text("test")
    executable = fake / "codex"
    executable.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" > "$TH_WORKER_OUTPUT_DIR/args.txt"\necho done > "$TH_WORKER_OUTPUT_DIR/DONE"\n'
    )
    executable.chmod(0o755)
    env = os.environ | {
        "HOME": str(tmp_path),
        "TH_WATCH_DIR": str(tmp_path / "watch"),
        "TH_NO_DAEMON": "1",
        "TH_WORKSPACE": str(repo),
        "TH_WORKER_SUFFIX": str(tmp_path / "suffix.md"),
        "TH_CODEX_5H_BUDGET": "1000000",
        "TH_CODEX_SESSIONS_DIR": str(tmp_path / "sessions"),
        "TH_DIGEST_COMMAND": "/bin/true",
        "TH_AUTO_RECALL": "0",
        "TEAM_HARNESS_JEV": "0",
        "TH_BRIEF_OK": "test",
        "PATH": f"{fake}:{os.environ['PATH']}",
    }
    for key in (
        "TH_ROLE",
        "TH_EXEC_ID",
        "TH_EXEC_EVENT_ID",
        "TH_WORKER_OUTPUT_DIR",
        "TH_JOB_TASK",
    ):
        env.pop(key, None)
    script = Path(__file__).resolve().parents[2] / "scripts/th-launch.sh"
    args = [str(script), str(task), "codex", str(repo)]
    first = subprocess.run(
        args, cwd=repo, env=env, capture_output=True, text=True, timeout=30
    )
    assert first.returncode == 0, first.stderr
    deadline = time.monotonic() + 10
    while not (task / "DONE").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (task / "DONE").exists()
    arguments = (task / "args.txt").read_text()
    print("fake Codex arguments:", arguments)
    assert "model_auto_compact_token_limit=60000" in arguments
    assert "tool_output_token_limit=10000" in arguments
    (repo / "새 file.md").touch()
    assert check_script(task)["verdict"] == "FAIL"
    deadline = time.monotonic() + 10
    while True:
        second = subprocess.run(
            args, cwd=repo, env=env, capture_output=True, text=True, timeout=30
        )
        if second.returncode != 75 or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    assert second.returncode == 0, second.stderr
    assert check_script(task)["verdict"] == "FAIL"
