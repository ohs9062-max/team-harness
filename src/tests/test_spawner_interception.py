"""Exercise the common spawner through each public worker-producing route."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from team_harness.agents.manager import AgentManager
from team_harness.agents.spawner import spawn
from team_harness.agents.template import AgentTemplate
from team_harness.config import Config
from team_harness.protocol.mode_c import TeamHarnessAgentRunner
from team_harness.tools import agent_tools
from team_harness.tracking.run_log import RunLogWriter
from team_harness.ui.console import SilentConsole


async def _flush_exit() -> None:
    tasks = [
        task
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task()
        and task.get_coro().__qualname__.endswith("spawn.<locals>.record_exit")
    ]
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks), 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["run_repl", "protocol", "sdk"])
async def test_spawner_route_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    watch = tmp_path / "watch"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TH_WATCH_DIR", str(watch))
    monkeypatch.setenv("TH_AUTO_RECALL", "0")
    monkeypatch.setenv("TH_OBSERVED_VERIFY", "0")
    monkeypatch.delenv("TH_EXEC_ID", raising=False)
    monkeypatch.delenv("TH_EXEC_EVENT_ID", raising=False)
    fake = tmp_path / "fake-codex"
    fake.write_text("#!/bin/sh\nexit 7\n")
    fake.chmod(0o755)
    logs = tmp_path / "logs"
    logs.mkdir()
    config = Config(
        agent_templates={"codex": AgentTemplate(command=(str(fake),), model_flag=None)}
    )
    if route == "run_repl":
        config.run_dir = logs
        config.cwd = str(tmp_path)
        config.worker_suffix = ""
        manager = AgentManager()
        run_log = RunLogWriter(
            run_id="matrix",
            run_dir=logs,
            provider=config.provider,
            model=config.model,
            api_base=config.api_base,
        )
        bindings = agent_tools.build_agent_tool_bindings(
            manager=manager,
            run_log=run_log,
            config=config,
            ui=SilentConsole(),
            allowed_types=["codex"],
        )
        spawn_agent = next(
            fn for schema, fn in bindings if schema["function"]["name"] == "spawn_agent"
        )
        agent_id = await spawn_agent(type="codex", prompt="test", cwd=str(tmp_path))
        rc = await manager.get(agent_id).proc.wait()
    elif route == "protocol":
        runner = TeamHarnessAgentRunner(config=config, log_dir=logs, verbose=False)
        result = await runner.run_agent(
            agent_type="codex", prompt="test", cwd=str(tmp_path), timeout_sec=10
        )
        rc = result.exit_code
    else:
        result = await spawn("sdk", "codex", "test", tmp_path, config, logs)
        rc = await result.proc.wait()
    await _flush_exit()
    records = [
        json.loads(line)
        for line in (watch / "exec_pipeline.jsonl").read_text().splitlines()
    ]
    events = {record["event"]["event_id"] for record in records}
    posts = [record["event"] for record in records if record["phase"] == "post"]
    assert rc == 7
    assert len(events) == 1
    assert {record["event"]["route"] for record in records} == {"spawner"}
    assert len(posts) == 1 and posts[0]["exit_code"] == 7
    cell = {"run_repl": "④ run/repl", "protocol": "⑤ protocol", "sdk": "⑥ SDK"}[route]
    print(f"\nPASS {cell}: event_count=1 route=spawner exit_code=7")
