from __future__ import annotations

import argparse
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import json
import os
from pathlib import Path
import subprocess
from typing import Any

import pytest

from team_harness import crosscheck as cc
from team_harness import worker_digest as wd


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "tracked").write_text("original")
    subprocess.run(["git", "-C", str(tmp_path), "add", "tracked"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
        ],
        check=True,
    )
    return tmp_path


def test_git_state_ignores_untracked_changes(git_repo: Path) -> None:
    (git_repo / "operation").write_text("before")
    before = cc.git_state(str(git_repo))
    (git_repo / "operation").write_text("after")
    assert cc.git_state(str(git_repo)) == before


def test_git_state_detects_tracked_changes(git_repo: Path) -> None:
    before = cc.git_state(str(git_repo))
    (git_repo / "tracked").write_text("changed")
    assert cc.git_state(str(git_repo)) != before


def test_adopt_snapshot_records_fifo(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "verify_retry.fifo")
    assert cc.adopt_snapshot(tmp_path, tmp_path) == {
        "verify_retry.fifo": "special:fifo"
    }


def test_adopt_snapshot_task_logs_and_nested_evidence(tmp_path: Path) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    for path in (
        tmp_path / "verify_output.log",
        tmp_path / "custom.pid",
        tmp_path / ".th_custom",
        tmp_path / "exec_failure_evidence.json",
    ):
        path.write_text("bookkeeping")
    (nested / ".th_exec_event").write_text('{"event_id":"fixture"}')
    (nested / "normal.log").write_text("evidence")
    (tmp_path / "REPORT.md").write_text("evidence")
    assert set(cc.adopt_snapshot(tmp_path, tmp_path)) == {
        "REPORT.md",
        "nested/normal.log",
    }


def test_adopt_snapshot_ignores_nested_worktree_bookkeeping(git_repo: Path) -> None:
    before = cc.adopt_snapshot(git_repo, git_repo)
    nested = git_repo / "nested"
    nested.mkdir()
    (nested / "STATUS").write_text("progress")
    (nested / "WORKLOG.md").write_text("work")
    assert cc.adopt_snapshot(git_repo, git_repo) == before
    (git_repo / "tracked").write_text("changed")
    after = cc.adopt_snapshot(git_repo, git_repo)
    assert [key for key in after if before.get(key) != after[key]] == ["tracked"]


def test_adopt_snapshot_keeps_nested_bookkeeping_outside_worktree(
    tmp_path: Path,
) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "STATUS").write_text("evidence")
    assert "nested/STATUS" in cc.adopt_snapshot(tmp_path, tmp_path)


@pytest.mark.parametrize("replacement", ["symlink", "fifo"])
def test_adopt_snapshot_handles_replacement_after_lstat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    target = tmp_path / "target"
    target.write_text("original")
    original_lstat = os.lstat
    calls = 0

    def replace_after_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        nonlocal calls
        result = original_lstat(path, *args, **kwargs)
        if Path(path) == target:
            calls += 1
            if calls == 1:
                target.unlink()
                if replacement == "symlink":
                    target.symlink_to("/dev/null")
                else:
                    os.mkfifo(target)
        return result

    monkeypatch.setattr(os, "lstat", replace_after_lstat)
    expected = "symlink:/dev/null" if replacement == "symlink" else "special:fifo"
    assert cc.adopt_snapshot(tmp_path, tmp_path) == {"target": expected}


@pytest.fixture
def sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, argparse.Namespace]:
    claim = tmp_path / "claim"
    criteria = tmp_path / "criteria"
    evidence = tmp_path / "evidence"
    source = tmp_path / "source"
    claim.write_text("A claim")
    criteria.write_text("Correct according to the evidence")
    evidence.write_text("evidence")
    source.write_text("complete source")
    monkeypatch.setattr(
        cc.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "", ""),
    )
    args = argparse.Namespace(
        folder=str(tmp_path / "check"),
        claim=str(claim),
        criteria=str(criteria),
        evidence=[str(evidence)],
        source=[str(source)],
        repo=None,
        force=False,
    )
    assert cc.start(args) == 0
    return tmp_path / "check", args


