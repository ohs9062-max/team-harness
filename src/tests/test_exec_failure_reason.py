import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess

import pytest

from team_harness.exec_wrap import _record
from team_harness.state_index import SCHEMA
from team_harness.state_recall import notification_summary


@pytest.mark.parametrize(
    ("log", "expected"),
    [
        ("오류: 파일을 찾을 수 없음\n끝\n", "오류: 파일을 찾을 수 없음"),
        ("error: first\nnot found: last\nend", "not found: last"),
        ("normal\nlast line\n", "last line"),
        ("\n\n", ""),
        ("error: old\n" + "x" * 70000 + "\nlast\n", "last"),
        (
            'error: token=abc password="hello world" Authorization: Bearer xyz\n',
            "error: token=[REDACTED] password=[REDACTED] Authorization: [REDACTED]",
        ),
        ('error: {"api_key": "secret value"}', 'error: {"api_key": [REDACTED]}'),
        ("error: " + "a" * 400, "error: " + "a" * 293),
    ],
)
def test_reason(tmp_path: Path, log: str, expected: str) -> None:
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs/job.log").write_text(log)
    _record(tmp_path, 7, "logs/job.log")
    assert (tmp_path / "FAILED").read_text() == "command rc=7\n" + (
        f"이유: {expected}\n" if expected else ""
    )
    _record(tmp_path, 0, "logs/job.log")
    assert (tmp_path / "DONE").read_text() == "command rc=0\n"


def test_missing_log_and_notification(tmp_path: Path) -> None:
    _record(tmp_path, 127, "logs/job.log")
    assert (tmp_path / "FAILED").read_text() == "command rc=127\n"
    with sqlite3.connect(":memory:") as db:
        db.executescript(SCHEMA)
        db.execute(
            "INSERT INTO failures VALUES (?,?,?,?,?,?)",
            (
                str(tmp_path),
                1,
                "2026-01-01",
                "기타",
                "command rc=127\n이유: program not found",
                "FAILED",
            ),
        )
        assert any(
            "program not found" in line
            for line in notification_summary(db, str(tmp_path), "")
        )


def test_failure_event_and_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = Path(__file__).resolve().parents[2] / "scripts/hooks/th-exec-pipeline.py"
    spec = importlib.util.spec_from_file_location("k73_hook", path)
    assert spec and spec.loader
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))
    monkeypatch.delenv("TH_ROLE", raising=False)
    monkeypatch.setattr(
        "team_harness.proc_observer.has_ancestor_command", lambda *a, **kw: False
    )
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "python train.py"},
        "session_id": "s",
        "tool_use_id": "t",
        "cwd": str(tmp_path),
    }
    hook.main(payload)
    capsys.readouterr()
    state = hook.state_path(payload)
    task = Path(json.loads(state.read_text())["task"])
    task.mkdir(parents=True, exist_ok=True)
    (task / "exit_code").write_text("127")
    seen = []
    monkeypatch.setattr(hook, "run_post", lambda event: seen.append(event))
    payload.update(hook_event_name="PostToolUseFailure", error="missing command")
    hook.main(payload)
    payload["hook_event_name"] = "PostToolUse"
    hook.main(payload)
    assert (
        len(seen) == 1
        and seen[0].exit_code == 127
        and seen[0].message == "missing command"
    )
    assert not state.exists()


def test_installer_idempotent_and_preserves_custom(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    settings = tmp_path / ".claude/settings.json"
    settings.parent.mkdir()
    custom = {"type": "command", "command": "echo custom"}
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "PostToolUseFailure": [{"matcher": "^Bash$", "hooks": [custom]}]
                }
            }
        )
    )
    import os

    env = dict(os.environ, HOME=str(tmp_path))
    for _ in range(2):
        subprocess.run(
            ["bash", str(root / "scripts/install-exec-pipeline-hook.sh")],
            env=env,
            check=True,
        )
    entries = json.loads(settings.read_text())["hooks"]["PostToolUseFailure"]
    hooks = [h for e in entries if e["matcher"] == "^Bash$" for h in e["hooks"]]
    assert custom in hooks
    assert sum("th-exec-pipeline.py" in h["command"] for h in hooks) == 1


