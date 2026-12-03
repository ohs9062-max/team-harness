import os
from pathlib import Path
import sqlite3
import subprocess
import time

import pytest

from team_harness import state_index
from team_harness import state_recall


@pytest.fixture
def indexed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))
    monkeypatch.setenv("TH_OBSERVE", "0")
    state_index.update()
    path = tmp_path / "th.db"
    task = str(tmp_path / "example")
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO tasks(task, task_key, state) VALUES (?, ?, ?)",
            (task, "example", "failed"),
        )
    old = time.time() - 60
    os.utime(path, (old, old))
    return path, task


def test_why_reads_stale_index_when_writer_busy(indexed: tuple[Path, str]) -> None:
    path, task = indexed
    with sqlite3.connect(path) as writer:
        writer.execute("BEGIN IMMEDIATE")
        result = state_recall.why(task)
        assert task in result
        assert "(색인 갱신 생략: 다른 프로세스가 갱신 중)" in result


def test_unlocked_index_is_updated(
    indexed: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, task = indexed
    calls = []
    original = state_recall.update

    def update() -> None:
        calls.append(True)
        original()

    monkeypatch.setattr(state_recall, "update", update)
    assert "색인 갱신 생략" not in state_recall.why(task)
    assert calls == [True]


def test_sql_reads_during_write_lock(indexed: tuple[Path, str]) -> None:
    path, task = indexed
    with sqlite3.connect(path) as writer:
        writer.execute("BEGIN IMMEDIATE")
        result = subprocess.run(
            ["bash", "scripts/th-db.sh", "sql", "SELECT task FROM tasks"],
            text=True,
            capture_output=True,
            check=True,
        )
    assert task in result.stdout