def finish(folder: Path, name: str, verdict: str) -> None:
    own = folder / name
    (own / "DONE").write_text("done")
    (own / "VERDICT.md").write_text(f"반례와 확인 사항\nVERDICT: {verdict}\n")


@pytest.mark.parametrize(
    "left", ["PASS", "FAIL", "INSUFFICIENT_EVIDENCE", "UNAVAILABLE"]
)
@pytest.mark.parametrize(
    "right", ["PASS", "FAIL", "INSUFFICIENT_EVIDENCE", "UNAVAILABLE"]
)
def test_all_verdicts(
    sample: tuple[Path, argparse.Namespace], left: str, right: str
) -> None:
    folder, _ = sample
    finish(folder, "sol", left)
    finish(folder, "argon", right)
    rc, results, _ = cc.verdict(folder)
    assert rc == (0 if left == right == "PASS" else 1)
    assert results["sol"][0] == left
    assert results["argon"][0] == right


def test_duplicate_force_and_independent_brief(
    sample: tuple[Path, argparse.Namespace],
) -> None:
    folder, args = sample
    sol = (folder / "sol/task.md").read_text()
    argon = (folder / "argon/task.md").read_text()
    assert sol.replace("sol", "argon") == argon
    assert "A claim" in sol and "Argon" not in sol and "코디네이터의 추론" not in sol
    args.folder = str(folder.parent / "second")
    with pytest.raises(ValueError, match="기존 검증"):
        cc.start(args)
    args.force = True
    assert cc.start(args) == 0


def test_pending_and_failures(
    sample: tuple[Path, argparse.Namespace], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, _ = sample
    monkeypatch.setattr(cc, "alive", lambda path: True)
    assert cc.verdict(folder)[0] == 3
    (folder / "sol/LAUNCH_FAILED").write_text("failed")
    finish(folder, "argon", "PASS")
    assert cc.verdict(folder)[1]["sol"][0] == "UNAVAILABLE"
    monkeypatch.setattr(cc, "alive", lambda path: False)
    (folder / "sol/LAUNCH_FAILED").unlink()
    assert cc.verdict(folder)[1]["sol"][0] == "UNAVAILABLE"
    finish(folder, "sol", "PASS")
    (folder / "sol/VERDICT.md").write_text("VERDICT: PASS\nextra\n")
    assert cc.verdict(folder)[1]["sol"][0] == "UNAVAILABLE"
    monkeypatch.setenv("TH_CROSSCHECK_TIMEOUT_MIN", "0")
    assert all(x[0] == "UNAVAILABLE" for x in cc.verdict(folder)[1].values())


@pytest.mark.parametrize(
    ("completion_minutes", "expected_rc", "expected_result"),
    [(5, 0, "PASS"), (20, 1, "UNAVAILABLE"), (None, 1, "UNAVAILABLE")],
)
def test_adopt_timeout_uses_completion_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    completion_minutes: int | None,
    expected_rc: int,
    expected_result: str,
) -> None:
    started = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(cc, "now", lambda: started + timedelta(minutes=20))
    monkeypatch.setattr(cc, "alive", lambda path: True)
    (tmp_path / "evidence.sha256").write_text("")
    own = tmp_path / "sol"
    own.mkdir()
    if completion_minutes is not None:
        (own / "DONE").write_text("done")
        timestamp = (started + timedelta(minutes=completion_minutes)).timestamp()
        os.utime(own / "DONE", (timestamp, timestamp))
        (own / "VERDICT.md").write_text("반례: 없음\nVERDICT: PASS\n")
        os.utime(own / "VERDICT.md", (timestamp, timestamp))
    data = {
        "mode": "adopt",
        "started": started.isoformat(),
        "names": ["sol"],
        "models": {"sol": "test"},
        "claim": "test",
        "repo": None,
        "evidence": [],
        "source": [],
        "evidence_manifest_hash": cc.digest(tmp_path / "evidence.sha256"),
    }
    (tmp_path / "crosscheck.json").write_text(json.dumps(data))
    rc, results, _ = cc.verdict(tmp_path)
    assert rc == expected_rc
    assert results["sol"][0] == expected_result
    if expected_result == "UNAVAILABLE":
        assert "시간 초과" in results["sol"][1]


