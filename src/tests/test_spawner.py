# pyright: reportMissingParameterType=false

import asyncio

import pytest

from team_harness.agents.spawner import spawn
from team_harness.agents.template import AgentTemplate
from team_harness.config import Config
from team_harness.coordinator_zone import WORKER_PROMPT_HEADER
from tests.helpers import fake_agent_template


@pytest.mark.asyncio
async def test_spawn_creates_logs_and_uses_devnull(tmp_path):
    log_dir = tmp_path / "logs"
    config = Config(agent_templates={"codex": fake_agent_template()})

    proc = await spawn(
        agent_id="agent_test",
        agent_type="codex",
        prompt="hello",
        cwd=tmp_path,
        config=config,
        log_dir=log_dir,
    )
    await asyncio.wait_for(proc.proc.wait(), 2)

    assert proc.proc.stdin is None
    assert (log_dir / "agent_test_stdout.log").read_text().strip() == (
        f"{WORKER_PROMPT_HEADER}\n\nhello"
    )
    assert (log_dir / "agent_test_stderr.log").exists()


# ---------------------------------------------------------------------------
# default_model + model_env_vars injection
# ---------------------------------------------------------------------------


def _write_env_dump_script(path):
    """Write a small shell script that dumps its ANTHROPIC_*/CODEX_*/
    LLM_*/OPENROUTER_*/PROVIDER_* env vars to the file named by $ENV_DUMP.
    Used to assert what env the spawner actually passes to the child
    process."""

    path.write_text(
        "#!/bin/sh\n"
        'printenv | grep -E "^(ANTHROPIC_|CODEX_|LLM_|OPENROUTER_|PROVIDER_)" '
        '> "$ENV_DUMP" || true\n'
        "exit 0\n"
    )
    path.chmod(0o755)


def _parse_env_dump(env_dump_path) -> dict[str, str]:
    return {
        line.split("=", 1)[0]: line.split("=", 1)[1]
        for line in env_dump_path.read_text(encoding="utf-8").splitlines()
        if "=" in line
    }


@pytest.mark.asyncio
async def test_spawn_blocks_ambient_image_permission_unless_explicitly_forwarded(
    tmp_path, monkeypatch
):
    fake_worker = tmp_path / "fake-worker"
    fake_worker.write_text("""#!/bin/sh
printf '%s' "$TH_ALLOW_IMAGES" > "$IMAGE_PERMISSION_DUMP"
""")
    fake_worker.chmod(0o755)
    dump = tmp_path / "permission.txt"
    config = Config(
        agent_templates={
            "codex": AgentTemplate(command=(str(fake_worker),), model_flag=None)
        }
    )
    monkeypatch.setenv("TH_ALLOW_IMAGES", "1")

    blocked = await spawn(
        agent_id="blocked",
        agent_type="codex",
        prompt="hello",
        cwd=tmp_path,
        config=config,
        log_dir=tmp_path / "logs",
        extra_env={"IMAGE_PERMISSION_DUMP": str(dump)},
    )
    await asyncio.wait_for(blocked.proc.wait(), 2)
    assert dump.read_text(encoding="utf-8") == "0"

    allowed = await spawn(
        agent_id="allowed",
        agent_type="codex",
        prompt="hello",
        cwd=tmp_path,
        config=config,
        log_dir=tmp_path / "logs",
        extra_env={"IMAGE_PERMISSION_DUMP": str(dump), "TH_ALLOW_IMAGES": "1"},
    )
    await asyncio.wait_for(allowed.proc.wait(), 2)
    assert dump.read_text(encoding="utf-8") == "1"


@pytest.mark.asyncio
async def test_spawn_always_marks_child_as_worker(tmp_path):
    fake_worker = tmp_path / "fake-worker"
    fake_worker.write_text(
        '#!/bin/sh\nprintf "%s" "$TH_ROLE" > "$ROLE_DUMP"\n', encoding="utf-8"
    )
    fake_worker.chmod(0o755)
    dump = tmp_path / "role.txt"
    config = Config(
        agent_templates={
            "codex": AgentTemplate(command=(str(fake_worker),), model_flag=None)
        }
    )

    result = await spawn(
        agent_id="worker_role",
        agent_type="codex",
        prompt="hello",
        cwd=tmp_path,
        config=config,
        log_dir=tmp_path / "logs",
        extra_env={"ROLE_DUMP": str(dump), "TH_ROLE": "coordinator"},
    )
    await asyncio.wait_for(result.proc.wait(), 2)

    assert dump.read_text(encoding="utf-8") == "worker"


