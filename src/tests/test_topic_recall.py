from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

import pytest

from team_harness.state_recall import topic_history


def test_topic_history_boundaries_owner_and_tree(tmp_path: Path) -> None:
    db = sqlite3.connect(":memory:")
    db.executescript("""CREATE TABLE tasks(task,owner,task_key,state,updated_at,first_seen);
    CREATE TABLE attempts(task,started_at);
    CREATE TABLE adoptions(folder,verifier,claim,verdict,counterexample,at);
    CREATE TABLE coord_log(workspace,at,kind,task,text,line_hash);""")
    owner = tmp_path / "repo"
    owner.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    for index, name in enumerate(
        (
            "k78_first",
            "k78b_second",
            "ship_k78_last",
            "k780_other",
            "k7_old",
            "foreign_k78",
        )
    ):
        path = tmp_path / name
        path.mkdir()
        db.execute(
            "INSERT INTO tasks(task,owner,task_key,state,updated_at,first_seen) VALUES (?,?,?,?,?,?)",
            (
                str(path),
                str(other if name.startswith("foreign") else owner),
                name,
                "done",
                str(index),
                f"2026-12-{index + 1:02d}T00:00:00Z",
            ),
        )
    db.execute(
        "INSERT INTO adoptions VALUES (?,?,?,?,?,?)",
        (str(tmp_path / "k78b_second/.th_adopt"), "v", "", "FAIL", "잘못된 UTF-8", "1"),
    )
    db.execute(
        "INSERT INTO coord_log VALUES (?,?,?,?,?,?)",
        (str(owner), "1", "기타", "", "K78 판단", "x"),
    )
    result = "\n".join(topic_history(db, str(owner), "K78 어떻게 됐어?"))
    assert "ship_k78_last" in result and "k78b_second" in result
    assert "k780_other" not in result and "foreign_k78" not in result
    assert "잘못된 UTF-8" in result and "K78 판단" in result
    assert topic_history(db, str(owner), "이어서 진행해") == []
    task = tmp_path / "new"
    task.mkdir()
    (task / ".th_worktree").write_text(str(tmp_path / "tree"))
    (tmp_path / "k7_old/.th_worktree").write_text(str(tmp_path / "tree"))
    assert "k7_old" in "\n".join(topic_history(db, str(owner), "이어서", str(task)))
    (task / ".th_worktree").write_text(str(owner))
    (tmp_path / "k7_old/.th_worktree").write_text(str(owner))
    assert topic_history(db, str(owner), "이어서", str(task)) == []
    result = topic_history(db, str(owner), "K78")
    assert len(result) <= 8 and all(len(line) <= 300 for line in result)


def test_prompt_and_adopt_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    import argparse
    import os
    import subprocess

    from team_harness import crosscheck
    from team_harness import state_index

    owner = tmp_path / "owner"
    owner.mkdir()
    watch = tmp_path / "watch"
    watch.mkdir()
    task = tmp_path / "k78d_new"
    task.mkdir()
    (task / "task.md").write_text("# K78 후속\n")
    (task / ".th_owner").write_text(str(owner))
    old = tmp_path / "k78_previous"
    old.mkdir()
    with sqlite3.connect(watch / "th.db") as db:
        db.executescript(state_index.SCHEMA)
        db.execute(
            "INSERT INTO tasks(task,owner,task_key,state,updated_at) VALUES (?,?,?,?,?)",
            (str(old), str(owner), old.name, "done", "1"),
        )
        db.execute(
            "INSERT INTO adoptions VALUES (?,?,?,?,?,?)",
            (str(old / ".th_adopt"), "v", "", "FAIL", "counterexample", "1"),
        )
        db.execute(
            "INSERT INTO tasks(task,owner,task_key,state,updated_at) VALUES (?,?,?,?,?)",
            (str(task), str(owner), task.name, "done", "2"),
        )
        db.execute(
            "INSERT INTO adoptions VALUES (?,?,?,?,?,?)",
            (
                str(task / ".th_adopt"),
                "v",
                "",
                "FAIL",
                "own-example",
                "2026-12-08T01:00:00Z",
            ),
        )
    monkeypatch.setenv("TH_WATCH_DIR", str(watch))
    monkeypatch.setenv("TH_WORKSPACE", str(owner))
    monkeypatch.setenv("HOME", str(tmp_path))
    script = Path(__file__).resolve().parents[2] / "scripts/journal-hook.sh"
    env = os.environ.copy()
    env["CLAUDE_PROJECT_DIR"] = str(owner)

    def call(payload: str, environment: dict[str, str]) -> str:
        return subprocess.run(
            ["bash", str(script), "prompt"],
            input=payload,
            text=True,
            capture_output=True,
            env=environment,
            check=True,
        ).stdout

    assert "counterexample" in call('{"prompt":"K78 어떻게 됐어?"}', env)
    assert "counterexample" not in call("invalid", env)
    assert call('{"prompt":"K78"}', dict(env, TH_ROLE="worker")) == ""
    assert "counterexample" not in call(
        '{"prompt":"K78"}', dict(env, TH_AUTO_RECALL="0")
    )
    from team_harness.state_recall import launch_recall

    restart = launch_recall(str(task), task.name)
    assert "own-example" in restart
    assert "작업: k78d_new" not in restart
    real_run = subprocess.run

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        if str(cmd[0]).endswith("th-launch.sh"):
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(crosscheck.subprocess, "run", fake_run)
    source = tmp_path / "source"
    source.write_text("evidence")
    args = argparse.Namespace(
        folder=str(task), claim="K78", source=[str(source)], two=False, worker="codex"
    )
    assert crosscheck.adopt(args) == 0
    stderr = capsys.readouterr().err
    assert "counterexample" in stderr and "own-example" in stderr
    assert "own-example" not in (task / ".th_adopt/terra/task.md").read_text()
    assert "own-example" not in (task / ".th_adopt/crosscheck.json").read_text()
    assert "counterexample" not in (task / ".th_adopt/terra/task.md").read_text()
    assert "counterexample" not in (task / ".th_adopt/crosscheck.json").read_text()


