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
    assert output.count("작업: /x/repo/_outputs/t1") == 1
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
    assert out.count("작업: " + base + "\n") == 1
    assert "채택 검증: 판정: FAIL · 반례: counter" in out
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


def test_k75_problem_kinds_and_failure_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(recall_hook.signal, "alarm", lambda seconds: 0)
    monkeypatch.setattr(sys, "argv", ["recall_hook", "events"])
    with sqlite3.connect(tmp_path / "th.db") as db:
        db.executescript(state_index.SCHEMA)
        db.execute("INSERT INTO tasks(task,state) VALUES('/repo/a','failed')")
        db.execute(
            "INSERT INTO failures(task,at,category,detail) VALUES('/repo/a','2026-12-07','검증 실패','- verify: [FAIL] 실제 원인')"
        )
    for notice in (
        "t | /repo/a | 자동 계속 | 소진 | -",
        "t | /repo/a | 완료 | 완료 | FAIL",
        "t | /repo/a | 관찰 종료 | 종료 | FAIL",
        "자동 독립 검증 시작 실패 — /repo/a: 오류",
    ):
        monkeypatch.setattr(sys, "stdin", io.StringIO(notice + "\n"))
        recall_hook.main()
        output = capsys.readouterr().out
        assert "실패 이유: 실제 원인" in output
        assert len(output.splitlines()) <= 7
    for notice in (
        "t | /repo/a | 완료 | 완료 | 대기",
        "t | /repo/a | 채택 검증 | PASS | -",
        "t | /repo/a | 손실 리포트 | 실패 | -",
    ):
        monkeypatch.setattr(sys, "stdin", io.StringIO(notice + "\n"))
        recall_hook.main()
        assert capsys.readouterr().out == notice + "\n"


def test_k75_similar_failures_prioritize_resolved_and_distinguish_causes() -> None:
    with sqlite3.connect(":memory:") as db:
        db.executescript(state_index.SCHEMA)
        db.executemany(
            "INSERT INTO tasks(task,state) VALUES (?,?)",
            [("/a", "failed"), ("/b", "verified"), ("/c", "failed")],
        )
        db.executemany(
            "INSERT INTO failures(task,at,category,detail) VALUES (?,datetime('now'),'검증 실패',?)",
            [
                ("/a", "- verify: [FAIL] 원인 하나"),
                ("/b", "- verify: [FAIL] 원인 하나"),
                ("/c", "- verify: [FAIL] 원인 둘"),
            ],
        )
        db.execute(
            "INSERT INTO coord_log(task,at,kind,text) VALUES('/a',datetime('now'),'결정','판단 기록')"
        )
        result = "\n".join(state_recall.notification_summary(db, "/a", ""))
        assert "유사 실패: /b · 해결됨" in result
        assert "유사 실패: /c" not in result
        assert "판단 기록" in result


def test_k75_real_adoption_notices_without_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(recall_hook.signal, "alarm", lambda seconds: 0)
    monkeypatch.setattr(sys, "argv", ["recall_hook", "events"])
    with sqlite3.connect(tmp_path / "th.db") as db:
        db.executescript(state_index.SCHEMA)
        for name in ("fail", "hold", "pass"):
            db.execute(
                "INSERT INTO tasks(task,state) VALUES (?, 'done')",
                (f"/repo/{name}/.th_adopt/terra",),
            )
            db.execute(
                "INSERT INTO adoptions(folder,verdict,counterexample,at) VALUES (?,?,?,?)",
                (f"/repo/{name}/.th_adopt", "DB판정", f"DB반례-{name}", "2026"),
            )
    fail = "2026-12-01 09:39 | repo/fail/.th_adopt/terra | 채택 검증 | 채택 검증 FAIL — 주장 | -"
    hold = "2026-12-02 14:20 | repo/hold/.th_adopt/terra | 채택 검증 | 채택 검증 보류 — 주장 | -"
    passed = "2026-12-03 14:20 | repo/pass/.th_adopt/terra | 채택 검증 | 채택 검증 PASS — FAIL 주장, 보류 반례 | -"
    for notice, name in ((fail, "fail"), (hold, "hold")):
        monkeypatch.setattr(sys, "stdin", io.StringIO(notice + "\n"))
        recall_hook.main()
        out = capsys.readouterr().out
        assert f"작업: /repo/{name}/.th_adopt/terra" in out
        assert f"판정: DB판정 · 반례: DB반례-{name}" in out
    monkeypatch.setattr(sys, "stdin", io.StringIO(passed + "\n"))
    recall_hook.main()
    assert capsys.readouterr().out == passed + "\n"
    monkeypatch.setattr(
        sys, "stdin", io.StringIO("\n".join((fail, passed, hold, fail)) + "\n")
    )
    recall_hook.main()
    out = capsys.readouterr().out
    assert out.count("작업: /repo/fail/.th_adopt/terra") == 1
    assert out.count("작업: /repo/hold/.th_adopt/terra") == 1
    assert "작업: /repo/pass" not in out


def test_k75_pass_mentions_do_not_attach_adoption_to_other_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(recall_hook.signal, "alarm", lambda seconds: 0)
    monkeypatch.setattr(sys, "argv", ["recall_hook", "events"])
    with sqlite3.connect(tmp_path / "th.db") as db:
        db.executescript(state_index.SCHEMA)
        db.execute("INSERT INTO tasks(task,state) VALUES('/repo/a','failed')")
        db.execute(
            "INSERT INTO adoptions(folder,verdict,counterexample,at) VALUES('/repo/a/.th_adopt','DB판정','DB반례','2026')"
        )
    notices = "t | /repo/a | 실패 | 오류\nt | /repo/a/.th_adopt/terra | 채택 검증 | 채택 검증 PASS — FAIL 주장과 보류 반례 | -\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(notices))
    recall_hook.main()
    out = capsys.readouterr().out
    assert "작업: /repo/a" in out
    assert "DB반례" not in out