@pytest.mark.asyncio
async def test_spawn_default_model_injected_as_model_flag(tmp_path):
    """A template with `default_model` gets the flag appended automatically
    when the caller does not pass an explicit `model=`."""

    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGV_DUMP"\nexit 0\n')
    fake_codex.chmod(0o755)
    argv_dump = tmp_path / "argv.txt"

    config = Config(
        agent_templates={
            "codex": AgentTemplate(
                command=(str(fake_codex),),
                model_flag="--model",
                default_model="gpt-5.5",
            )
        }
    )
    result = await spawn(
        agent_id="agent_codex",
        agent_type="codex",
        prompt="hello",
        cwd=tmp_path,
        config=config,
        log_dir=tmp_path / "logs",
        extra_env={"ARGV_DUMP": str(argv_dump)},
    )
    await asyncio.wait_for(result.proc.wait(), 2)

    argv = argv_dump.read_text(encoding="utf-8").splitlines()
    assert "--model" in argv
    assert "gpt-5.5" in argv
    assert argv[argv.index("--model") + 1] == "gpt-5.5"


@pytest.mark.asyncio
async def test_spawn_explicit_model_overrides_default(tmp_path):
    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGV_DUMP"\nexit 0\n')
    fake_codex.chmod(0o755)
    argv_dump = tmp_path / "argv.txt"

    config = Config(
        agent_templates={
            "codex": AgentTemplate(
                command=(str(fake_codex),),
                model_flag="--model",
                default_model="gpt-5.5",
            )
        }
    )
    result = await spawn(
        agent_id="agent_codex",
        agent_type="codex",
        prompt="hello",
        cwd=tmp_path,
        config=config,
        log_dir=tmp_path / "logs",
        extra_env={"ARGV_DUMP": str(argv_dump)},
        model="gpt-5.5-mini",
    )
    await asyncio.wait_for(result.proc.wait(), 2)

    argv = argv_dump.read_text(encoding="utf-8").splitlines()
    assert "gpt-5.5-mini" in argv
    assert "gpt-5.5" not in argv


@pytest.mark.asyncio
async def test_spawn_claude_template_sets_three_env_vars(tmp_path, monkeypatch):
    """A claude template with default_model set must inject the three
    'main model' env vars into the child process. The two haiku-related
    vars must NOT be set by the template."""

    # Start with a clean slate so we can assert "not set".
    monkeypatch.delenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", raising=False)
    monkeypatch.delenv("ANTHROPIC_SMALL_FAST_MODEL", raising=False)

    fake_claude = tmp_path / "fake-claude"
    _write_env_dump_script(fake_claude)
    env_dump = tmp_path / "env.txt"

    config = Config(
        agent_templates={
            "claude": AgentTemplate(
                command=(str(fake_claude),),
                model_flag="--model",
                default_model="claude-opus-4-6",
                model_env_vars=(
                    "ANTHROPIC_MODEL",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL",
                    "ANTHROPIC_DEFAULT_OPUS_MODEL",
                ),
            )
        }
    )
    result = await spawn(
        agent_id="agent_claude",
        agent_type="claude",
        prompt="hello",
        cwd=tmp_path,
        config=config,
        log_dir=tmp_path / "logs",
        extra_env={"ENV_DUMP": str(env_dump)},
    )
    await asyncio.wait_for(result.proc.wait(), 2)

    dumped = {
        line.split("=", 1)[0]: line.split("=", 1)[1]
        for line in env_dump.read_text(encoding="utf-8").splitlines()
        if "=" in line
    }
    assert dumped.get("ANTHROPIC_MODEL") == "claude-opus-4-6"
    assert dumped.get("ANTHROPIC_DEFAULT_SONNET_MODEL") == "claude-opus-4-6"
    assert dumped.get("ANTHROPIC_DEFAULT_OPUS_MODEL") == "claude-opus-4-6"
    # The two haiku-related vars must NOT be set by the template.
    assert "ANTHROPIC_DEFAULT_HAIKU_MODEL" not in dumped
    assert "ANTHROPIC_SMALL_FAST_MODEL" not in dumped


