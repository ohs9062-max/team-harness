import json
from pathlib import Path

import pytest

from team_harness import maintenance


def test_owner_registration_is_deduplicated_and_tolerates_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = tmp_path / "watch"
    watch.mkdir()
    monkeypatch.setenv("TH_WATCH_DIR", str(watch))
    monkeypatch.delenv("TH_NO_MAINTENANCE")
    monkeypatch.delenv("TH_ONCE", raising=False)
    monkeypatch.setattr(maintenance.subprocess, "Popen", lambda *a, **kw: None)
    owner = tmp_path / "owner"
    registry = watch / "maintenance_owners.jsonl"
    # A truncated final row must not swallow the following valid registration.
    registry.write_text('\n{broken\nnull\n42\n{}\n""\n"\\u0000"\n"truncated')
    maintenance.start(owner)
    first = registry.read_text()
    maintenance.start(owner / ".")
    assert registry.read_text() == first
    assert maintenance.registered_owners() == {owner}
    assert first.splitlines()[-1] == json.dumps(str(owner))


def test_registered_owners_uses_requested_watch_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    owner = tmp_path / "owner"
    (other / "maintenance_owners.jsonl").write_text(json.dumps(str(owner)) + "\n")
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "default"))
    assert maintenance.registered_owners(other) == {owner}
    assert maintenance.registered_owners() == set()


def test_maintenance_error_does_not_skip_other_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from team_harness import deployment
    from team_harness import docs_migrate
    from team_harness import loss_report
    from team_harness import workspace_archive

    directory = tmp_path / "watch"
    directory.mkdir()
    monkeypatch.setenv("TH_WATCH_DIR", str(directory))
    calls = []

    def fail():
        raise OSError("unavailable")

    monkeypatch.setattr(deployment, "auto_sync", fail)
    monkeypatch.setattr(loss_report, "daily", lambda now: calls.append("report"))
    monkeypatch.setattr(
        workspace_archive, "archive_daily", lambda now: calls.append("archive")
    )
    monkeypatch.setattr(docs_migrate, "watch", lambda **kw: calls.append("documents"))
    maintenance.run_once()
    assert calls == ["report", "archive", "documents"]
    assert "deployment failed: unavailable" in (directory / "events.log").read_text()


def test_copied_database_guard_and_legacy_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import sqlite3

    from team_harness import state_index

    original = tmp_path / "original"
    copy = tmp_path / "copy"
    original.mkdir()
    copy.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TH_WATCH_DIR", str(original))
    state_index.update([])
    with sqlite3.connect(original / "th.db") as db:
        assert db.execute(
            "SELECT value FROM meta WHERE key='watch_dir_realpath'"
        ).fetchone() == (str(original.resolve()),)
        db.execute(
            "INSERT INTO processes(pid,start,ended_at) VALUES (1,'s','2026-01-01')"
        )
    with sqlite3.connect(original / "th.db") as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    shutil.copy2(original / "th.db", copy / "th.db")
    monkeypatch.setenv("TH_WATCH_DIR", str(copy))
    maintenance.run_once()
    maintenance.run_once()
    assert (copy / "maintenance.log").read_text().count("copied state database") == 1
    with sqlite3.connect(copy / "th.db") as db:
        assert state_index.copied_database(db, copy)
        db.execute("DELETE FROM meta WHERE key='watch_dir_realpath'")
    maintenance.run_once()
    with sqlite3.connect(copy / "th.db") as db:
        assert state_index.copied_database(db, copy)
        assert (
            db.execute(
                "SELECT value FROM meta WHERE key='watch_dir_realpath'"
            ).fetchone()
            is None
        )
    link = tmp_path / "link"
    link.symlink_to(original, target_is_directory=True)
    with sqlite3.connect(original / "th.db") as db:
        assert not state_index.copied_database(db, link)
        db.execute("DELETE FROM meta WHERE key='watch_dir_realpath'")
    (original / "tasks.txt").write_text(str(tmp_path / "task") + "\n")
    monkeypatch.setenv("TH_WATCH_DIR", str(link))
    state_index.update([])
    with sqlite3.connect(original / "th.db") as db:
        assert db.execute(
            "SELECT value FROM meta WHERE key='watch_dir_realpath'"
        ).fetchone() == (str(original.resolve()),)


def test_copy_blocks_every_maintenance_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from team_harness import deployment
    from team_harness import docs_migrate
    from team_harness import loss_report
    from team_harness import registry_hygiene
    from team_harness import state_index
    from team_harness import unread
    from team_harness import workspace_archive

    original = tmp_path / "original"
    copy = tmp_path / "copy"
    original.mkdir()
    copy.mkdir()
    monkeypatch.setenv("TH_WATCH_DIR", str(copy))
    with sqlite3.connect(copy / "th.db") as db:
        db.executescript(state_index.SCHEMA)
        db.execute("INSERT INTO meta VALUES ('watch_dir_realpath',?)", (str(original),))
    calls: list[str] = []
    monkeypatch.setattr(state_index, "update", lambda **kw: calls.append("index"))
    monkeypatch.setattr(registry_hygiene, "clean", lambda *a: calls.append("registry"))
    monkeypatch.setattr(unread, "clean_unread", lambda *a: calls.append("unread"))
    monkeypatch.setattr(deployment, "auto_sync", lambda: calls.append("deployment"))
    monkeypatch.setattr(loss_report, "daily", lambda *a: calls.append("report"))
    monkeypatch.setattr(
        workspace_archive, "archive_daily", lambda *a: calls.append("archive")
    )
    monkeypatch.setattr(docs_migrate, "watch", lambda **kw: calls.append("documents"))
    maintenance.run_once()
    assert calls == []


@pytest.mark.parametrize("scenario", ["default", "other", "default_foreign"])
def test_database_inspection_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    import sqlite3

    from team_harness import deployment
    from team_harness import docs_migrate
    from team_harness import loss_report
    from team_harness import registry_hygiene
    from team_harness import state_index
    from team_harness import unread
    from team_harness import workspace_archive

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("TH_WATCH_DIR", raising=False)
    directory = tmp_path / ".team-harness" / "watch"
    if scenario == "other":
        directory = tmp_path / "other"
        monkeypatch.setenv("TH_WATCH_DIR", str(directory))
    directory.mkdir(parents=True)
    if scenario == "default_foreign":
        with sqlite3.connect(directory / "th.db") as db:
            db.executescript(state_index.SCHEMA)
            db.execute(
                "INSERT INTO meta VALUES ('watch_dir_realpath', ?)",
                (str(tmp_path / "foreign"),),
            )
    else:
        (directory / "th.db").write_text("broken database")
    calls: list[str] = []
    monkeypatch.setattr(registry_hygiene, "clean", lambda *a: calls.append("registry"))
    monkeypatch.setattr(unread, "clean_unread", lambda *a: calls.append("unread"))
    monkeypatch.setattr(deployment, "auto_sync", lambda: calls.append("deployment"))
    monkeypatch.setattr(loss_report, "daily", lambda *a: calls.append("report"))
    monkeypatch.setattr(
        workspace_archive, "archive_daily", lambda *a: calls.append("archive")
    )
    monkeypatch.setattr(docs_migrate, "watch", lambda **kw: calls.append("documents"))
    maintenance.run_once()
    assert calls == (
        ["registry", "unread", "deployment", "report", "archive", "documents"]
        if scenario == "default"
        else []
    )
