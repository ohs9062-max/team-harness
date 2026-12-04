import json
from pathlib import Path
from typing import Any

import pytest

from team_harness import observation_events
from team_harness import observed_verify
from team_harness import state_index


def test_direct_exit_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.setenv("TH_OBSERVE", "1")
    monkeypatch.setenv("TH_ROLE", "worker")
    monkeypatch.setenv("TH_SKIP_COORD_LOG", "1")
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.md").write_text("# Demo\n## 검수\n```bash\nprintf x >> count\n```\n")
    (task / "DONE").write_text("done\n")
    row = {
        "pid": 42,
        "start": "1",
        "task": str(task),
        "session_id": None,
        "claude_pid": None,
        "workspace": None,
        "kind": "job",
        "origin": "user",
        "worker_task": None,
        "cmd": "codex",
        "route_key": "s",
    }
    jobs = []
    notices = []
    original_popen = observed_verify.subprocess.Popen

    def capture(args: Any, **kw: Any) -> Any:
        if args[0] == "timeout" and "team_harness.observed_verify" in args:
            jobs.append(args)
            return None
        return original_popen(args, **kw)

    monkeypatch.setattr(observed_verify.subprocess, "Popen", capture)
    monkeypatch.setattr(
        observation_events, "_append", lambda *args: notices.append(args[2])
    )
    state_index.update([row], maintenance=True)
    state_index.update([], maintenance=True)
    state_index.update([], maintenance=True)
    assert len(jobs) == 1
    args = jobs[0]
    observed_verify.run(Path(args[6]), *args[7:])
    assert (task / "count").read_text() == "x"
    assert json.loads((task / "verify_result.json").read_text())["overall"] == "PASS"
    assert "검수 PASS" in notices[0]
    state_index.update([], maintenance=True)
    assert len(jobs) == 1


@pytest.mark.parametrize(
    "case", ["registered", "no_block", "disabled", "running", "worker"]
)
def test_exclusions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    watch = tmp_path / "watch"
    watch.mkdir()
    monkeypatch.setenv("TH_WATCH_DIR", str(watch))
    monkeypatch.setenv("TH_OBSERVE", "1")
    monkeypatch.setenv("TH_ROLE", "worker")
    monkeypatch.setenv("TH_SKIP_COORD_LOG", "1")
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.md").write_text(
        "# Task\n" + ("" if case == "no_block" else "## 검수\n```bash\ntrue\n```\n")
    )
    if case == "registered":
        (watch / "tasks.txt").write_text(str(task) + "\n")
    if case == "disabled":
        monkeypatch.setenv("TH_OBSERVED_VERIFY", "0")
    jobs = []
    notices = []
    original_popen = observed_verify.subprocess.Popen

    def capture(args: Any, **kw: Any) -> Any:
        if args[0] == "timeout" and "team_harness.observed_verify" in args:
            jobs.append(args)
            return None
        return original_popen(args, **kw)

    monkeypatch.setattr(observed_verify.subprocess, "Popen", capture)
    monkeypatch.setattr(observation_events, "_append", lambda *a: notices.append(a[2]))
    row = {
        "pid": 42,
        "start": "1",
        "task": str(task),
        "session_id": None,
        "claude_pid": None,
        "workspace": str(tmp_path),
        "kind": "job",
        "origin": "worker" if case == "worker" else "coordinator",
        "worker_task": None,
        "cmd": "codex",
        "route_key": "s",
    }
    state_index.update([row], maintenance=True)
    live = [{**row, "pid": 43}] if case == "running" else []
    state_index.update(live, maintenance=True)
    assert not jobs
    if case in {"no_block", "disabled"}:
        assert "검수 판정 보류 (결과 1): 검수 없음" in notices[0]
    if case == "running":
        assert not notices
        state_index.update([], maintenance=True)
        assert len(jobs) == 1


def test_fresh_verification_reused_for_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime
    from datetime import timedelta
    from datetime import UTC

    from team_harness import worker_digest

    task = tmp_path / "task"
    task.mkdir()
    (task / "task.md").write_text("## 검수\n```bash\nexit 1\n```\n")
    (task / "REPORT.md").write_text("report\n")
    (task / "verify_result.json").write_text(json.dumps({"overall": "PASS"}))
    ended = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
    collected = []
    notices = []
    monkeypatch.setattr(
        worker_digest,
        "digest",
        lambda *args, **kwargs: collected.append(kwargs["verification_result"]),
    )
    monkeypatch.setattr(
        worker_digest,
        "verify",
        lambda *args, **kwargs: pytest.fail("fresh verification reran"),
    )
    monkeypatch.setattr(
        observation_events, "_append", lambda *args: notices.append(args[2])
    )
    monkeypatch.setattr(state_index, "update", lambda **kwargs: None)
    observed_verify.run(task, ended, str(tmp_path), "s", "finished")
    assert collected[0][0]["overall"] == "PASS"
    assert "검수 PASS" in notices[0]


