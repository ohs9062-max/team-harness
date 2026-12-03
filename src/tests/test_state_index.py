from datetime import datetime
from datetime import timedelta
from datetime import UTC
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from typing import Any

import pytest

from team_harness import maintenance
from team_harness import state_index


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(state_index.proc_observer, "observe", lambda: [])
    wd = tmp_path / "watch"
    wd.mkdir()
    monkeypatch.setenv("TH_WATCH_DIR", str(wd))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return wd


def rows(wd: Path, sql: str):
    with sqlite3.connect(wd / "th.db") as db:
        return db.execute(sql).fetchall()


def test_unchanged_update_has_no_row_changes(
    env: Path, monkeypatch: pytest.MonkeyPatch
):
    (env / "events.log").write_text("2000-01-01 00:00:00 old\n")
    state_index.update([], maintenance=True)
    connect = sqlite3.connect
    changes = []

    class CountingConnection(sqlite3.Connection):
        def __exit__(self, *args: Any):
            changes.append(self.total_changes)
            return super().__exit__(*args)

    def counting_connect(*args: Any, **kwargs: Any):
        return connect(*args, factory=CountingConnection, **kwargs)

    monkeypatch.setattr(state_index.sqlite3, "connect", counting_connect)
    state_index.update([], maintenance=True)
    assert changes == [0]


def test_file_owner_and_invalid_observed_workspace_are_silent(
    env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
):
    monkeypatch.delenv("TH_ROLE", raising=False)
    owner = tmp_path / "owner.txt"
    owner.write_text("file")
    task = tmp_path / "task"
    task.mkdir()
    (task / ".th_owner").write_text(str(owner))
    (env / "tasks.txt").write_text(str(task))
    monkeypatch.setattr(
        "team_harness.observation_events.coordinator_workspace",
        lambda workspace, *args: workspace,
    )
    row = dict(
        pid=1,
        start="1",
        task=None,
        session_id=None,
        claude_pid=None,
        workspace=str(owner),
        kind="test",
        origin="test",
        worker_task=None,
        cmd="",
    )
    state_index.update([row])
    assert "Not a directory" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        (kind, kind)
        for kind in (
            "지시",
            "시작",
            "완료",
            "실패",
            "결정",
            "진단",
            "질문",
            "교훈",
            "실수",
        )
    ]
    + [
        ("결정: 내용", "결정"),
        ("실수/원인: 내용", "실수"),
        ("완료: 내용", "완료"),
        ("시작 (내용)", "시작"),
        ("원인: 내용", "진단"),
        ("승인됨", "지시"),
        ("지시: 내용", "지시"),
        ("채택 FAIL 내용", "실패"),
        ("채택 실패 내용", "실패"),
        ("결정적인 버그 수정 시작", "기타"),
        ("a" * 20 + "FAIL", "기타"),
    ],
)
def test_coord_log_kind(field: str, expected: str):
    assert state_index._coord_log_kind(f"2026-11-12 10:00 | {field}") == expected


def test_coord_log_kind_migration_once(env: Path):
    state_index.update([])
    with sqlite3.connect(env / "th.db") as db:
        db.execute("DELETE FROM meta WHERE key='coord_log_kind_version'")
        db.executemany(
            "INSERT INTO coord_log VALUES ('workspace', 'now', '기타', NULL, ?, ?)",
            [
                ("2026-11-12 10:00 | 결정: 내용", "one"),
                ("2026-11-12 10:00 | 결정적인 내용", "two"),
            ],
        )
    state_index.update([])
    assert rows(env, "SELECT kind FROM coord_log ORDER BY line_hash") == [
        ("결정",),
        ("기타",),
    ]
    with sqlite3.connect(env / "th.db") as db:
        db.execute("UPDATE coord_log SET kind='기타' WHERE line_hash='one'")
    state_index.update([])
    assert rows(env, "SELECT kind FROM coord_log ORDER BY line_hash") == [
        ("기타",),
        ("기타",),
    ]


def test_incremental_and_truncated(env: Path):
    log = env / "events.log"
    log.write_text("2000-01-01 00:00:00 old\n")
    state_index.update()
    future = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with log.open("a") as out:
        out.write(f"{future} " + "x" * 200 + "\n")
    state_index.update()
    state_index.update()
    assert len(rows(env, "select * from events")) == 1
    offset = rows(env, "select offset from ingest_state")[0][0]
    assert offset == log.stat().st_size
    log.write_text(f"{future} replacement\n")
    state_index.update()
    assert len(rows(env, "select * from events")) == 2


def test_failures_and_adoption(env: Path, tmp_path: Path):
    state_index.update()
    task = tmp_path / "task"
    task.mkdir()
    (env / "tasks.txt").write_text(str(task) + "\n")
    (task / "task.md").write_text("kind: code\ntask_key: hello\n")
    (task / "FAILED").write_text("quota exceeded")
    folder = tmp_path / "crosscheck"
    folder.mkdir()
    (folder / "crosscheck.json").write_text(
        json.dumps({"names": ["terra"], "claim": "claim"})
    )
    verifier = folder / "terra"
    verifier.mkdir()
    (verifier / "VERDICT.md").write_text("반례: 없음\nVERDICT: PASS\n")
    (env / "tasks.txt").write_text(str(task) + "\n" + str(verifier) + "\n")
    (verifier / "task.md").write_text("kind: code\n")
    state_index.update()
    state_index.update()
    assert rows(env, "select category from failures") == [("쿼터",)]
    assert rows(env, "select verdict, counterexample from adoptions") == [
        ("PASS", "없음")
    ]


