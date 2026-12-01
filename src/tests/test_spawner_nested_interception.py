from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from team_harness.agents.spawner import spawn
from team_harness.agents.template import AgentTemplate
from team_harness.config import Config


async def _flush_exit():
    tasks = [
        task
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task()
        and task.get_coro().__qualname__.endswith("spawn.<locals>.record_exit")
    ]
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks), 10)


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["baseline", "direct", "shim"])
async def test_nested_worker_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.setenv("TH_NO_DAEMON", "1")
    monkeypatch.setenv("TH_NO_MAINTENANCE", "1")
    monkeypatch.setenv("TH_AUTO_RECALL", "0")
    monkeypatch.setenv("TH_OBSERVED_VERIFY", "0")
    monkeypatch.setenv("TH_SHIM_TIMEOUT", "2")
    for name in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID", "TH_SHIM", "TH_JOB_TASK"):
        monkeypatch.delenv(name, raising=False)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    job = tmp_path / "job"
    job.mkdir()
    for name in ("codex", "agy"):
        fake = bindir / name
        fake.write_text(
            '#!/bin/sh\nif [ "$1" = worker ]; then\n codex exec child\n agy -p child\n "$JOB_SCRIPT" "$JOB_DIR" --wait -- /bin/true\n exit 7\nfi\nexit 0\n'
        )
        fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{ROOT / 'shim'}:{bindir}:/usr/bin:/bin")
    extra = {"JOB_SCRIPT": str(ROOT / "scripts/th-job-start.sh"), "JOB_DIR": str(job)}
    if mode == "baseline":
        proc = await asyncio.create_subprocess_exec(
            str(bindir / "codex"),
            "worker",
            cwd=tmp_path,
            env={**os.environ, **extra, "TH_ROLE": "worker"},
            stdin=asyncio.subprocess.DEVNULL,
        )
        assert await proc.wait() == 7
    else:
        command = (
            ("codex", "worker") if mode == "shim" else (str(bindir / "codex"), "worker")
        )
        config = Config(
            agent_templates={"codex": AgentTemplate(command=command, model_flag=None)}
        )
        result = await spawn(
            "nested",
            "codex",
            "hello",
            tmp_path,
            config,
            tmp_path / "logs",
            extra_env=extra,
        )
        assert await result.proc.wait() == 7
        await _flush_exit()
    records = [
        json.loads(line)
        for line in (tmp_path / "watch/exec_pipeline.jsonl").read_text().splitlines()
    ]
    events = {r["event"]["event_id"]: r["event"] for r in records}
    counts = {
        route: sum(e["route"] == route for e in events.values())
        for route in ("spawner", "", "th_job_start")
    }
    print(f"mode={mode} counts={counts} tools={[e['tool'] for e in events.values()]}")
    assert counts == {
        "spawner": 0 if mode == "baseline" else 1,
        "": 2,
        "th_job_start": 1,
    }
    assert sorted(e["tool"] for e in events.values() if e["route"] == "") == [
        "agy",
        "codex",
    ]
    assert [
        r["event"]["exit_code"]
        for r in records
        if r["phase"] == "post" and r["event"]["route"] == "spawner"
    ] == ([] if mode == "baseline" else [7])
