from datetime import datetime
from datetime import timedelta
from datetime import UTC
import os
from pathlib import Path
import sqlite3

import pytest

from team_harness import state_index
from team_harness.workspace_archive import archive_workspace


def test_archived_registered_worker_and_unregistered_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    watch = tmp_path / "home/.team-harness/watch"
    watch.mkdir(parents=True)
    monkeypatch.setenv("TH_WATCH_DIR", str(watch))
    monkeypatch.setenv("TH_SKIP_COORD_LOG", "1")
    monkeypatch.setenv("TH_OBSERVE", "1")
    owner = tmp_path / "owner"
    (owner / ".claude").mkdir(parents=True)
    task = owner / "_outputs/x_20261101"
    task.mkdir(parents=True)
    for name, value in (
        (".th_owner", str(owner)),
        ("DONE", "done\n"),
        ("VERIFIED", ""),
    ):
        (task / name).write_text(value)
    now = datetime.now(UTC)
    old = (now - timedelta(days=8)).timestamp()
    for path in [*task.iterdir(), task]:
        os.utime(path, (old, old))
    (watch / "tasks_done.txt").write_text(f"{task}\n")
    user_task = owner / "direct"
    user_task.mkdir()
    with sqlite3.connect(watch / "th.db") as db:
        db.executescript(state_index.SCHEMA)
        ended = (now - timedelta(days=2)).isoformat()
        for pid, origin, location in (
            (9876501, "worker", task),
            (9876502, "user", user_task),
        ):
            db.execute(
                "INSERT INTO processes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    pid,
                    "start",
                    ended,
                    ended,
                    ended,
                    "worker",
                    origin,
                    None,
                    str(owner),
                    str(location),
                    str(location),
                    "command",
                    "route",
                ),
            )
    archive_workspace(owner, now)
    state_index.update(observations=[], maintenance=True)
    lines = (owner / ".claude/inbox.md").read_text().splitlines()
    notices = [line for line in lines if "관찰 종료" in line]
    assert len([line for line in notices if "x_20261101" in line]) == 0, notices
    assert len([line for line in notices if "direct" in line]) == 1, notices


@pytest.mark.parametrize("pid", [101, 102])
def test_archived_alias_preserves_shim_reservation_and_new_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pid: int
) -> None:
    from team_harness import observation_events

    now = datetime.now(UTC)
    location = str(tmp_path / "old")
    db = sqlite3.connect(":memory:")
    db.executescript(state_index.SCHEMA)
    for ended in [now - timedelta(days=2) if pid == 101 else now]:
        db.execute(
            "INSERT INTO processes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                pid,
                "start",
                now.isoformat(),
                now.isoformat(),
                ended.isoformat(),
                "worker",
                "worker",
                None,
                str(tmp_path),
                location,
                location,
                "command",
                "route",
            ),
        )
    notices: list[str] = []
    monkeypatch.setattr(
        observation_events,
        "_append",
        lambda _owner, _route, message: notices.append(message),
    )
    monkeypatch.setattr(
        observation_events,
        "_shim_only_reservation",
        lambda _location, pid, _start, _has_pre: pid == 101,
    )
    observation_events.process_events(
        db, set(), now.isoformat(), {Path(location): now - timedelta(days=1)}
    )
    assert len(notices) == 1
    assert db.execute("SELECT count(*) FROM observed_notices").fetchone()[0] == 1