@pytest.mark.parametrize(
    ("verdict_minutes", "expected_rc", "expected_result"),
    [(20, 1, "UNAVAILABLE"), (3, 0, "PASS")],
)
def test_adopt_timeout_accounts_for_verdict_mtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    verdict_minutes: int,
    expected_rc: int,
    expected_result: str,
) -> None:
    started = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(cc, "now", lambda: started + timedelta(minutes=25))
    (tmp_path / "evidence.sha256").write_text("")
    own = tmp_path / "sol"
    own.mkdir()
    (own / "DONE").write_text("done")
    (own / "VERDICT.md").write_text("반례: 없음\nVERDICT: PASS\n")
    for path, minutes in ((own / "DONE", 5), (own / "VERDICT.md", verdict_minutes)):
        timestamp = (started + timedelta(minutes=minutes)).timestamp()
        os.utime(path, (timestamp, timestamp))
    data = {
        "mode": "adopt",
        "started": started.isoformat(),
        "names": ["sol"],
        "models": {"sol": "test"},
        "claim": "test",
        "repo": None,
        "evidence": [],
        "source": [],
        "evidence_manifest_hash": cc.digest(tmp_path / "evidence.sha256"),
    }
    (tmp_path / "crosscheck.json").write_text(json.dumps(data))
    rc, results, _ = cc.verdict(tmp_path)
    assert (rc, results["sol"][0]) == (expected_rc, expected_result)
    if expected_rc:
        assert "시간 초과" in results["sol"][1]


def test_tamper_and_override(sample: tuple[Path, argparse.Namespace]) -> None:
    folder, _ = sample
    for name in cc.NAMES:
        finish(folder, name, "PASS")
    assert cc.verdict(folder)[0] == 0
    (folder / "sol/evidence/000-evidence").write_text("changed")
    assert cc.verdict(folder)[1]["sol"][0] == "UNAVAILABLE"
    args = argparse.Namespace(
        folder=str(folder),
        adopt=True,
        reject=False,
        reason="test",
        override_reason=None,
    )
    with pytest.raises(ValueError, match="override-reason"):
        cc.decide(args)
    args.override_reason = "justified"
    assert cc.decide(args) == 0
    assert "결정: 채택" in (folder / "CROSSCHECK.md").read_text()


