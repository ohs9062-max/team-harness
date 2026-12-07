from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sqlite3

import pytest

from team_harness.agents.spawner import spawn
from team_harness.agents.template import AgentTemplate
from team_harness.config import Config

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_max,child_max,ignore", [(10, 4, "0"), (4, 10, "1")])
@pytest.mark.usefixtures("quota_enabled")
async def test_child_environment_matches_shim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parent_max: int,
    child_max: int,
    ignore: str,
) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    cli = bindir / "codex"
    cli.write_text("#!/bin/sh\nexit 7\n")
    cli.chmod(0o755)
    watch = tmp_path / "child-watch"
    watch.mkdir()
    (watch / "quota_lock.codex").write_text("quota exhausted\n")
    for key, value in {
        "HOME": str(tmp_path),
        "TH_WATCH_DIR": str(tmp_path / "parent-watch"),
        "TH_NO_DAEMON": "1",
        "TH_NO_MAINTENANCE": "1",
        "TH_AUTO_RECALL": "0",
        "TH_OBSERVED_VERIFY": "0",
        "TH_SHIM_DEPTH": "4",
        "TH_SHIM_MAX_DEPTH": str(parent_max),
        "TH_IGNORE_QUOTA_LOCK": "1" if ignore == "0" else "0",
        "TH_ROLE": "coordinator",
        "TH_IGNORE_BUDGET": "1",
        "TH_CODEX_REASON": "parent reason",
        "TH_SHIM_QUIET": "0",
        "PATH": f"{ROOT / 'shim'}:{bindir}:/usr/bin:/bin",
    }.items():
        monkeypatch.setenv(key, value)
    child = {
        "TH_WATCH_DIR": str(watch),
        "TH_SHIM_MAX_DEPTH": str(child_max),
        "TH_IGNORE_QUOTA_LOCK": ignore,
        "TH_ROLE": "worker",
        "TH_CODEX_REASON": "",
        "CLAUDE_CODE_SESSION_ID": "child-session",
        "SECRET_FOR_TEST": "hidden-secret",
    }
    proc = await asyncio.create_subprocess_exec(
        "codex",
        "exec",
        "child",
        cwd=tmp_path,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **child, "TH_WORKSPACE": str(tmp_path)},
    )
    _, expected = await proc.communicate()
    config = Config(
        agent_templates={
            "codex": AgentTemplate(command=("codex", "exec", "child"), model_flag=None)
        }
    )
    result = await spawn(
        "probe", "codex", "hello", tmp_path, config, tmp_path / "logs", extra_env=child
    )
    assert await result.proc.wait() == proc.returncode == 7
    actual = (tmp_path / "logs/probe_stderr.log").read_bytes()
    assert actual == expected
    with sqlite3.connect(watch / "th.db") as db:
        rows = db.execute(
            "SELECT session_id, workspace, verdicts_json FROM shim_decisions ORDER BY rowid"
        ).fetchall()
    assert len(rows) == 2
    first, second = (json.loads(row[2]) for row in rows)
    for key in ("depth_exceeded", "quota_lock", "policy", "warnings"):
        assert first[key] == second[key]
    assert first["depth_exceeded"] == (5 > child_max)
    assert first["quota_lock"] == (ignore == "0")
    assert any(item["code"] == "kind" for item in first["policy"])
    assert all(row[:2] == ("child-session", str(tmp_path)) for row in rows)
    ledger = (watch / "exec_pipeline.jsonl").read_text()
    assert "hidden-secret" not in ledger
    records = [json.loads(line) for line in ledger.splitlines()]
    assert all("env" not in row["event"] for row in records)
    assert any(
        row["event"]["route"] == "spawner" and row["event"]["role"] == "worker"
        for row in records
    )
    print(
        f"parent_max={parent_max} child_max={child_max} quota={first['quota_lock']} depth={first['depth_exceeded']} stderr={actual!r}"
    )
