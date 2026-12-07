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
@pytest.mark.parametrize(
    ("agent", "cli"),
    [("antigravity", "agy"), ("alias_codex", "codex"), ("alias_claude", "claude")],
)
@pytest.mark.usefixtures("quota_enabled")
async def test_spawner_tool_matches_shim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str, cli: str
) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    executable = bindir / cli
    executable.write_text("#!/bin/sh\nexit 7\n")
    executable.chmod(0o755)
    watch = tmp_path / "watch"
    watch.mkdir()
    (watch / f"quota_lock.{cli}").write_text("quota exhausted\n")
    for key in (
        "TH_EXEC_ID",
        "TH_EXEC_EVENT_ID",
        "TH_SHIM",
        "TH_JOB_TASK",
        "TH_MAX_PARALLEL",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in {
        "HOME": str(tmp_path),
        "TH_WATCH_DIR": str(watch),
        "TH_NO_DAEMON": "1",
        "TH_NO_MAINTENANCE": "1",
        "TH_AUTO_RECALL": "0",
        "TH_OBSERVED_VERIFY": "0",
        "TH_SHIM_TIMEOUT": "2",
        "TH_ROLE": "worker",
        "TH_IGNORE_QUOTA_LOCK": "1",
        f"TH_MAX_PARALLEL_{cli.upper()}": "5",
        "PATH": f"{ROOT / 'shim'}:{bindir}:/usr/bin:/bin",
    }.items():
        monkeypatch.setenv(key, value)
    child = {"TH_IGNORE_QUOTA_LOCK": "0", f"TH_MAX_PARALLEL_{cli.upper()}": "0"}
    args = [cli, "exec", "child"] if cli == "codex" else [cli, "child"]
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=tmp_path,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **child, "TH_WORKSPACE": str(tmp_path)},
    )
    _, expected = await proc.communicate()
    config = Config(
        agent_templates={agent: AgentTemplate(command=tuple(args), model_flag=None)}
    )
    result = await spawn(
        "probe", agent, "hello", tmp_path, config, tmp_path / "logs", extra_env=child
    )
    assert await result.proc.wait() == proc.returncode == 7
    actual = (tmp_path / "logs/probe_stderr.log").read_bytes()
    with sqlite3.connect(watch / "th.db") as db:
        rows = db.execute(
            "SELECT tool, verdicts_json, would_block FROM shim_decisions ORDER BY rowid"
        ).fetchall()
    assert len(rows) == 2
    first, second = (json.loads(row[1]) for row in rows)
    print(
        f"{cli}: shim={rows[0][0]}, {first}, block={rows[0][2]}, stderr={expected!r}; spawner={rows[1][0]}, {second}, block={rows[1][2]}, stderr={actual!r}"
    )
    assert rows[0][0] == rows[1][0] == cli
    assert first["quota_lock"] and first["policy"]
    assert first["quota_lock"] == second["quota_lock"]
    assert [p["code"] for p in first["policy"]] == [p["code"] for p in second["policy"]]
    assert first["warnings"] == second["warnings"]
    assert rows[0][2] == rows[1][2] == 1
    assert b"quota lock active" in expected and b"quota lock active" in actual
    assert b"TH_MAX_PARALLEL=" in expected and b"TH_MAX_PARALLEL=" in actual