def test_repo_change_invalidates_both(
    sample: tuple[Path, argparse.Namespace], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, _ = sample
    for name in cc.NAMES:
        finish(folder, name, "PASS")
    data = cc.load(folder)
    data["repo"] = str(folder)
    data["repo_state"] = {"head": "old"}
    cc.manifest_path(folder).write_text(json.dumps(data))
    monkeypatch.setattr(cc, "git_state", lambda repo: {"head": "new"})
    assert all(x[0] == "UNAVAILABLE" for x in cc.verdict(folder)[1].values())


def test_artifact_verdict_text_is_not_a_path(tmp_path: Path) -> None:
    (tmp_path / "task.md").write_text(
        "## 기대 산출물\n- `VERDICT.md`: `VERDICT: PASS`\n"
    )
    assert wd.check_artifacts(tmp_path)["verdict"] == "FAIL"
    (tmp_path / "VERDICT.md").write_text("ok")
    assert wd.check_artifacts(tmp_path)["verdict"] == "PASS"


def test_push_guard(tmp_path: Path) -> None:
    import os

    root = tmp_path / "repo"
    root.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "TH_WATCH_DIR": str(tmp_path / "watch"),
    }

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(root), *args], env=env, text=True
        ).strip()

    git("init", "-q")
    (root / "design").mkdir()
    decisions = root / "design/decisions.md"
    decisions.write_text("## TH-D1. Existing\nOld\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    hook = cc.ROOT / ".githooks/pre-push"

    def push(
        old: str, new: str, extra: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(hook)],
            cwd=root,
            env=env | (extra or {}),
            input=f"refs/heads/main {new} refs/heads/main {old}\n",
            text=True,
            capture_output=True,
            check=False,
        )

    decisions.write_text("## TH-D1. Existing\nEdited\n")
    git("commit", "-qam", "edit")
    edited = git("rev-parse", "HEAD")
    assert push(base, edited).returncode == 0
    decisions.write_text(
        "## TH-D1. Existing\nEdited\n\n## TH-D2. New\n### 적용 경로\n| 경로 | 구현 |\n|---|---|\n| th 밖 | hook |\n"
    )
    git("commit", "-qam", "new decision")
    new = git("rev-parse", "HEAD")
    assert push(edited, new).returncode != 0
    assert push(edited, new, {"TH_CROSSCHECK_SKIP": "   "}).returncode != 0
    assert push(edited, new, {"TH_CROSSCHECK_SKIP": "reason"}).returncode == 0
    assert "reason" in (tmp_path / "watch/events.log").read_text()
    approved = tmp_path / "approved"
    approved.mkdir()
    (approved / "CROSSCHECK.md").write_text(
        "## 코디네이터 결정\n시각: now\n결정: 채택\n"
    )
    git("commit", "--amend", "-qm", f"new decision\n\nCrosscheck: {approved}")
    # A legacy Markdown approval cannot authorize a new, unrelated decision.
    assert push(edited, git("rev-parse", "HEAD")).returncode != 0
    from team_harness.adoption_gate import record_receipt
    from team_harness.adoption_gate import sha

    (approved / "crosscheck.json").write_text("{}")
    (approved / "evidence.sha256").write_text("evidence")
    (approved / "terra").mkdir()
    (approved / "terra/VERDICT.md").write_text("VERDICT: PASS")
    data = {
        "names": ["terra"],
        "source": [
            {
                "path": str(root),
                "hashes": {"design/decisions.md": sha(decisions.read_bytes())},
            }
        ],
    }
    record_receipt(approved, data, True, None)
    assert push(edited, git("rev-parse", "HEAD")).returncode == 0
    # A subsequent rejection revokes approval; tampering also invalidates it.
    record_receipt(approved, data, False, None)
    assert push(edited, git("rev-parse", "HEAD")).returncode != 0
    record_receipt(approved, data, True, None)
    with (approved / "CROSSCHECK.md").open("a") as out:
        out.write("\n## 코디네이터 결정\n시각: later\n결정: 기각\n")
    assert push(edited, git("rev-parse", "HEAD")).returncode != 0
    record_receipt(approved, data, True, None)
    decisions.write_text(decisions.read_text() + "\n## TH-D3. Unreviewed\ntext\n")
    git("commit", "-qam", f"another decision\n\nCrosscheck: {approved}")
    assert push(edited, git("rev-parse", "HEAD")).returncode != 0


def test_generated_briefs_pass_checker(sample: tuple[Path, argparse.Namespace]) -> None:
    from team_harness.brief_check import check_brief_text

    folder, _ = sample
    for name in cc.NAMES:
        path = folder / name
        assert not check_brief_text((path / "task.md").read_text(), path)


