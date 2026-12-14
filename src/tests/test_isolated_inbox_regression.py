import os
from pathlib import Path
import pwd
import subprocess
import tempfile
import time
from types import SimpleNamespace

import pytest

from team_harness.observation_events import _append


def test_isolated_watch_preserves_notification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = tmp_path / "account"
    main, linked = account / "project", tmp_path / "linked"
    account.mkdir()
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(main),
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@t",
            "commit",
            "--allow-empty",
            "-qm",
            "init",
        ],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(main), "worktree", "add", "-qb", "linked", str(linked)],
        check=True,
    )
    (main / ".claude").mkdir()
    watch = tmp_path / "watch"
    monkeypatch.setenv("HOME", str(tmp_path / "isolated-home"))
    monkeypatch.setenv("TH_WATCH_DIR", str(watch))
    monkeypatch.delenv("TH_INBOX_OWNER", raising=False)
    monkeypatch.setattr(pwd, "getpwuid", lambda _: SimpleNamespace(pw_dir=str(account)))
    _append(str(linked), "session", "isolated notification")
    assert not (main / ".claude/inbox.md").exists()
    assert (
        "isolated notification"
        in (watch / "isolated-inbox/.claude/inbox.md").read_text()
    )
    monkeypatch.setenv("TH_WATCH_DIR", str(account / ".team-harness/watch"))
    _append(str(linked), "session", "normal notification")
    assert "normal notification" in (main / ".claude/inbox.md").read_text()


def test_direct_job_from_linked_worktree(tmp_path: Path) -> None:
    account = Path(pwd.getpwuid(os.getuid()).pw_dir)
    with tempfile.TemporaryDirectory(prefix="th-isolated-test-", dir=account) as root:
        root = Path(root)
        main, linked = root / "main", root / "linked"
        subprocess.run(["git", "init", "-q", str(main)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(main),
                "-c",
                "user.name=T",
                "-c",
                "user.email=t@t",
                "commit",
                "--allow-empty",
                "-qm",
                "init",
            ],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(main), "worktree", "add", "-qb", "linked", str(linked)],
            check=True,
        )
        (main / ".claude").mkdir()
        task = linked / "task"
        task.mkdir()
        home, watch = tmp_path / "home", tmp_path / "watch"
        home.mkdir()
        env = os.environ | {
            "HOME": str(home),
            "TH_WATCH_DIR": str(watch),
            "TH_SESSION_KEY": "test-session",
            "CLAUDECODE": "1",
            "TH_NO_DAEMON": "1",
        }
        for key in ("TH_ROLE", "TH_INBOX_OWNER", "TH_EXEC_ID", "TH_EXEC_EVENT_ID"):
            env.pop(key, None)
        script = Path(__file__).resolve().parents[2] / "scripts/th-job-start.sh"
        result = subprocess.run(
            [str(script), str(task), "--", "bash", "-c", "sleep 0.3; exit 7"],
            cwd=task,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        print("th-job-start.sh:", result.returncode, result.stdout.strip())
        assert result.returncode == 0, result.stderr
        inbox = watch / "isolated-inbox/.claude/inbox.md"
        deadline = time.monotonic() + 15
        while not inbox.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert inbox.exists(), (task / "logs/job.log").read_text()
        print("isolated inbox:", inbox.read_text().strip())
        assert "exit_code=7" in inbox.read_text()
        assert not (main / ".claude/inbox.md").exists()


def test_explicit_owner_bypasses_isolated_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = tmp_path / "account"
    owner = account / "project"
    (owner / ".claude").mkdir(parents=True)
    watch = tmp_path / "watch"
    monkeypatch.setenv("HOME", str(tmp_path / "isolated-home"))
    monkeypatch.setenv("TH_WATCH_DIR", str(watch))
    monkeypatch.setenv("TH_INBOX_OWNER", str(owner))
    monkeypatch.setattr(pwd, "getpwuid", lambda _: SimpleNamespace(pw_dir=str(account)))
    _append(str(tmp_path), "session", "explicit notification")
    assert "explicit notification" in (owner / ".claude/inbox.md").read_text()
    assert not (watch / "isolated-inbox/.claude/inbox.md").exists()