@pytest.mark.asyncio
async def test_spawn_claude_inherits_parent_haiku_var_unchanged(tmp_path, monkeypatch):
    """If the parent environment already has a user-set haiku var, it
    must pass through to the child unchanged. We respect the user; we
    just don't actively override."""

    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "user-haiku-model")

    fake_claude = tmp_path / "fake-claude"
    _write_env_dump_script(fake_claude)
    env_dump = tmp_path / "env.txt"

    config = Config(
        agent_templates={
            "claude": AgentTemplate(
                command=(str(fake_claude),),
                model_flag="--model",
                default_model="claude-sonnet-4-6",
                model_env_vars=("ANTHROPIC_MODEL",),
            )
        }
    )
    result = await spawn(
        agent_id="agent_claude",
        agent_type="claude",
        prompt="hi",
        cwd=tmp_path,
        config=config,
        log_dir=tmp_path / "logs",
        extra_env={"ENV_DUMP": str(env_dump)},
    )
    await asyncio.wait_for(result.proc.wait(), 2)

    dumped = {
        line.split("=", 1)[0]: line.split("=", 1)[1]
        for line in env_dump.read_text(encoding="utf-8").splitlines()
        if "=" in line
    }
    # Template sets this.
    assert dumped.get("ANTHROPIC_MODEL") == "claude-sonnet-4-6"
    # User's parent-env haiku var flows through untouched.
    assert dumped.get("ANTHROPIC_DEFAULT_HAIKU_MODEL") == "user-haiku-model"


@pytest.mark.asyncio
async def test_spawn_caller_extra_env_overrides_template_env(tmp_path, monkeypatch):
    """Merge order: os.environ < template_env < caller extra_env.
    A test/SDK user that passes `extra_env={...}` must win over the
    template's declared model env vars."""

    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)

    fake_claude = tmp_path / "fake-claude"
    _write_env_dump_script(fake_claude)
    env_dump = tmp_path / "env.txt"

    config = Config(
        agent_templates={
            "claude": AgentTemplate(
                command=(str(fake_claude),),
                model_flag="--model",
                default_model="template-default-model",
                model_env_vars=("ANTHROPIC_MODEL",),
            )
        }
    )
    result = await spawn(
        agent_id="agent_claude",
        agent_type="claude",
        prompt="hi",
        cwd=tmp_path,
        config=config,
        log_dir=tmp_path / "logs",
        extra_env={"ENV_DUMP": str(env_dump), "ANTHROPIC_MODEL": "caller-wins-model"},
    )
    await asyncio.wait_for(result.proc.wait(), 2)

    dumped = _parse_env_dump(env_dump)
    assert dumped.get("ANTHROPIC_MODEL") == "caller-wins-model"


# ---------------------------------------------------------------------------
# provider_env — OpenRouter-style env var presets with {env:VAR} expansion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spawn_provider_env_expands_env_ref_when_set(tmp_path, monkeypatch):
    from team_harness.agents.template import _clear_provider_env_warnings

    _clear_provider_env_warnings()
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-123")

    fake_claude = tmp_path / "fake-claude"
    _write_env_dump_script(fake_claude)
    env_dump = tmp_path / "env.txt"

    config = Config(
        agent_templates={
            "claude": AgentTemplate(
                command=(str(fake_claude),),
                model_flag=None,
                provider_env=(
                    ("ANTHROPIC_BASE_URL", "https://openrouter.ai/api"),
                    ("ANTHROPIC_AUTH_TOKEN", "{env:OPENROUTER_API_KEY}"),
                    ("ANTHROPIC_API_KEY", ""),
                ),
            )
        }
    )
    result = await spawn(
        agent_id="agent_claude",
        agent_type="claude",
        prompt="hello",
        cwd=tmp_path,
        config=config,
        log_dir=tmp_path / "logs",
        extra_env={"ENV_DUMP": str(env_dump)},
    )
    await asyncio.wait_for(result.proc.wait(), 2)

    dumped = _parse_env_dump(env_dump)
    assert dumped.get("ANTHROPIC_BASE_URL") == "https://openrouter.ai/api"
    assert dumped.get("ANTHROPIC_AUTH_TOKEN") == "sk-or-test-123"
    assert dumped.get("ANTHROPIC_API_KEY") == ""