def test_launch_failure_does_not_prevent_other(
    sample: tuple[Path, argparse.Namespace], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, args = sample
    args.folder = str(folder.parent / "other")
    args.force = True
    workers: list[str] = []
    real_run = subprocess.run

    def fake_launch(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if not str(cmd[0]).endswith("th-launch.sh"):
            return real_run(cmd, **kwargs)
        workers.append(cmd[2])
        return subprocess.CompletedProcess(
            cmd, 1 if cmd[2] == "codex" else 0, "", "error"
        )

    monkeypatch.setattr(cc.subprocess, "run", fake_launch)
    assert cc.start(args) == 0
    assert set(workers) == {"codex", "agy"}
    assert (Path(args.folder) / "sol/LAUNCH_FAILED").is_file()
    assert not (Path(args.folder) / "argon/LAUNCH_FAILED").exists()


def test_real_launch_preflight(
    sample: tuple[Path, argparse.Namespace],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    folder, _ = sample
    monkeypatch.undo()
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.update(
        {
            "TH_PREFLIGHT_ONLY": "1",
            "TH_WATCH_DIR": str(tmp_path / "watch"),
            "TH_WORKSPACE": str(tmp_path),
            "TH_CODEX_REASON": "independent claim crosscheck",
            "TH_HIGH_REASON": "independent claim crosscheck",
            "TH_CODEX_SESSIONS_DIR": str(tmp_path / "empty-sessions"),
        }
    )
    for name, worker, model in (
        ("sol", "codex", "gpt-6.1-sol"),
        ("argon", "agy", "gemini-4-argon-medium"),
    ):
        own = folder / name
        subprocess.check_output(
            [
                str(cc.ROOT / "scripts/th-launch.sh"),
                str(own),
                worker,
                model,
                "medium",
                str(own),
            ],
            env=env,
            stderr=subprocess.STDOUT,
        )


def test_real_launch_with_fake_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the actual launcher, using disposable workspace and fake CLIs."""
    import os

    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.delenv("TH_IGNORE_BUDGET", raising=False)
    monkeypatch.setenv("TH_NO_DAEMON", "1")
    monkeypatch.setenv("TEAM_HARNESS_JEV", "0")
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.setenv("TH_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("TH_WORKERS_FILE", str(tmp_path / "workers.md"))
    (tmp_path / "workspace").mkdir()
    suffix = tmp_path / "suffix.md"
    suffix.write_text("Complete the assigned work.\n")
    monkeypatch.setenv("TH_WORKER_SUFFIX", str(suffix))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = '#!/bin/sh\nprintf "VERDICT: PASS\\n" > "$TH_WORKER_OUTPUT_DIR/VERDICT.md"\nprintf done > "$TH_WORKER_OUTPUT_DIR/DONE"\n'
    for executable in ("codex", "agy"):
        path = bin_dir / executable
        path.write_text(fake)
        path.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    for filename in ("claim", "criteria", "evidence", "source"):
        (tmp_path / filename).write_text(filename)
    args = argparse.Namespace(
        folder=str(tmp_path / "out"),
        claim=str(tmp_path / "claim"),
        criteria=str(tmp_path / "criteria"),
        evidence=[str(tmp_path / "evidence")],
        source=[str(tmp_path / "source")],
        repo=None,
        force=False,
    )
    assert cc.start(args) == 0
    result, details, _ = cc.verdict(Path(args.folder))
    assert result == 0, details


def test_adopt_single_agy_uses_explicit_backend_without_budget_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.md").write_text("Inspect the source")
    source = tmp_path / "source"
    source.mkdir()
    (source / "original").write_text("original")
    commands = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append((cmd, kwargs.get("env", {})))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cc.subprocess, "run", fake_run)
    monkeypatch.setenv("TH_NO_DAEMON", "1")
    monkeypatch.setenv("TH_IGNORE_BUDGET", "1")
    args = argparse.Namespace(
        folder=str(task), claim="claim", source=[str(source)], two=False, worker="agy"
    )
    assert cc.adopt(args) == 0
    data = cc.load(task / ".th_adopt")
    assert data["names"] == ["agy"]
    launched = next(
        (cmd, env) for cmd, env in commands if str(cmd[0]).endswith("th-launch.sh")
    )
    assert launched[0][2] == "agy"
    assert "TH_IGNORE_BUDGET" not in launched[1]


def test_push_guard_existing_heading_in_large_document(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(root), *args], text=True
        ).strip()

    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.invalid")
    (root / "design").mkdir()
    document = root / "design/decisions.md"
    document.write_text("## TH-D1. Original\n" + "history line\n" * 20000)
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    document.write_text(
        document.read_text().replace("TH-D1. Original", "TH-D1. Renamed")
    )
    git("commit", "-qam", "rename existing heading")
    head = git("rev-parse", "HEAD")
    result = subprocess.run(
        [str(cc.ROOT / ".githooks/pre-push")],
        cwd=root,
        input=f"refs/heads/main {head} refs/heads/main {base}\n",
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr


def test_adopt_launch_failure_reaches_watch_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.md").write_text("original")
    owner = tmp_path / "owner"
    owner.mkdir()
    source = tmp_path / "source"
    source.write_text("source")
    watch = tmp_path / "watch"
    monkeypatch.setenv("TH_WORKSPACE", str(owner))
    monkeypatch.setenv("TH_WATCH_DIR", str(watch))
    monkeypatch.setenv("TH_NO_DAEMON", "1")
    original_run = subprocess.run
    monkeypatch.setattr(
        cc.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 2, "", "error: foreign_path:40: rejected\n"
        ),
    )
    args = argparse.Namespace(
        folder=str(task), claim="claim", source=[str(source)], two=False, worker="codex"
    )
    assert cc.adopt(args) != 0
    marker = task / ".th_adopt/terra/LAUNCH_FAILED"
    assert str(marker) in capsys.readouterr().err
    env = dict(os.environ, TH_ONCE="1", HOME=str(tmp_path))
    for _ in range(2):
        original_run(
            [str(cc.ROOT / "scripts/th-watchd.sh")],
            env=env,
            check=True,
            capture_output=True,
        )
    inbox = (owner / ".claude/inbox.md").read_text()
    assert inbox.count("검증 워커 시작 실패: error: foreign_path:40: rejected") == 1


def test_adopt_original_task_is_readable_and_launches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    original = (
        "## 할 일\n- cat /home/hs/rang/team-harness/_outputs/other_20261124/wt/file\n"
    )
    (task / "task.md").write_text(original)
    source = tmp_path / "source"
    source.write_text("source")
    owner = tmp_path / "owner"
    owner.mkdir()
    suffix = tmp_path / "suffix"
    suffix.write_text("Complete the assigned work.\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    codex = bin_dir / "codex"
    codex.write_text('#!/bin/sh\nprintf done > "$TH_WORKER_OUTPUT_DIR/DONE"\n')
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    for key, value in {
        "HOME": str(tmp_path),
        "TH_NO_DAEMON": "1",
        "TEAM_HARNESS_JEV": "0",
        "TH_WORKSPACE": str(owner),
        "TH_WATCH_DIR": str(tmp_path / "watch"),
        "TH_WORKER_SUFFIX": str(suffix),
        "TH_WORKERS_FILE": str(tmp_path / "workers"),
    }.items():
        monkeypatch.setenv(key, value)
    args = argparse.Namespace(
        folder=str(task), claim="claim", source=[str(source)], two=False, worker="codex"
    )
    assert cc.adopt(args) == 0
    assert "DB 이력 조회 실패: DB 없음" in capsys.readouterr().err
    worker = task / ".th_adopt/terra"
    assert not (worker / "LAUNCH_FAILED").exists()
    assert (worker / "source/original-task.md").read_text() == original
    assert (worker / "worker.pid").exists()


@pytest.mark.parametrize("two", [False, True])
def test_adopt_brief_requires_execution_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, two: bool
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.md").write_text("Run the test")
    source = tmp_path / "source"
    source.mkdir()
    (source / "original").write_text("source")
    monkeypatch.setenv("TH_NO_DAEMON", "1")
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.setattr(
        cc.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "", ""),
    )
    args = argparse.Namespace(
        folder=str(task), claim="claim", source=[str(source)], two=two, worker="codex"
    )
    assert cc.adopt(args) == 0
    for name in cc.NAMES if two else ["terra"]:
        brief = (task / ".th_adopt" / name / "task.md").read_text()
        for required in (
            "직접 실행",
            "$ 명령",
            "대상 저장소의 AGENTS.md/CLAUDE.md 규칙을 따른다",
            "예: team-harness는 `bash scripts/th-test.sh`",
            "실제 사용자 상태(HOME·inbox·DB)를 바꾸는 명령은 격리 환경에서만 실행",
            "INSUFFICIENT_EVIDENCE",
            "40줄",
        ):
            assert required in brief


def test_adopt_retries_finished_but_preserves_running_and_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.md").write_text("task")
    source = tmp_path / "source"
    source.write_text("source")
    monkeypatch.setenv("TH_NO_DAEMON", "1")
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.setenv("TH_INBOX_OWNER", str(tmp_path / "owner"))
    monkeypatch.setattr(
        cc.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    args = argparse.Namespace(
        folder=str(task), claim="claim", source=[str(source)], two=False, worker="agy"
    )
    assert cc.adopt(args) == 0
    folder = task / ".th_adopt"
    (folder / "agy/DONE").write_text("done")
    (folder / "agy/VERDICT.md").write_text("반례: 실패\nVERDICT: FAIL\n")
    (folder / "agy/worker.pid").write_text("-1")
    before = {
        str(p.relative_to(folder)): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file()
    }
    assert cc.adopt(args) == 0
    archived = task / ".th_adopt.prev-1"
    assert before == {
        str(p.relative_to(archived)): p.read_bytes()
        for p in archived.rglob("*")
        if p.is_file()
    }
    assert (folder / "crosscheck.json").is_file()
    assert str(archived) in capsys.readouterr().err
    (folder / "agy/worker.pid").write_text(str(os.getpid()))
    (task / "task.md").write_text("changed")
    results, pending = cc.evaluate(folder, cc.load(folder))
    assert results["agy"][0] == "UNAVAILABLE"
    assert not pending
    with pytest.raises(ValueError, match="기존 채택 검증"):
        cc.adopt(args)
    assert folder.is_dir()
    assert not (task / ".th_adopt.prev-2").exists()
    (folder / "agy/worker.pid").unlink()
    (folder / "adoption.json").write_text("{}")
    with pytest.raises(ValueError, match="기존 채택 검증"):
        cc.adopt(args)


@pytest.mark.parametrize("first_unavailable", [False, True])
def test_adopt_two_finished_verifications_cap_and_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    first_unavailable: bool,
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.md").write_text("task")
    source = tmp_path / "source"
    source.write_text("source")
    owner = tmp_path / "owner"
    (owner / ".claude").mkdir(parents=True)
    monkeypatch.setenv("TH_WORKSPACE", str(owner))
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.setattr(
        cc.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    args = argparse.Namespace(
        folder=str(task), claim="claim", source=[str(source)], two=False, worker="agy"
    )
    for verdict in ("FAIL", "INSUFFICIENT_EVIDENCE"):
        assert cc.adopt(args) == 0
        own = task / ".th_adopt/agy"
        (own / "DONE").write_text("done")
        (own / "VERDICT.md").write_text(f"반례: 확인\nVERDICT: {verdict}\n")
        (task / "REPORT.md").write_text(verdict)
    if first_unavailable:
        (task / ".th_adopt.prev-1/agy/LAUNCH_FAILED").write_text("failed")
        assert cc.adopt(args) == 0
        assert not (owner / ".claude/inbox.md").exists()
    else:
        before = {
            str(p.relative_to(task)): p.read_bytes()
            for p in task.rglob("*")
            if p.is_file()
        }
        assert cc.adopt(args) == 2
        assert before == {
            str(p.relative_to(task)): p.read_bytes()
            for p in task.rglob("*")
            if p.is_file()
        }
        assert "2회 상한" in capsys.readouterr().err
        assert len((owner / ".claude/inbox.md").read_text().splitlines()) == 1
        args.user_approved = "사용자 승인"
        assert cc.adopt(args) == 0
        assert cc.load(task / ".th_adopt")["user_approved"] == "사용자 승인"


def test_adopt_history_ignores_verdict_without_done(tmp_path: Path) -> None:
    folder = tmp_path / ".th_adopt"
    own = folder / "terra"
    own.mkdir(parents=True)
    (folder / "crosscheck.json").write_text('{"mode": "adopt", "names": ["terra"]}')
    (own / "VERDICT.md").write_text("반례: 확인\nVERDICT: FAIL\n")
    (own / "worker.pid").write_text("-1")
    assert cc.adopt_history(tmp_path) == []


def test_adopt_omits_symlinks_from_copied_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.md").write_text("task")
    source = tmp_path / ".claude" / "source"
    source.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("secret")
    (source / "file").write_text("data")
    for name, target in [
        ("dir", outside),
        ("file_link", outside / "secret"),
        ("broken", tmp_path / "missing"),
        ("restricted", source.parent),
    ]:
        (source / name).symlink_to(target)
    monkeypatch.setenv("TH_NO_DAEMON", "1")
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.setattr(
        cc.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "", ""),
    )
    args = argparse.Namespace(
        folder=str(task), claim="claim", source=[str(source)], two=False
    )
    assert cc.adopt(args) == 0
    folder = task / ".th_adopt"
    data = cc.load(folder)
    item = data["source"][0]
    copied = folder / "terra" / "source" / item["copy"]
    assert sorted(p.name for p in copied.iterdir()) == ["file"]
    assert not any(p.is_symlink() for p in copied.rglob("*"))
    brief = (folder / "terra" / "task.md").read_text()
    for name in ("dir", "file_link", "broken", "restricted"):
        assert f"{item['copy']}/{name}:" in brief
    (folder / "terra" / "DONE").write_text("done")
    (folder / "terra" / "VERDICT.md").write_text("반례: 없음\nVERDICT: PASS\n")
    results, _ = cc.evaluate(folder, data)
    assert results["terra"][0] == "PASS"
    (source / "broken").unlink()
    (source / "broken").symlink_to("changed")
    results, _ = cc.evaluate(folder, data)
    assert "원본 변경" in results["terra"][1]


def test_nested_harness_records_require_valid_matching_event(tmp_path: Path) -> None:
    nested = tmp_path / "data"
    nested.mkdir()
    evidence = nested / "exec_failure_evidence.json"
    evidence.write_text('{"event_id":"one"}')
    before = cc.adopt_snapshot(tmp_path, tmp_path)
    evidence.write_text('{"event_id":"two"}')
    assert cc.adopt_snapshot(tmp_path, tmp_path) != before
    marker = nested / ".th_job_exec_event"
    marker.write_text('{"event_id":"one"}')
    assert "data/exec_failure_evidence.json" in cc.adopt_snapshot(tmp_path, tmp_path)
    evidence.write_text('{"event_id":"one"}')
    assert cc.adopt_snapshot(tmp_path, tmp_path) == {}
    evidence.write_text("{broken")
    assert "data/exec_failure_evidence.json" in cc.adopt_snapshot(tmp_path, tmp_path)
    (nested / ".th_context.json").write_text("{broken")
    assert "data/.th_context.json" in cc.adopt_snapshot(tmp_path, tmp_path)
    marker.write_text("{broken")
    assert "data/.th_job_exec_event" in cc.adopt_snapshot(tmp_path, tmp_path)


def test_nested_symlink_record_is_evidence(tmp_path: Path) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / ".th_exec_event").write_text('{"event_id":"one"}')
    target = tmp_path / "target"
    target.write_text('{"event_id":"one"}')
    (nested / "exec_failure_evidence.json").symlink_to(target)
    assert cc.adopt_snapshot(tmp_path, tmp_path)[
        "nested/exec_failure_evidence.json"
    ].startswith("symlink:")


def test_adopt_snapshot_exclusion_matrix(tmp_path: Path) -> None:
    # Rows: location, name, content/type, expected to remain evidence.
    rows = [
        ("", "exec_failure_evidence.json", "valid", False),
        ("", "exec_failure_evidence.json", "broken", False),
        ("", "exec_failure_evidence.json", "link", True),
        ("", ".th_exec_event", "link", True),
        ("", "ordinary.json", "valid", True),
        ("", "ordinary.json", "broken", True),
        ("", "ordinary.json", "link", True),
        ("harness", "exec_failure_evidence.json", "valid", False),
        ("harness", "exec_failure_evidence.json", "broken", True),
        ("harness", "exec_failure_evidence.json", "link", True),
        ("harness", ".th_context.json", "valid", False),
        ("harness", ".th_context.json", "broken", True),
        ("harness", ".th_context.json", "link", True),
        ("harness", "ordinary.json", "valid", True),
        ("harness", "ordinary.json", "broken", True),
        ("harness", "ordinary.json", "link", True),
        ("data", "exec_failure_evidence.json", "valid", True),
        ("data", "exec_failure_evidence.json", "broken", True),
        ("data", "exec_failure_evidence.json", "link", True),
        ("data", "ordinary.json", "valid", True),
        ("data", "ordinary.json", "broken", True),
        ("data", "ordinary.json", "link", True),
    ]
    for index, (location, name, kind, expected) in enumerate(rows):
        task = tmp_path / str(index)
        base = task / location
        base.mkdir(parents=True)
        if location == "harness":
            (base / ".th_job_exec_event").write_text('{"event_id":"one"}')
        target = base / name
        if kind == "link":
            target.symlink_to("missing")
        else:
            target.write_text('{"event_id":"one"}' if kind == "valid" else "{broken")
        key = str(target.relative_to(task))
        assert (key in cc.adopt_snapshot(task, task)) is expected, (
            location,
            name,
            kind,
        )


def test_adopt_snapshot_nested_special_record_is_evidence(tmp_path: Path) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / ".th_exec_event").write_text('{"event_id":"one"}')
    os.mkfifo(nested / ".th_owner")
    assert cc.adopt_snapshot(tmp_path, tmp_path)["nested/.th_owner"] == "special:fifo"
