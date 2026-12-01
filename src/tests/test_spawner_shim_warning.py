from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from team_harness.agents.spawner import spawn
from team_harness.agents.template import AgentTemplate
from team_harness.config import Config

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("quiet", [False, True])
async def test_spawner_matches_worker_shim_depth_and_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quiet: bool
) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    cli = bindir / "codex"
    cli.write_text('#!/bin/sh\nprintf "depth=%s\\n" "$TH_SHIM_DEPTH"\nexit 7\n')
    cli.chmod(0o755)
    for key in (
        "TH_EXEC_ID",
        "TH_EXEC_EVENT_ID",
        "TH_SHIM",
        "TH_JOB_TASK",
        "TH_IGNORE_QUOTA_LOCK",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in {
        "HOME": str(tmp_path),
        "TH_WATCH_DIR": str(tmp_path / "watch"),
        "TH_NO_DAEMON": "1",
        "TH_NO_MAINTENANCE": "1",
        "TH_AUTO_RECALL": "0",
        "TH_OBSERVED_VERIFY": "0",
        "TH_SHIM_DEPTH": "4",
        "TH_SHIM_MAX_DEPTH": "4",
        "TH_SHIM_TIMEOUT": "2",
        "PATH": f"{ROOT / 'shim'}:{bindir}:/usr/bin:/bin",
        "TH_ROLE": "worker",
        "TH_SHIM_QUIET": "1" if quiet else "0",
    }.items():
        monkeypatch.setenv(key, value)
    proc = await asyncio.create_subprocess_exec(
        "codex",
        "exec",
        "child",
        cwd=tmp_path,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=os.environ.copy(),
    )
    stdout, stderr = await proc.communicate()
    config = Config(
        agent_templates={
            "codex": AgentTemplate(command=("codex", "exec", "child"), model_flag=None)
        }
    )
    result = await spawn("probe", "codex", "hello", tmp_path, config, tmp_path / "logs")
    assert await result.proc.wait() == proc.returncode == 7
    assert (tmp_path / "logs/probe_stdout.log").read_bytes() == stdout == b"depth=5\n"
    assert (tmp_path / "logs/probe_stderr.log").read_bytes() == stderr
    assert (b"[th] " in stderr) is not quiet
    records = [
        json.loads(line)
        for line in (tmp_path / "watch/exec_pipeline.jsonl").read_text().splitlines()
    ]
    assert any(
        row["event"]["route"] == "spawner" and row["event"]["depth"] == 5
        for row in records
    )
    print(f"quiet={quiet} rc=7 stdout={stdout!r} stderr={stderr!r}")