def test_recall_unavailable_database_preserves_event_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import subprocess

    from team_harness import state_index
    from team_harness import state_recall

    watch = tmp_path / "watch"
    watch.mkdir()
    monkeypatch.setenv("TH_WATCH_DIR", str(watch))
    assert state_recall.topic_recall(str(tmp_path), "K78") == []
    dbpath = watch / "th.db"
    dbpath.write_bytes(b"not a database")
    assert state_recall.topic_recall(str(tmp_path), "K78") == []
    dbpath.unlink()
    with sqlite3.connect(dbpath) as db:
        db.executescript(state_index.SCHEMA)
    db = sqlite3.connect(dbpath)
    db.execute("BEGIN EXCLUSIVE")
    try:
        assert state_recall.topic_recall(str(tmp_path), "K78") == []
        script = Path(__file__).resolve().parents[2] / "scripts/th-env.sh"
        result = subprocess.run(
            [str(script), "-m", "team_harness.recall_hook", "events"],
            input="기존 사건\n",
            text=True,
            capture_output=True,
            env=os.environ.copy(),
            check=True,
        )
        assert result.stdout == "기존 사건\n"
    finally:
        db.rollback()
        db.close()


def test_topic_names_require_specificity_and_boundaries(tmp_path: Path) -> None:
    db = sqlite3.connect(":memory:")
    db.executescript("""CREATE TABLE tasks(task,owner,task_key,state,updated_at,first_seen);
    CREATE TABLE attempts(task,started_at);
    CREATE TABLE adoptions(folder,verifier,claim,verdict,counterexample,at);
    CREATE TABLE coord_log(workspace,at,kind,task,text,line_hash);""")
    for i, name in enumerate(("terra", "part3", "mapall_20261207", "xmapall_20261207")):
        db.execute(
            "INSERT INTO tasks(task,owner,task_key,state,updated_at,first_seen) VALUES (?,?,?,?,?,?)",
            (str(tmp_path / name), str(tmp_path), name, "done", str(i), None),
        )
    assert topic_history(db, str(tmp_path), "part3 terra 결과") == []
    result = "\n".join(topic_history(db, str(tmp_path), "mapall_20261207은?"))
    assert "작업: mapall_20261207" in result
    assert "xmapall_20261207" not in result
    assert topic_history(db, str(tmp_path), "prefix-mapall_20261207-extra") == []


def test_recent_judgment_prefers_first_body_topic_then_falls_back(
    tmp_path: Path,
) -> None:
    db = sqlite3.connect(":memory:")
    db.executescript("""CREATE TABLE tasks(task,owner,task_key,state,updated_at,first_seen);
    CREATE TABLE attempts(task,started_at);
    CREATE TABLE adoptions(folder,verifier,claim,verdict,counterexample,at);
    CREATE TABLE coord_log(workspace,at,kind,task,text,line_hash);""")
    for at, line in (
        ("1", "2026 | K99 | K78 본래 판단"),
        ("2", "2026 | 완료 | K74 원인 (K78 언급)"),
        ("3", "2026 | 완료 | K78b 후속 (K78 언급)"),
    ):
        db.execute(
            "INSERT INTO coord_log VALUES (?,?,?,?,?,?)",
            (str(tmp_path), at, "", "", line, at),
        )
    result = "\n".join(topic_history(db, str(tmp_path), "K78"))
    assert "K78 본래 판단" in result and "K78b 후속" not in result
    db.execute("DELETE FROM coord_log WHERE at='3'")
    db.execute("DELETE FROM coord_log WHERE at='1'")
    assert "K74 원인" in "\n".join(topic_history(db, str(tmp_path), "K78"))


