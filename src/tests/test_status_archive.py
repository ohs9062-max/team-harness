from collections import Counter
from datetime import datetime
from datetime import timedelta
from pathlib import Path

import pytest

from team_harness import status_archive as sa
from team_harness.workspace_archive import archive_daily
from team_harness.workspace_archive import archive_workspace

NOW = datetime(2026, 12, 1, 12).astimezone()


def fixture() -> bytes:
    return (
        "# Current status\n\n## Fixed principles\n- 2020-01-01 immutable\n"
        "## Active work\n- 2020-01-01 active\n"
        "## Recent decisions (latest 5)\n| Who | When | Why |\n|---|---|---|\n"
        + "".join(
            f"| user | 2026-10-{i:02} | record {i} " + "x" * 60 + " |\n"
            for i in range(1, 26)
        )
        + "- 2026-11-30 yesterday\n- 2026-12-01 today\n- undated keep\n"
        "## Unknown\n- 2020-01-01 keep unknown\n"
    ).encode()


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    path = tmp_path / "owner" / ".claude"
    path.mkdir(parents=True)
    return path


def test_lossless_global_daily_and_idempotence(root: Path) -> None:
    from team_harness.workspace_archive import watch_dir

    data = fixture()
    path = root / "current_status.md"
    path.write_bytes(data)
    wd = watch_dir()
    wd.mkdir()
    import json

    (wd / "maintenance_owners.jsonl").write_text(json.dumps(str(root.parent)) + "\n")
    assert archive_daily(NOW)
    keep = path.read_bytes()
    old = (root / "history.md").read_bytes()
    assert len(keep) <= sa.MAX_BYTES
    assert len(keep.splitlines()) <= sa.MAX_LINES
    assert b"2020-01-01 immutable" in keep
    assert b"2020-01-01 active" in keep
    assert b"2020-01-01 keep unknown" in keep
    assert b"yesterday" in keep and b"today" in keep and b"undated keep" in keep
    # Ignore only the newly introduced transaction marker and separator lines.
    added = old.split(b"-->\n", 1)[1][:-1]
    assert Counter(data.splitlines(keepends=True)) == Counter(
        keep.splitlines(keepends=True)
    ) + Counter(added.splitlines(keepends=True))
    assert next((root / "archive").glob("current_status_*.md")).read_bytes() == data
    assert not archive_daily(NOW + timedelta(hours=1))
    assert not archive_daily(NOW + timedelta(days=1))
    assert path.read_bytes() == keep
    assert (root / "history.md").read_bytes() == old


def test_unknown_unchanged(root: Path) -> None:
    path = root / "current_status.md"
    data = b"## Unknown\n" + b"- 2020-01-01 unknown\n" * 100
    path.write_bytes(data)
    assert not sa.archive_status(root, NOW)
    assert path.read_bytes() == data
    assert not (root / "history.md").exists()
    data = (
        b"## Unknown project deadline 2020-01-01\ncontent\n"
        + b"## 2026-12-01\nnew\n" * 6
    )
    keep, old, _ = sa.plan(data, NOW.date())
    assert keep == data and not old


def test_protected_overflow_warning_only(root: Path) -> None:
    from team_harness.workspace_archive import watch_dir

    path = root / "current_status.md"
    data = b"## Fixed principles\n" + b"- protected\n" * 200 + fixture()
    path.write_bytes(data)
    assert not sa.archive_status(root, NOW)
    assert path.read_bytes() == data
    assert not (root / "history.md").exists()
    assert len((watch_dir() / "events.log").read_text().splitlines()) == 1


def test_concurrent_edit_skips_and_retry_no_duplicate(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = root / "current_status.md"
    data = fixture()
    path.write_bytes(data)
    original = sa._signature
    calls = 0

    def signature(p: Path) -> tuple[int, int, int, int]:
        nonlocal calls
        calls += 1
        if calls == 4:
            path.write_bytes(data + b"concurrent edit\n")
        return original(p)

    with monkeypatch.context() as patch:
        patch.setattr(sa, "_signature", signature)
        assert not sa.archive_status(root, NOW)
    assert path.read_bytes() == data + b"concurrent edit\n"
    # Concurrent additions to retained text must not duplicate archived records.
    assert sa.archive_status(root, NOW)
    history = (root / "history.md").read_bytes()
    assert history.count(b"status-archive:") == 1
    assert not sa.archive_status(root, NOW)
    assert (root / "history.md").read_bytes() == history


def test_dated_sections_and_multiline() -> None:
    data = "".join(f"## 2026-10-{i:02}\nentry {i}\n" for i in range(1, 20)).encode()
    keep, old, _ = sa.plan(data, NOW.date())
    assert b"entry 1\n" in old and b"entry 19\n" in keep
    assert Counter(data.splitlines()) == Counter(keep.splitlines()) + Counter(
        old.splitlines()
    )
    keep, old, _ = sa.plan(
        b"## Recent mistakes and lessons\n"
        + b"- 2020-01-01 old\n  continuation\n"
        + b"- 2026-12-01 new\n" * 5,
        NOW.date(),
    )
    assert b"  continuation\n" in old and b"continuation" not in keep


def test_dry_run_and_worker_excluded(root: Path) -> None:
    path = root / "current_status.md"
    path.write_bytes(fixture())
    assert sa.archive_status(root, NOW, dry_run=True)
    assert not (root / "history.md").exists()
    (root.parent / ".th_owner").write_text("worker")
    assert not archive_workspace(root.parent, NOW)
    assert path.read_bytes() == fixture()


def test_nested_protected_and_unknown_sections() -> None:
    data = (
        b"## Active work\n### 2020-01-01\n- preserve nested\n"
        b"## Recent decisions\n### Unknown\n" + b"- 2020-01-01 unknown nested\n" * 10
    )
    keep, old, _ = sa.plan(data, NOW.date())
    assert keep == data and not old
    data = (
        b"## 2020-01-01\n### Active work\n- keep protected\n"
        + b"## 2026-12-01\nnew\n" * 6
    )
    keep, old, _ = sa.plan(data, NOW.date())
    assert keep == data and not old


def test_worker_start_does_not_register_owner(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from team_harness import maintenance
    from team_harness.workspace_archive import watch_dir

    monkeypatch.delenv("TH_NO_MAINTENANCE", raising=False)
    monkeypatch.delenv("TH_ONCE", raising=False)
    monkeypatch.setenv("TH_ROLE", "worker")
    monkeypatch.setattr(maintenance.subprocess, "Popen", lambda *a, **kw: None)
    maintenance.start(root.parent)
    assert not (watch_dir() / "maintenance_owners.jsonl").exists()
    monkeypatch.setenv("TH_ROLE", "coordinator")
    maintenance.start(root.parent)
    assert maintenance.registered_owners() == {root.parent}
