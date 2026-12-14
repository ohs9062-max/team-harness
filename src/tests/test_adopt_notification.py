"""K42: notification observations never weaken the adoption gate."""

from datetime import timedelta
import json
from pathlib import Path

import pytest

from team_harness import crosscheck as cc


def fixture(task: Path, judgment: str | None, fault: str = "") -> Path:
    task.mkdir()
    (task / "REPORT.md").write_text("original evidence")
    folder = task / ".th_adopt"
    own = folder / "terra"
    own.mkdir(parents=True)
    (folder / "evidence.sha256").write_text("fixture manifest\n")
    data = {
        "mode": "adopt",
        "task": str(task),
        "claim": "검토할 결론",
        "names": ["terra"],
        "models": {"terra": "fixture"},
        "repo": None,
        "source": [],
        "evidence": [
            {"path": str(task), "hashes": cc.adopt_snapshot(task, task), "copy": None}
        ],
        "evidence_manifest_hash": cc.digest(folder / "evidence.sha256"),
        "started": (
            cc.now() - timedelta(minutes=16 if fault == "timeout" else 1)
        ).isoformat(),
    }
    (folder / "crosscheck.json").write_text(json.dumps(data))
    if judgment:
        counter = (
            "잘못된 성공 보고"
            if judgment == "FAIL"
            else "추가 실행 근거 부족"
            if judgment == "INSUFFICIENT_EVIDENCE"
            else "없음"
        )
        (own / "VERDICT.md").write_text(f"근거\n반례: {counter}\nVERDICT: {judgment}\n")
    if fault == "launch":
        (own / "LAUNCH_FAILED").write_text("model unavailable")
    elif fault != "exit":
        (own / "DONE").touch()
    if fault == "changed":
        (task / "REPORT.md").write_text("changed evidence")
    elif fault == "lock":
        (task / ".auto_continue.lock").touch()
    return folder


@pytest.mark.parametrize(
    ("judgment", "fault", "gate", "expected"),
    [
        ("FAIL", "changed", "UNAVAILABLE", "원본 증거 변경"),
        ("INSUFFICIENT_EVIDENCE", "changed", "UNAVAILABLE", "원본 증거 변경"),
        (None, "", "UNAVAILABLE", "마지막 판정 줄이 유효하지 않음"),
        (None, "launch", "UNAVAILABLE", "LAUNCH_FAILED"),
        (None, "exit", "UNAVAILABLE", "DONE 없이 프로세스 종료"),
        (None, "timeout", "UNAVAILABLE", "시간 초과"),
        ("FAIL", "timeout", "UNAVAILABLE", "시간 초과"),
        ("PASS", "changed", "UNAVAILABLE", "원본 증거 변경"),
        ("FAIL", "", "FAIL", "VERDICT: FAIL"),
        (
            "INSUFFICIENT_EVIDENCE",
            "",
            "INSUFFICIENT_EVIDENCE",
            "VERDICT: INSUFFICIENT_EVIDENCE",
        ),
        ("PASS", "lock", "PASS", "VERDICT: PASS"),
    ],
)
def test_notification_retains_verdict_and_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    judgment: str | None,
    fault: str,
    gate: str,
    expected: str,
) -> None:
    folder = fixture(tmp_path / "task", judgment, fault)
    assert cc.notification(folder) == 0
    output = capsys.readouterr().out
    assert expected in output
    if judgment:
        assert f"VERDICT: {judgment}" in output
        if judgment == "FAIL":
            assert "채택 검증 FAIL" in output
            assert "잘못된 성공 보고" in output
    else:
        assert "검증 실패(판정 없음):" in output
        assert "반례: 없음" not in output
    rc, results, _ = cc.verdict(folder)
    assert results["terra"][0] == gate
    assert rc == (0 if gate == "PASS" else 1)
    if gate == "UNAVAILABLE":
        assert "UNAVAILABLE" in output


@pytest.mark.parametrize(
    "name",
    [
        "REPORT.md",
        "VERDICT.md",
        "wt/worker.log",
        "code.py",
        "wt/STATUS",
        "wt/.auto_continue.lock",
    ],
)
def test_real_evidence_is_still_monitored(tmp_path: Path, name: str) -> None:
    task = tmp_path / "task"
    folder = fixture(task, "PASS")
    evidence = task / name
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text("evidence changed")
    assert cc.verdict(folder)[1]["terra"][0] == "UNAVAILABLE"


def test_top_level_logs_can_change_during_adoption(tmp_path: Path) -> None:
    task = tmp_path / "task"
    folder = fixture(task, "PASS")
    for name in ("verify_output.log", "codex.log"):
        (task / name).write_text("updated after adoption started")
    rc, results, _ = cc.verdict(folder)
    assert rc == 0
    assert results["terra"][0] == "PASS"


def test_unavailable_pass_is_never_announced_as_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = fixture(tmp_path / "task", "PASS", "timeout")
    cc.notification(folder)
    output = capsys.readouterr().out
    assert "채택 검증 보류" in output
    assert "VERDICT: PASS" in output
    assert "UNAVAILABLE — 시간 초과" in output
    assert cc.verdict(folder)[0] == 1


def test_launch_failure_does_not_hide_other_verifier_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = fixture(tmp_path / "task", "FAIL")
    own = folder / "agy"
    own.mkdir()
    (own / "LAUNCH_FAILED").write_text("invalid model")
    data = cc.load(folder)
    data["names"].append("agy")
    data["models"]["agy"] = "fixture"
    (folder / "crosscheck.json").write_text(json.dumps(data))
    cc.notification(folder)
    output = capsys.readouterr().out
    assert "채택 검증 FAIL" in output
    assert "잘못된 성공 보고" in output
    assert "agy: 검증 실패(판정 없음):" in output
    assert "검증 워커 시작 실패: invalid model" in output
    assert cc.verdict(folder)[0] == 1


def test_exit_evidence_and_nested_harness_records_do_not_invalidate_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from team_harness import exec_pipeline

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.setenv("TH_AUTO_ADOPT", "0")
    task = tmp_path / "task"
    folder = fixture(task, "PASS")
    exec_pipeline.run_post(
        exec_pipeline.ExecEvent(
            task=str(task),
            route="th_launch",
            exit_code=1,
            ended_at="2026-12-11T00:00:00Z",
        )
    )
    assert (task / "exec_failure_evidence.json").is_file()
    nested = task / "trial_job"
    nested.mkdir()
    (nested / ".th_job_exec_event").write_text(json.dumps({"event_id": "fixture"}))
    (nested / ".th_job_completed").write_text("completed")
    (nested / ".th_daemon.handoff_wait.123").write_text("waiting")
    assert cc.verdict(folder)[1]["terra"][0] == "PASS"
    (nested / ".th_user_data").write_text("evidence")
    assert cc.verdict(folder)[1]["terra"][0] == "UNAVAILABLE"