@pytest.mark.parametrize(
    ("overall", "expected"),
    [
        ("PASS", "PASS (결과 0)"),
        ("FAIL", "FAIL (결과 2)"),
        ("WARN", "판정 보류 (결과 1)"),
        ("SKIP", "판정 보류 (결과 1)"),
        (None, "판정 보류 (결과 1)"),
    ],
)
def test_observed_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overall: str | None, expected: str
) -> None:
    from datetime import datetime
    from datetime import timedelta
    from datetime import UTC

    (tmp_path / "task.md").write_text("## 검수\n```bash\ntrue\n```\n")
    (tmp_path / "verify_result.json").write_text(json.dumps({"overall": overall}))
    notices = []
    monkeypatch.setattr(
        observation_events, "_append", lambda *args: notices.append(args[2])
    )
    monkeypatch.setattr(state_index, "update", lambda **kwargs: None)
    observed_verify.run(
        tmp_path,
        (datetime.now(UTC) - timedelta(seconds=10)).isoformat(),
        "owner",
        "route",
        "finished",
    )
    assert expected in notices[0]


def test_run_without_verification_is_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "task.md").write_text("# No verification\n")
    notices = []
    monkeypatch.setattr(
        observation_events, "_append", lambda *args: notices.append(args[2])
    )
    monkeypatch.setattr(state_index, "update", lambda **kwargs: None)
    observed_verify.run(tmp_path, "unused", "owner", "route", "finished")
    assert "검수 판정 보류 (결과 1): 검수 없음" in notices[0]


def test_unreadable_brief_is_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notices = []
    monkeypatch.delenv("TH_OBSERVED_VERIFY", raising=False)
    monkeypatch.setattr(
        observation_events, "_append", lambda *args: notices.append(args[2])
    )
    assert observed_verify.launch(tmp_path, "ended", "owner", "route", "finished")
    assert "검수 판정 보류 (결과 1): 판독 불가" in notices[0]


def test_empty_message_gets_notice_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import re

    notices = []
    monkeypatch.delenv("TH_OBSERVED_VERIFY", raising=False)
    monkeypatch.setattr(
        observation_events, "_append", lambda *args: notices.append(args[2])
    )
    observed_verify.launch(tmp_path, "ended", "owner", "route", "")
    assert re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d \| .+ \| 관찰 종료 \|", notices[0])


def test_stale_warn_result_overrides_fresh_legacy_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime
    from datetime import timedelta
    from datetime import UTC
    import os

    (tmp_path / "task.md").write_text("## 검수\n```bash\ntrue\n```\n")
    result = tmp_path / "verify_result.json"
    result.write_text(json.dumps({"overall": "WARN"}))
    old = (datetime.now(UTC) - timedelta(seconds=30)).timestamp()
    os.utime(result, (old, old))
    (tmp_path / "VERIFIED").write_text("[WARN]")
    notices = []
    monkeypatch.setattr(
        observation_events, "_append", lambda *args: notices.append(args[2])
    )
    monkeypatch.setattr(state_index, "update", lambda **kwargs: None)
    observed_verify.run(
        tmp_path,
        (datetime.now(UTC) - timedelta(seconds=10)).isoformat(),
        "owner",
        "route",
        "finished",
    )
    assert "판정 보류 (결과 1)" in notices[0]
    assert json.loads(result.read_text())["overall"] == "WARN"


def test_marker_without_result_runs_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime
    from datetime import timedelta
    from datetime import UTC

    from team_harness import worker_digest

    (tmp_path / "task.md").write_text("## 검수\n```bash\ntrue\n```\n")
    (tmp_path / "VERIFIED").write_text("[WARN]")
    notices = []
    monkeypatch.setattr(
        observation_events, "_append", lambda *args: notices.append(args[2])
    )
    monkeypatch.setattr(state_index, "update", lambda **kwargs: None)
    monkeypatch.setattr(
        worker_digest, "verify", lambda *args, **kwargs: ({"overall": "WARN"}, "")
    )
    observed_verify.run(
        tmp_path,
        (datetime.now(UTC) - timedelta(seconds=10)).isoformat(),
        "owner",
        "route",
        "finished",
    )
    assert "판정 보류 (결과 1)" in notices[0]