@pytest.mark.asyncio
async def test_spawn_provider_env_expands_env_ref_when_missing(tmp_path, monkeypatch):
    from team_harness.agents.template import _clear_provider_env_warnings

    _clear_provider_env_warnings()
    monkeypatch.delenv("MY_MISSING_SECRET", raising=False)

    fake_claude = tmp_path / "fake-claude"
    _write_env_dump_script(fake_claude)
    env_dump = tmp_path / "env.txt"

    config = Config(
        agent_templates={
            "claude": AgentTemplate(
                command=(str(fake_claude),),
                model_flag=None,
                provider_env=(("PROVIDER_SECRET", "{env:MY_MISSING_SECRET}"),),
            )
        }
    )
    with pytest.warns(UserWarning, match="MY_MISSING_SECRET"):
        result = await spawn(
            agent_id="agent_claude",
            agent_type="claude",
            prompt="hi",
            cwd=tmp_path,
            config=config,
            log_dir=tmp_path / "logs",
            extra_env={"ENV_DUMP": str(env_dump)},
        )
        await asyncio.wait_for(result.proc.wait(), 2)

    dumped = _parse_env_dump(env_dump)
    assert dumped.get("PROVIDER_SECRET") == ""


@pytest.mark.asyncio
async def test_spawn_provider_env_literal_passthrough(tmp_path):
    """Values without any `{env:…}` placeholder are passed through
    verbatim, including the empty-string blanking pattern used for
    `ANTHROPIC_API_KEY`."""

    fake_claude = tmp_path / "fake-claude"
    _write_env_dump_script(fake_claude)
    env_dump = tmp_path / "env.txt"

    config = Config(
        agent_templates={
            "claude": AgentTemplate(
                command=(str(fake_claude),),
                model_flag=None,
                provider_env=(
                    ("ANTHROPIC_BASE_URL", "https://openrouter.ai/api"),
                    ("ANTHROPIC_API_KEY", ""),
                ),
            )
        }
    )
    result = await spawn(
        agent_id="agent_claude",
        agent_type="claude",
        prompt="hi",
        cwd=tmp_path,
        config=config,
        log_dir=tmp_path / "logs",
        extra_env={"ENV_DUMP": str(env_dump)},
    )
    await asyncio.wait_for(result.proc.wait(), 2)

    dumped = _parse_env_dump(env_dump)
    assert dumped["ANTHROPIC_BASE_URL"] == "https://openrouter.ai/api"
    assert dumped["ANTHROPIC_API_KEY"] == ""


@pytest.mark.asyncio
async def test_spawn_provider_env_merge_order_model_env_wins(tmp_path, monkeypatch):
    """When provider_env and model_env_vars both declare the same name,
    model_env_vars (later in merge order) wins."""

    from team_harness.agents.template import _clear_provider_env_warnings

    _clear_provider_env_warnings()
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)

    fake_claude = tmp_path / "fake-claude"
    _write_env_dump_script(fake_claude)
    env_dump = tmp_path / "env.txt"

    config = Config(
        agent_templates={
            "claude": AgentTemplate(
                command=(str(fake_claude),),
                model_flag=None,
                default_model="dynamic-model",
                model_env_vars=("ANTHROPIC_MODEL",),
                provider_env=(("ANTHROPIC_MODEL", "literal-provider-value"),),
            )
        }
    )
    result = await spawn(
        agent_id="agent_claude",
        agent_type="claude",
        prompt="hi",
        cwd=tmp_path,
        config=config,
        log_dir=tmp_path / "logs",
        extra_env={"ENV_DUMP": str(env_dump)},
    )
    await asyncio.wait_for(result.proc.wait(), 2)

    dumped = _parse_env_dump(env_dump)
    # model_env_vars layer (later in merge order) wins.
    assert dumped["ANTHROPIC_MODEL"] == "dynamic-model"