@pytest.mark.parametrize(
    "secret",
    [
        "sk-" + "fakeexample123456789",
        "ghp_" + "fakeexample123456789",
        "github_pat_" + "fakeexample123456789",
        "xoxb-" + "fakeexample123456789",
        "AKIA" + "FAKEEXAMPLE12345",
        "hf_" + "fakeexample123456789",
        "eyJhbGciOiJub25lIn0" + "." + "eyJzdWIiOiJmYWtlIn0" + "." + "ZmFrZXNpZw",
    ],
)
def test_bare_secrets_redacted_before_truncation(tmp_path: Path, secret: str) -> None:
    from team_harness.exec_wrap import _failure_reason

    log = tmp_path / "log"
    log.write_text("error: " + "x" * 280 + " " + secret + " end")
    reason = _failure_reason(log)
    assert secret not in reason
    assert "[REDACTED]" in reason
    assert len(reason) <= 300


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            "error: https://user:fakepass@example.test/path",
            "error: https://[REDACTED]@example.test/path",
        ),
        (
            "error: --password fakepass remaining",
            "error: --password [REDACTED] remaining",
        ),
        (
            "error: --token 'fake value' remaining",
            "error: --token [REDACTED] remaining",
        ),
    ],
)
def test_other_secrets(tmp_path: Path, line: str, expected: str) -> None:
    from team_harness.exec_wrap import _failure_reason

    log = tmp_path / "log"
    log.write_text(line)
    assert _failure_reason(log) == expected


@pytest.mark.parametrize("summary", ["0 errors, 0 warnings", "no error", "0 failed"])
def test_success_summary_does_not_mask_error(tmp_path: Path, summary: str) -> None:
    from team_harness.exec_wrap import _failure_reason

    log = tmp_path / "log"
    log.write_text("error: real failure\n" + summary)
    assert _failure_reason(log) == "error: real failure"


def test_agy_state_removed_after_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = Path(__file__).resolve().parents[2] / "scripts/hooks/th-exec-pipeline.py"
    spec = importlib.util.spec_from_file_location("k73_race_hook", path)
    assert spec and spec.loader
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    state = tmp_path / "state.json"
    state.write_text("{}")
    monkeypatch.setattr(hook, "state_path", lambda payload: state)
    monkeypatch.setattr(hook.fcntl, "flock", lambda *args: state.unlink())
    monkeypatch.delenv("TH_ROLE", raising=False)
    monkeypatch.setattr(
        "team_harness.proc_observer.has_ancestor_command", lambda *a, **kw: False
    )
    hook.main(
        {"hookEventName": "PostToolUse", "toolCall": {"name": "run_command"}}, agy=True
    )
    assert capsys.readouterr().out.strip() == "{}"


def test_waiter_nudge_keeps_wrapped_job_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Verifier counterexample (2026-12-09): a wrapped th-launch printed the
    # waiter warning and the nudge returned before the job's post record.
    path = Path(__file__).resolve().parents[2] / "scripts/hooks/th-exec-pipeline.py"
    spec = importlib.util.spec_from_file_location("waiter_hook", path)
    assert spec and spec.loader
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))
    monkeypatch.delenv("TH_ROLE", raising=False)
    monkeypatch.setattr(
        "team_harness.proc_observer.has_ancestor_command", lambda *a, **kw: False
    )
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "python train.py"},
        "session_id": "s",
        "tool_use_id": "t",
        "cwd": str(tmp_path),
    }
    hook.main(payload)
    capsys.readouterr()
    state = hook.state_path(payload)
    assert state.exists()
    seen = []
    monkeypatch.setattr(hook, "run_post", lambda event: seen.append(event))
    warning = (
        "[th-launch] 경고: /w 코디네이터 inbox 대기 없음 — 사건이 전달되지 않을 수 있음"
    )
    payload.update(
        hook_event_name="PostToolUse",
        tool_input={"command": "th-launch.sh /w codex /r"},
        tool_response={"stdout": "", "stderr": warning},
    )
    hook.main(payload)
    output = json.loads(capsys.readouterr().out)
    assert len(seen) == 1 and not state.exists()
    assert output["decision"] == "block" and "th-inbox-wait.sh" in output["reason"]
