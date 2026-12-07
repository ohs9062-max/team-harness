import asyncio
import io
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from team_harness import harness
from team_harness import recall_hook
from team_harness import state_index
from team_harness import state_recall


def test_recall_and_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))
    (tmp_path / "bad").mkdir()
    db_path = tmp_path / "th.db"
    with sqlite3.connect(db_path) as db:
        db.executescript(state_index.SCHEMA)
        for name, state in [
            ("bad", "failed"),
            ("ok", "verified"),
            ("later", "verify_failed"),
        ]:
            task = str(tmp_path / name)
            db.execute(
                "INSERT INTO tasks(task,owner,task_key,state) VALUES(?,?,?,?)",
                (task, str(tmp_path), name, state),
            )
            db.execute(
                "INSERT INTO attempts(task,attempt,result) VALUES(?,1,'failed')",
                (task,),
            )
            db.execute(
                "INSERT INTO failures(task,attempt,at,category,detail) VALUES(?,1,datetime('now'),'error','cause')",
                (task,),
            )
        db.execute(
            "INSERT INTO attempts(task,attempt,result) VALUES(?,2,'verified')",
            (str(tmp_path / "later"),),
        )
        db.execute(
            "INSERT INTO processes(pid,task,last_seen) VALUES(123,?,datetime('now'))",
            (str(tmp_path / "bad"),),
        )
    monkeypatch.setattr(sys, "argv", ["recall", "recent", str(tmp_path)])
    state_recall.main()
    output = capsys.readouterr().out
    assert "/bad" in output and "/ok" not in output and "/later" not in output
    assert "cause" in state_recall.launch_recall(str(tmp_path / "bad"))
    monkeypatch.setattr(harness, "build_agent_tool_bindings", lambda **kwargs: [])
    monkeypatch.setattr(harness, "build_fs_tool_bindings", lambda **kwargs: [])
    monkeypatch.setattr(harness, "build_todo_tool_bindings", lambda **kwargs: [])
    placeholder: Any = None
    config: Any = SimpleNamespace(cwd=str(tmp_path))
    registry = harness._build_registry(
        allowed_types=[],
        manager=placeholder,
        run_log=placeholder,
        config=config,
        ui=placeholder,
        run_dir=tmp_path,
    )

    async def check():
        assert "cause" in await registry.execute("task_history", {"target": "bad"})
        assert "cause" in await registry.execute("task_history", {"target": "123"})
        assert "bad" in await registry.execute(
            "task_history", {"sql": "SELECT task_key FROM tasks"}
        )
        assert "ERROR" in await registry.execute(
            "task_history", {"sql": "DELETE FROM tasks"}
        )
        result = await registry.execute(
            "task_history",
            {
                "sql": "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<300) SELECT x FROM n"
            },
        )
        assert len(result.splitlines()) == 201
        db_path.unlink()
        assert "없습니다" in await registry.execute("task_history", {"target": "bad"})

    asyncio.run(check())


def test_worktree_normalization(tmp_path: Path) -> None:
    root = tmp_path / "main"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        ],
        check=True,
    )
    worktree = tmp_path / "wt"
    subprocess.run(
        ["git", "-C", str(root), "worktree", "add", "-q", "--detach", str(worktree)],
        check=True,
    )
    (worktree / "sub").mkdir()
    assert state_recall.normalize_workspace(str(worktree / "sub")) == str(root)
    assert state_recall.normalize_workspace(str(tmp_path)) == str(tmp_path)


def test_events_recall_uses_specific_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(recall_hook.signal, "alarm", lambda seconds: 0)
    db_path = tmp_path / "th.db"
    with sqlite3.connect(db_path) as db:
        db.executescript(state_index.SCHEMA)
        for task in ("/x/repo", "/x/repo/_outputs/t1"):
            db.execute("INSERT INTO tasks(task, state) VALUES (?, ?)", (task, "failed"))
    monkeypatch.setattr(sys, "argv", ["recall_hook", "events"])
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            "time | repo/_outputs/t1 | 실패 | detail\ntime | /x/repo/_outputs/t1 | 실패 | detail\n"
        ),
    )
    recall_hook.main()
    output = capsys.readouterr().out
    assert output.count("작업: /x/repo/_outputs/t1") == 2
    assert "작업: /x/repo\n" not in output