@pytest.mark.asyncio
async def test_spawn_provider_env_caller_extra_env_wins(tmp_path, monkeypatch):
    from team_harness.agents.template import _clear_provider_env_warnings

    _clear_provider_env_warnings()
    monkeypatch.setenv("OPENROUTER_API_KEY", "from-shell")

    fake_claude = tmp_path / "fake-claude"
    _write_env_dump_script(fake_claude)
    env_dump = tmp_path / "env.txt"

    config = Config(
        agent_templates={
            "claude": AgentTemplate(
                command=(str(fake_claude),),
                model_flag=None,
                provider_env=(("ANTHROPIC_AUTH_TOKEN", "{env:OPENROUTER_API_KEY}"),),
            )
        }
    )
    result = await spawn(
        agent_id="agent_claude",
        agent_type="claude",
        prompt="hi",
        cwd=tmp_path,
        config=config,
        log_dir=tmp_path / "logs",
        extra_env={"ENV_DUMP": str(env_dump), "ANTHROPIC_AUTH_TOKEN": "caller-wins"},
    )
    await asyncio.wait_for(result.proc.wait(), 2)

    dumped = _parse_env_dump(env_dump)
    assert dumped["ANTHROPIC_AUTH_TOKEN"] == "caller-wins"


# ---------------------------------------------------------------------------
# OpenHands — env-only model injection (no --model flag)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spawn_openhands_sets_llm_model_env_without_model_flag(
    tmp_path, monkeypatch
):
    """OpenHands has no --model flag; model override must land in
    LLM_MODEL env, and the argv must be exactly the template shape."""

    monkeypatch.delenv("LLM_MODEL", raising=False)

    fake_openhands = tmp_path / "fake-openhands"
    fake_openhands.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$@" > "$ARGV_DUMP"\n'
        'printenv | grep -E "^(ANTHROPIC_|CODEX_|LLM_)" > "$ENV_DUMP" || true\n'
        "exit 0\n"
    )
    fake_openhands.chmod(0o755)
    argv_dump = tmp_path / "argv.txt"
    env_dump = tmp_path / "env.txt"

    config = Config(
        agent_templates={
            "openhands": AgentTemplate(
                command=(str(fake_openhands),),
                shared_flags=("--headless", "--json", "--override-with-envs"),
                prompt_flag="-t",
                prompt_position="tail",
                model_flag=None,
                model_env_vars=("LLM_MODEL",),
            )
        }
    )
    result = await spawn(
        agent_id="agent_openhands",
        agent_type="openhands",
        prompt="hello",
        cwd=tmp_path,
        config=config,
        log_dir=tmp_path / "logs",
        extra_env={"ARGV_DUMP": str(argv_dump), "ENV_DUMP": str(env_dump)},
        model="anthropic/claude-sonnet-4-6",
    )
    await asyncio.wait_for(result.proc.wait(), 2)

    argv = argv_dump.read_text(encoding="utf-8").splitlines()
    assert argv == [
        "--headless",
        "--json",
        "--override-with-envs",
        "-t",
        WORKER_PROMPT_HEADER,
        "",
        "hello",
    ]
    assert "--model" not in argv

    dumped = _parse_env_dump(env_dump)
    assert dumped.get("LLM_MODEL") == "anthropic/claude-sonnet-4-6"


def test_recorded_model_none_without_injection_surface():
    from team_harness.agents.spawner import _recorded_model
    from team_harness.agents.template import AgentTemplate

    no_surface = AgentTemplate(command=("x",), model_flag=None)

    assert (
        _recorded_model(template=no_surface, effective_model="premium", extra_env=None)
        is None
    )


def test_recorded_model_env_only_caller_override_wins():
    from team_harness.agents.spawner import _recorded_model
    from team_harness.agents.template import AgentTemplate

    env_only = AgentTemplate(
        command=("x",), model_flag=None, model_env_vars=("LLM_MODEL",)
    )

    # Caller env replaces the whole surface: record what actually launched.
    assert (
        _recorded_model(
            template=env_only,
            effective_model="premium",
            extra_env={"LLM_MODEL": "cheap"},
        )
        == "cheap"
    )
    # No caller override: the resolved model really was injected.
    assert (
        _recorded_model(
            template=env_only, effective_model="premium", extra_env={"OTHER": "x"}
        )
        == "premium"
    )


def test_recorded_model_env_only_partial_override_is_ambiguous():
    from team_harness.agents.spawner import _recorded_model
    from team_harness.agents.template import AgentTemplate

    multi_env = AgentTemplate(
        command=("x",), model_flag=None, model_env_vars=("MODEL_A", "MODEL_B")
    )

    assert (
        _recorded_model(
            template=multi_env,
            effective_model="premium",
            extra_env={"MODEL_A": "cheap"},
        )
        is None
    )