def test_topic_history_orders_actual_start_times(tmp_path: Path) -> None:
    db = sqlite3.connect(":memory:")
    db.executescript("""CREATE TABLE tasks(task,owner,task_key,state,updated_at,first_seen);
    CREATE TABLE attempts(task,started_at);
    CREATE TABLE adoptions(folder,verifier,claim,verdict,counterexample,at);
    CREATE TABLE coord_log(workspace,at,kind,task,text,line_hash);""")
    for name, first in (
        ("k78a", "2026-12-08T01:00:00Z"),
        ("k78b", "2026-12-08T03:30:00.100+00:00"),
        ("k78c", None),
        ("k78d", "2026-12-07T00:00:00Z"),
    ):
        db.execute(
            "INSERT INTO tasks VALUES (?,?,?,?,?,?)",
            (str(tmp_path / name), str(tmp_path), name, "verified", "same", first),
        )
    db.executemany(
        "INSERT INTO attempts VALUES (?,?)",
        [
            (str(tmp_path / "k78a"), "2026-12-08T03:30:00Z"),
            (str(tmp_path / "k78a"), "2026-12-08T03:30:00.123+00:00"),
            (str(tmp_path / "k78d"), "2026-12-08T03:00:00.999+00:00"),
        ],
    )
    db.execute(
        "INSERT INTO adoptions VALUES (?,?,?,?,?,?)",
        (str(tmp_path / "k78a/.th_adopt"), "v", "", "PASS", "", "2026-12-08T00:25:00Z"),
    )
    lines = topic_history(db, str(tmp_path), "K78")
    assert lines[1:3] == [
        "작업: k78a · verified · 12-08 12:30",
        "작업: k78b · verified · 12-08 12:30",
    ]
    assert "채택: PASS · 반례: 없음 · 12-08 09:25" in lines
    assert topic_history(db, str(tmp_path), "K78c")[1:] == ["작업: k78c · verified"]
    assert (
        topic_history(db, str(tmp_path), "K78d")[1]
        == "작업: k78d · verified · 12-08 12:00"
    )

    db.execute(
        "UPDATE tasks SET first_seen=? WHERE task=?",
        ("2026-12-08T03:30:00.123Z", str(tmp_path / "k78b")),
    )
    assert topic_history(db, str(tmp_path), "K78")[1:3] == [
        "작업: k78a · verified · 12-08 12:30",
        "작업: k78b · verified · 12-08 12:30",
    ]


def test_topic_history_formats_invalid_adoption(tmp_path: Path) -> None:
    db = sqlite3.connect(":memory:")
    db.executescript("""CREATE TABLE tasks(task,owner,task_key,state,updated_at,first_seen);
    CREATE TABLE attempts(task,started_at);
    CREATE TABLE adoptions(folder,verifier,claim,verdict,counterexample,at);
    CREATE TABLE coord_log(workspace,at,kind,task,text,line_hash);""")
    task = tmp_path / "k78"
    db.execute(
        "INSERT INTO tasks VALUES (?,?,?,?,?,?)",
        (str(task), str(tmp_path), "k78", "verified", "", ""),
    )
    db.execute(
        "INSERT INTO adoptions VALUES (?,?,?,?,?,?)",
        (str(task / ".th_adopt"), "v", "", "INVALID", "판정문 형식 무효", ""),
    )
    assert "채택: 무효(판정문 형식) · 반례: 판정문 형식 무효" in topic_history(
        db, str(tmp_path), "K78"
    )


def test_own_verdicts_and_consecutive_duplicates(tmp_path: Path) -> None:
    db = sqlite3.connect(":memory:")
    db.executescript("""CREATE TABLE tasks(task,owner,task_key,state,updated_at,first_seen);
    CREATE TABLE attempts(task,started_at);
    CREATE TABLE adoptions(folder,verifier,claim,verdict,counterexample,at);
    CREATE TABLE coord_log(workspace,at,kind,task,text,line_hash);""")
    task = tmp_path / "k85_current"
    other = tmp_path / "k85_other"
    for path in (task, other):
        db.execute(
            "INSERT INTO tasks VALUES (?,?,?,?,?,?)",
            (str(path), str(tmp_path), path.name, "done", "", ""),
        )

    def add(path: Path, verdict: str, at: str) -> None:
        db.execute(
            "INSERT INTO adoptions VALUES (?,?,?,?,?,?)",
            (
                str(path / ".th_adopt"),
                "v",
                "",
                verdict,
                "counter",
                f"2026-12-08T{at}:00Z",
            ),
        )

    for at in ("10:35", "10:37", "10:38"):
        add(task, "FAIL", at)
    lines = topic_history(db, str(tmp_path), "이어서", str(task))
    assert sum("채택: FAIL" in line for line in lines) == 1
    assert not any("작업: k85_current" in line for line in lines)
    add(task, "PASS", "10:39")
    add(task, "FAIL", "10:40")
    add(other, "FAIL", "10:41")
    lines = topic_history(db, str(tmp_path), "K85", str(task))
    assert sum("채택: FAIL" in line for line in lines) == 2
    db.execute("DELETE FROM adoptions WHERE folder=?", (str(other / ".th_adopt"),))
    lines = topic_history(db, str(tmp_path), "K85", str(task))
    assert [
        "FAIL" if "FAIL" in line else "PASS"
        for line in lines
        if line.startswith("채택:")
    ] == ["FAIL", "PASS"]
