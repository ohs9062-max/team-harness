from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from team_harness.agents.spawner import spawn
from team_harness.agents.template import AgentTemplate
from team_harness.config import Config

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("parent", [None, "TH_EXEC_ID", "TH_EXEC_EVENT_ID"])
@pytest.mark.parametrize("shim", [False, True])
@pytest.mark.parametrize("pre_failure", [False, True])
async def test_worker_observation_with_parent_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parent: str | None,
    shim: bool,
    pre_failure: bool,
) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    cli = bindir / "codex"
    cli.write_text("#!/bin/sh\nexit 7\n")
    cli.chmod(0o755)
    for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID", "TH_SHIM", "TH_JOB_TASK"):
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
    }.items():
        monkeypatch.setenv(key, value)
    if parent:
        monkeypatch.setenv(parent, "parent123")
    if pre_failure:

        def fail(*args: object, **kwargs: object) -> None:
            raise RuntimeError("pre failed")

        monkeypatch.setattr("team_harness.launch_pipeline.start_event", fail)
    command = ("codex" if shim else str(cli), "exec", "child")
    config = Config(
        agent_templates={"codex": AgentTemplate(command=command, model_flag=None)}
    )
    result = await spawn("probe", "codex", "test", tmp_path, config, tmp_path / "logs")
    assert await result.proc.wait() == 7
    tasks = [
        task
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task()
        and task.get_coro().__qualname__.endswith("spawn.<locals>.record_exit")
    ]
    if tasks:
        await asyncio.gather(*tasks)
    ledger = tmp_path / "watch/exec_pipeline.jsonl"
    rows = (
        [json.loads(line) for line in ledger.read_text().splitlines()]
        if ledger.exists()
        else []
    )
    events = {row["event"]["event_id"]: row["event"] for row in rows}
    expected = 0 if pre_failure and not shim else 1
    assert len(events) == expected
    if expected:
        assert next(iter(events.values()))["route"] == (
            "" if pre_failure else "spawner"
        )
    if not pre_failure:
        assert [
            row["event"]["exit_code"] for row in rows if row["phase"] == "post"
        ] == [7]
    stderr = (tmp_path / "logs/probe_stderr.log").read_text()
    assert ("[th] " in stderr) == shim