def test_recorded_model_argv_flag_templates_keep_resolved_value():
    from team_harness.agents.spawner import _recorded_model
    from team_harness.agents.template import AgentTemplate

    argv_template = AgentTemplate(command=("x",), model_flag="--model")

    assert (
        _recorded_model(
            template=argv_template, effective_model="premium", extra_env=None
        )
        == "premium"
    )


@pytest.mark.asyncio
async def test_sdk_worker_and_shell_admission_share_a_limit(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    monkeypatch.setenv("TH_MAX_PARALLEL", "1")
    template = AgentTemplate(
        command=(sys.executable, "-c", "import time; time.sleep(30)"), model_flag=None
    )
    running = await spawn(
        agent_id="running",
        agent_type="codex",
        prompt="task",
        cwd=tmp_path,
        config=Config(agent_templates={"codex": template}),
        log_dir=tmp_path / "logs",
    )
    command = [
        sys.executable,
        "-m",
        "team_harness.resource_slots",
        "reserve",
        str(tmp_path / "shell-task"),
        "codex",
        "test",
        "medium",
        str(os.getpid()),
    ]
    try:
        refused = subprocess.run(command, capture_output=True, text=True)
        assert refused.returncode == 4
        assert "상한" in refused.stderr
    finally:
        running.proc.terminate()
        await running.proc.wait()
    admitted = subprocess.run(command, capture_output=True, text=True)
    assert admitted.returncode == 0, admitted.stderr


@pytest.mark.asyncio
async def test_spawn_pipeline_records_exit_without_propagating_marker(
    tmp_path, monkeypatch
):
    import json

    watch = tmp_path / "watch"
    monkeypatch.setenv("TH_WATCH_DIR", str(watch))
    monkeypatch.setenv("TH_NO_DAEMON", "1")
    monkeypatch.delenv("TH_EXEC_ID", raising=False)
    monkeypatch.delenv("TH_EXEC_EVENT_ID", raising=False)
    fake = tmp_path / "fake"
    fake.write_text('#!/bin/sh\nprintf "%s" "$TH_EXEC_ID" > "$MARKER"\nexit 7\n')
    fake.chmod(0o755)
    config = Config(
        agent_templates={"codex": AgentTemplate(command=(str(fake),), model_flag=None)}
    )
    result = await spawn(
        "test",
        "codex",
        "hello",
        tmp_path,
        config,
        tmp_path / "logs",
        extra_env={"MARKER": str(tmp_path / "marker")},
    )
    assert await result.proc.wait() == 7
    for _ in range(100):
        await asyncio.sleep(0.01)
        ledger = watch / "exec_pipeline.jsonl"
        rows = (
            [json.loads(line) for line in ledger.read_text().splitlines()]
            if ledger.exists()
            else []
        )
        if any(r["phase"] == "post" for r in rows):
            break
    assert (tmp_path / "marker").read_text() == ""
    assert len({r["event"]["event_id"] for r in rows}) == 1
    assert {r["event"]["route"] for r in rows} == {"spawner"}
    assert [r["event"]["exit_code"] for r in rows if r["phase"] == "post"] == [7]


@pytest.mark.asyncio
async def test_spawn_inherited_event_creates_worker_event(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.setenv("TH_EXEC_ID", "outer")
    fake = tmp_path / "fake"
    fake.write_text('#!/bin/sh\nprintf "%s" "$TH_EXEC_ID" > "$MARKER"\nexit 7\n')
    fake.chmod(0o755)
    config = Config(
        agent_templates={"codex": AgentTemplate(command=(str(fake),), model_flag=None)}
    )
    result = await spawn(
        "test",
        "codex",
        "hello",
        tmp_path,
        config,
        tmp_path / "logs",
        extra_env={"MARKER": str(tmp_path / "marker")},
    )
    assert await result.proc.wait() == 7
    tasks = [
        task
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task()
        and task.get_coro().__qualname__.endswith("spawn.<locals>.record_exit")
    ]
    if tasks:
        await asyncio.gather(*tasks)
    assert (tmp_path / "marker").read_text() == ""
    rows = [
        json.loads(line)
        for line in (tmp_path / "watch" / "exec_pipeline.jsonl")
        .read_text()
        .splitlines()
    ]
    assert len({row["event"]["event_id"] for row in rows}) == 1
    assert {row["event"]["route"] for row in rows} == {"spawner"}
    assert [row["event"]["exit_code"] for row in rows if row["phase"] == "post"] == [7]