def test_launch_recall_omits_missing_pytest_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))
    missing = tmp_path / "pytest-of-test" / "pytest-15" / "robot3" / "task"
    with sqlite3.connect(tmp_path / "th.db") as db:
        db.executescript(state_index.SCHEMA)
        db.execute(
            "INSERT INTO tasks(task,task_key) VALUES(?,?)",
            (str(missing), "adopt_terra"),
        )
        db.execute(
            "INSERT INTO attempts(task,attempt,result) VALUES(?,1,'done')",
            (str(missing),),
        )
    assert state_recall.launch_recall(str(tmp_path / "actual"), "adopt_terra") == ""


def test_problem_events_readonly_and_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(recall_hook.signal, "alarm", lambda seconds: 0)
    base = "/repo/task"
    with sqlite3.connect(tmp_path / "th.db") as db:
        db.executescript(state_index.SCHEMA)
        db.executemany(
            "INSERT INTO tasks(task,state) VALUES (?, 'failed')",
            [(base,), (base + "/.th_adopt/terra",), ("/other/task2",)],
        )
        db.execute(
            "INSERT INTO adoptions(folder,verdict,counterexample,at) VALUES (?,?,?,?)",
            (base + "/.th_adopt", "FAIL", "counter", "2026"),
        )
    lines = [
        f"t | {base} | 실패 | x",
        f"t | {base}/.th_adopt/terra | 채택 검증 | 채택 검증 보류 | x",
        f"t | {base} | 중단 | x",
        f"t | {base} | 완료 | 실패",
        f"t | {base} | 채택 검증 | 채택 검증 PASS | 실패",
        "t | /repo/task2 | 실패 | x",
    ]
    monkeypatch.setattr(sys, "argv", ["recall_hook", "events"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(lines) + "\n"))
    recall_hook.main()
    out = capsys.readouterr().out
    assert out.count("작업: " + base + "\n") == 2
    assert "채택 검증: FAIL · 반례: counter" in out
    assert all(len(line) <= 300 for line in out.splitlines() if line not in lines)
    assert all(line in out for line in lines)


def test_problem_events_ambiguous_missing_corrupt_and_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(recall_hook.signal, "alarm", lambda seconds: 0)
    monkeypatch.setattr(sys, "argv", ["recall_hook", "events"])
    line = "t | task | 실패 | detail\n"

    def run() -> str:
        monkeypatch.setattr(sys, "stdin", io.StringIO(line))
        recall_hook.main()
        return capsys.readouterr().out

    assert run() == line
    path = tmp_path / "th.db"
    path.write_bytes(b"bad db")
    assert run() == line
    path.unlink()
    with sqlite3.connect(path) as db:
        db.executescript(state_index.SCHEMA)
        db.executemany(
            "INSERT INTO tasks(task,state) VALUES (?, 'failed')",
            [("/a/task",), ("/b/task",)],
        )
    assert run() == line
    with sqlite3.connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(sys, "stdin", io.StringIO("t | /a/task | 중단 | x\n"))
        recall_hook.main()
        assert "작업: /a/task" in capsys.readouterr().out
        db.rollback()


def test_problem_events_large_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    import time

    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(recall_hook.signal, "alarm", lambda seconds: 0)
    monkeypatch.setattr(sys, "argv", ["recall_hook", "events"])
    monkeypatch.setattr(
        sys, "stdin", io.StringIO("t | /repo/task1499 | 검증 실패 | x\n")
    )
    with sqlite3.connect(tmp_path / "th.db") as db:
        db.executescript(state_index.SCHEMA)
        db.executemany(
            "INSERT INTO tasks(task,state) VALUES (?, 'failed')",
            [(f"/repo/task{i}",) for i in range(1500)],
        )
    start = time.monotonic()
    recall_hook.main()
    assert time.monotonic() - start < 1
    assert "작업: /repo/task1499" in capsys.readouterr().out
