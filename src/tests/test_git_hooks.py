"""Git hook deployment and direct invocation regression tests."""

import json
import os
from pathlib import Path
import subprocess

import pytest

from team_harness.deployment import git_hook_status
from team_harness.deployment import install_git_hooks

ROOT = Path(__file__).resolve().parents[2]


def test_existing_hooks_path_is_preserved(tmp_path: Path) -> None:
    config = tmp_path / ".gitconfig"
    config.write_text("[core]\n\thooksPath = /other/hooks\n")
    assert (
        install_git_hooks(ROOT, tmp_path)
        == "blocked: existing core.hooksPath=/other/hooks"
    )
    assert "/other/hooks" in config.read_text()
    assert git_hook_status(tmp_path).startswith("blocked:")


def test_git_hooks_chain_and_events(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    remote = tmp_path / "remote.git"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TH_")}
    env.update(
        HOME=str(home),
        GIT_CONFIG_GLOBAL=str(home / ".gitconfig"),
        TH_WATCH_DIR=str(tmp_path / "watch"),
        TH_NO_DAEMON="1",
        TH_NO_MAINTENANCE="1",
    )

    def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=check,
        )

    assert install_git_hooks(ROOT, home) == "installed"
    git("init", "-q")
    git("init", "--bare", "-q", str(remote))
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (repo / "base").write_text("a")
    git("add", "base")
    git("commit", "-qm", "base")
    branch = git("branch", "--show-current").stdout.strip()
    git("checkout", "-qb", "feature")
    (repo / "feature").write_text("b")
    git("add", "feature")
    git("commit", "-qm", "feature")
    git("checkout", "-q", branch)
    git("merge", "--no-ff", "-qm", "merge", "feature")
    git("push", str(remote), branch)
    rows = [
        json.loads(line)
        for line in (tmp_path / "watch/exec_pipeline.jsonl").read_text().splitlines()
    ]
    pre = {
        row["event"]["event_id"]
        for row in rows
        if row["phase"] == "pre" and row["event"]["route"] == "git_hook"
    }
    post = [
        row
        for row in rows
        if row["phase"] == "post" and row["event"]["route"] == "git_hook"
    ]
    assert len(pre) == 2
    assert len(post) == 1 and post[0]["event"]["exit_code"] == 0
    hook = repo / ".git/hooks/pre-push"
    hook.write_text('#!/bin/sh\ncat > "$HOME/refs"\nexit 1\n')
    hook.chmod(0o755)
    (repo / "base").write_text("changed")
    git("add", "base")
    git("commit", "-qm", "next")
    assert git("push", str(remote), branch, check=False).returncode == 1
    assert (home / "refs").read_text().startswith("refs/heads/")


def test_standard_hooks_are_chained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    assert install_git_hooks(ROOT, home) == "installed"

    def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args], cwd=repo, text=True, capture_output=True, check=check
        )

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    hooks = repo / ".git/hooks"
    pre = hooks / "pre-commit"
    pre.write_text("#!/bin/sh\nexit 1\n")
    pre.chmod(0o755)
    assert git("commit", "--allow-empty", "-m", "blocked", check=False).returncode != 0
    pre.unlink()
    message = hooks / "commit-msg"
    message.write_text('#!/bin/sh\ncat "$1" > "$HOME/message"\n')
    message.chmod(0o755)
    git("commit", "--allow-empty", "-m", "test message")
    assert "test message" in (home / "message").read_text()
    checkout = hooks / "post-checkout"
    checkout.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$HOME/checkout"\n')
    checkout.chmod(0o755)
    head = git("rev-parse", "HEAD").stdout.strip()
    git("checkout", "-qb", "new-branch")
    assert (home / "checkout").read_text().splitlines() == [head, head, "1"]
