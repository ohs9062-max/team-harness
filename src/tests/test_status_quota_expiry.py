"""The status footer uses the shared, read-only quota expiry calculation."""

from datetime import datetime
from datetime import timedelta
from pathlib import Path

import pytest


@pytest.mark.usefixtures("quota_enabled")
def test_quota_footer_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from team_harness import quota_lock
    from team_harness import status

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))

    def fail_active(_path: Path) -> bool:
        raise AssertionError("status must not call active")

    monkeypatch.setattr(quota_lock, "active", fail_active)
    now = datetime.now()
    today = now.replace(hour=23, minute=59, second=59, microsecond=0)
    tomorrow = (now + timedelta(days=2)).replace(hour=10, minute=12, second=0)
    (tmp_path / "quota_lock.codex").write_text(
        "2026-12-01 16:54 | try again at 7:13 PM. | expires=1\n"
    )
    (tmp_path / "quota_lock.agy").write_text(f"expires={int(today.timestamp())}\n")
    (tmp_path / "quota_lock.claude").write_text(
        f"expires={int(tomorrow.timestamp())}\n"
    )
    status.main(
        [str(status.Path(status.__file__).with_name("worker_digest.py")), "0", "0"]
    )
    output = capsys.readouterr().out
    assert "codex 잠김" not in output
    assert f"agy 잠김({today:%H:%M} 해제)" in output
    assert f"claude 잠김({tomorrow:%m-%d %H:%M} 해제)" in output
    assert not (tmp_path / "events.log").exists()
    assert not list(tmp_path.glob(".quota_lock.*.expired"))
    (tmp_path / "quota_lock.agy").write_text("expires=1\n")
    (tmp_path / "quota_lock.claude").write_text("expires=1\n")
    status.main(
        [str(status.Path(status.__file__).with_name("worker_digest.py")), "0", "0"]
    )
    assert "쿼터: 정상" in capsys.readouterr().out
