import os
from pathlib import Path
import subprocess

import pytest

HOOK = Path(__file__).resolve().parents[2] / "scripts" / "journal-hook.sh"


@pytest.fixture
def repositories(tmp_path: Path):
    main = tmp_path / "main"
    main.mkdir()
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(main),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        ],
        check=True,
    )
    worktree = tmp_path / "worktree"
    subprocess.run(
        ["git", "-C", str(main), "worktree", "add", "-q", "-b", "test", str(worktree)],
        check=True,
    )
    return main, worktree


def run_hook(tmp_path: Path, workspace: Path, *args: str, role: str = ""):
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "TH_WATCH_DIR": str(tmp_path / "watch"),
        "CLAUDE_PROJECT_DIR": str(workspace),
        "TH_ROLE": role,
        "TH_INBOX_OWNER": "",
    }
    return subprocess.run(
        ["bash", str(HOOK), *args], env=env, text=True, capture_output=True, check=True
    ).stdout


def write_status(workspace: Path, content: str):
    status = workspace / ".claude" / "current_status.md"
    status.parent.mkdir(parents=True, exist_ok=True)
    status.write_text(content, encoding="utf-8")
    return status


@pytest.mark.parametrize(
    "arg", [(), ("compact",), ("resume",), ("clear",), ("startup",)]
)
def test_linked_worktree_falls_back_to_owner(
    tmp_path: Path, repositories: tuple[Path, Path], arg: tuple[str, ...]
):
    main, worktree = repositories
    status = write_status(main, "owner status\n")
    assert run_hook(tmp_path, worktree, *arg).startswith(
        f"## current_status ({status})\nowner status\n"
    )


def test_worktree_status_takes_precedence(
    tmp_path: Path, repositories: tuple[Path, Path]
):
    main, worktree = repositories
    write_status(main, "owner status\n")
    status = write_status(worktree, "local status\n")
    output = run_hook(tmp_path, worktree, "compact")
    assert output.startswith(f"## current_status ({status})\nlocal status\n")
    assert "owner status" not in output


def test_normal_repository_and_worker(tmp_path: Path, repositories: tuple[Path, Path]):
    main, worktree = repositories
    status = write_status(main, "normal status\n")
    assert run_hook(tmp_path, main, "compact").startswith(
        f"## current_status ({status})\nnormal status\n"
    )
    assert run_hook(tmp_path, worktree, role="worker") == ""
    assert "normal status" not in run_hook(tmp_path, worktree, "prompt")