def test_cli(env: Path):
    script = Path(__file__).resolve().parents[2] / "scripts/th-db.sh"
    runenv = dict(
        os.environ, TH_WATCH_DIR=str(env), HOME=str(env.parent), PYTHONPATH=""
    )
    assert subprocess.run(["bash", str(script), "update"], env=runenv).returncode == 0
    assert (
        subprocess.run(
            ["bash", str(script), "sql", "SELECT value FROM meta"],
            env=runenv,
            capture_output=True,
        ).returncode
        == 0
    )
    assert (
        subprocess.run(
            ["bash", str(script), "sql", "DELETE FROM meta"],
            env=runenv,
            capture_output=True,
        ).returncode
        != 0
    )
    assert (
        subprocess.run(
            ["bash", str(script), "sql", "WITH x AS (SELECT 1) DELETE FROM meta"],
            env=runenv,
            capture_output=True,
        ).returncode
        != 0
    )


def test_maintenance_isolated(env: Path, monkeypatch: pytest.MonkeyPatch):
    from team_harness import deployment
    from team_harness import docs_migrate
    from team_harness import loss_report
    from team_harness import workspace_archive

    called = []

    def fail():
        raise RuntimeError("failure")

    monkeypatch.setattr(state_index, "update", fail)
    monkeypatch.setattr(deployment, "auto_sync", lambda: called.append("deployment"))
    monkeypatch.setattr(loss_report, "daily", lambda now: called.append("report"))
    monkeypatch.setattr(
        workspace_archive, "archive_daily", lambda now: called.append("archive")
    )
    monkeypatch.setattr(docs_migrate, "watch", lambda **kw: called.append("documents"))
    maintenance.run_once()
    assert len(called) == 4
    monkeypatch.setenv("TH_STATE_DB", "0")
    monkeypatch.setattr(state_index, "update", lambda: pytest.fail("disabled"))
    maintenance.run_once()
    assert len(called) == 8


def test_retention_and_indexes(env: Path, monkeypatch: pytest.MonkeyPatch):
    state_index.update([])
    now = datetime.now(UTC)
    with sqlite3.connect(env / "th.db") as db:

        def add(pid: int, kind: str, days: int):
            stamp = (now - timedelta(days=days)).isoformat()
            db.execute(
                "INSERT INTO processes(pid,start,ended_at,kind) VALUES (?,?,?,?)",
                (pid, "start", stamp, kind),
            )

        add(1, "스크립트", 6)
        add(2, "스크립트", 8)
        for pid, kind in enumerate(state_index.WORKER_KINDS, 3):
            add(pid, kind, 8)
        add(6, "job", 91)
        old = (now - timedelta(days=31)).isoformat()
        db.executemany(
            "INSERT INTO observed_notices VALUES (?,?)",
            [("task:reused", old), ("pid:1:start", old), ("pid:2:start", old)],
        )
        assert state_index.prune(db, now)
        assert not state_index.prune(db, now + timedelta(hours=23))
        assert [
            row[0] for row in db.execute("SELECT pid FROM processes ORDER BY pid")
        ] == [1, 3, 4, 5]
        assert {
            row[0] for row in db.execute("SELECT identity FROM observed_notices")
        } == {"task:reused", "pid:1:start"}
        for table, expected in {
            "tasks": 2,
            "failures": 1,
            "events": 2,
            "coord_log": 1,
            "processes": 3,
            "sessions": 1,
        }.items():
            assert (
                len(
                    [
                        row
                        for row in db.execute(f"PRAGMA index_list({table})")
                        if row[1].startswith("idx_")
                    ]
                )
                == expected
            )
        monkeypatch.setenv("TH_DB_KEEP_AUX_DAYS", "5")
        assert state_index.prune(db, now + timedelta(days=1))
        assert (
            db.execute("SELECT count(*) FROM processes WHERE pid=1").fetchone()[0] == 0
        )


def test_cause_verdict_index_and_why(env: Path, tmp_path: Path):
    from team_harness import state_recall

    state_index.update([])
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.md").write_text("kind: code\n")
    (task / "REPORT.md").write_text("지시 원인: 반박 — 실제 원인 설정 (a.py:1)\n")
    (env / "tasks.txt").write_text(str(task) + "\n")
    state_index.update([])
    assert rows(env, "SELECT verdict FROM cause_verdicts") == [("반박",)]
    assert "지시 원인: 반박" in state_recall.why(str(task))
    (task / "REPORT.md").write_text("지시 원인: 지지\n")
    state_index.update([])
    assert rows(env, "SELECT verdict FROM cause_verdicts") == [("지지",)]
