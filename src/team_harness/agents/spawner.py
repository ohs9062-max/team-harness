from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import uuid

from team_harness import launch_pipeline
from team_harness.agents.process_identity import capture_starttime
from team_harness.agents.registry import build_command
from team_harness.agents.registry import resolve_template
from team_harness.agents.template import AgentTemplate
from team_harness.agents.template import build_provider_env
from team_harness.agents.template import build_template_env
from team_harness.agents.template import template_supports_effort
from team_harness.agents.template import template_uses_generated_uuid
from team_harness.caller_contract import INHERITED_CALLER_CONTEXT_ENV
from team_harness.config import Config
from team_harness.coordinator_zone import WORKER_PROMPT_HEADER
from team_harness.resource_slots import bind as bind_slot
from team_harness.resource_slots import release as release_slot
from team_harness.resource_slots import reserve as reserve_slot


def _skip_path_shim(command: list[str], env: dict[str, str], cwd: Path) -> list[str]:
    """Resolve our shell shim once; the spawned CLI must not inherit suppression."""
    if Path(command[0]).name not in {"codex", "claude", "agy"}:
        return command
    path = os.pathsep.join(
        str((cwd / (directory or ".")).resolve())
        for directory in env.get("PATH", os.defpath).split(os.pathsep)
    )
    target = (
        command[0]
        if os.path.isabs(command[0]) or "/" not in command[0]
        else str(cwd / command[0])
    )
    executable = shutil.which(target, path=path)
    if executable is None:
        return command
    shim = Path(executable).resolve()
    try:
        with shim.open("rb") as stream:
            header = stream.read(100)
        if not header.startswith(
            b"#!/bin/sh\n# Resolve the installed symlink and find the real executable"
        ):
            return command
    except OSError:
        return command
    for directory in path.split(os.pathsep):
        candidate = Path(directory or ".") / shim.name
        if (
            candidate.resolve() != shim
            and candidate.is_file()
            and os.access(candidate, os.X_OK)
        ):
            return [str(candidate.absolute()), *command[1:]]
    return command


@dataclass(frozen=True)
class SpawnResult:
    proc: asyncio.subprocess.Process
    command: list[str]
    template: AgentTemplate
    generated_uuid: str | None
    # Durable process identity (TH-D5). The worker is spawned as the leader of
    # its own process group, so pgid == pid; starttime guards against pid reuse.
    pid: int | None = None
    pgid: int | None = None
    starttime: str | None = None
    # Post-resolution model/effort audit: what was actually injected into the
    # worker after "explicit spawn argument ∨ template default". None means
    # nothing was injected and the worker CLI used its own internal default.
    effective_model: str | None = None
    effective_effort: str | None = None


async def spawn(
    agent_id: str,
    agent_type: str,
    prompt: str,
    cwd: Path,
    config: Config,
    log_dir: Path,
    extra_env: dict[str, str] | None = None,
    model: str | None = None,
    effort: str | None = None,
    extra_flags: list[str] | None = None,
    allowed_agents: list[str] | None = None,
    stdout_path: Path | None = None,
    stderr_path: Path | None = None,
    mode: str = "fresh",
    resume_session_id: str | None = None,
    generated_uuid: str | None = None,
    status_task_dir: Path | None = None,
    status_session: str | None = None,
) -> SpawnResult:
    """Launch one worker in its own process group with durable output files.

    The returned record contains the exact executed command, provider session
    hints, process identity for recovery, and effective model/effort audit data.
    """

    # Keep fixed worker identity before every task-specific protocol prompt.
    prompt = f"{WORKER_PROMPT_HEADER}\n\n{prompt}"
    template = resolve_template(agent_type=agent_type, config=config)
    if template_uses_generated_uuid(template=template):
        if generated_uuid is None:
            generated_uuid = str(uuid.uuid4())
    else:
        generated_uuid = None

    # Effective model: explicit spawn argument wins over the template's
    # declared default. Used for BOTH `--model` flag injection and for
    # any env-var injection declared by the template (e.g. claude's
    # ANTHROPIC_* vars).
    effective_model = model if model is not None else template.default_model
    # Effective effort mirrors the model rule, but is only real when the
    # template can express it in argv; otherwise nothing is injected.
    effective_effort = effort if effort is not None else template.reasoning_effort
    if not template_supports_effort(template=template):
        effective_effort = None

    command = build_command(
        agent_type=agent_type,
        prompt=prompt,
        config=config,
        mode=mode,
        resume_session_id=resume_session_id,
        generated_uuid=generated_uuid,
        model=effective_model,
        effort=effort,
        extra_flags=extra_flags,
        allowed_agents=allowed_agents,
    )

    stdout_path = (stdout_path or log_dir / f"{agent_id}_stdout.log").resolve()
    stderr_path = (stderr_path or log_dir / f"{agent_id}_stderr.log").resolve()
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    stderr_path.parent.mkdir(parents=True, exist_ok=True)

    # Env precedence (first loses, last wins on conflict):
    #   1. os.environ             — parent shell; baseline
    #   2. template.provider_env   — coarse provider-wide constants,
    #                                e.g. ANTHROPIC_BASE_URL for OpenRouter.
    #                                Values may contain {env:NAME}
    #                                placeholders that resolve against
    #                                os.environ at call time.
    #   3. template.model_env_vars — per-model, dynamic; for Claude Code's
    #                                three "main model" env vars etc.
    #   4. caller extra_env         — explicit override for tests/SDK users.
    provider_env = build_provider_env(template=template)
    template_env = build_template_env(
        template=template, effective_model=effective_model
    )
    # TH-D33: workers never inherit an ambient image-read permission.  Only a
    # coordinator that received an explicit user request may pass the opt-in
    # through this per-spawn envelope; every other worker gets an explicit 0.
    image_permission = "1" if (extra_env or {}).get("TH_ALLOW_IMAGES") == "1" else "0"
    from team_harness.internal_python import caller_environment

    merged_env = {
        **caller_environment(),
        **provider_env,
        **template_env,
        **(extra_env or {}),
        "TH_ALLOW_IMAGES": image_permission,
        # Every subprocess produced by this module is a worker, including
        # Protocol stages. Never let a coordinator's ambient role leak in.
        "TH_ROLE": "worker",
        "TH_WORKSPACE": str(cwd),
        "TH_HARNESS_SRC": str(Path(__file__).resolve().parents[2]),
    }
    if extra_env is None or INHERITED_CALLER_CONTEXT_ENV not in extra_env:
        # The environment belongs to the harness coordinator process. A stale
        # inherited envelope would describe that coordinator's assignment, not
        # an arbitrary child worker's. Agent tools explicitly inject a newly
        # derived value only for ``type=harness`` descendants.
        merged_env.pop(INHERITED_CALLER_CONTEXT_ENV, None)

    request = asyncio.create_task(
        asyncio.to_thread(
            reserve_slot,
            status_task_dir or log_dir / agent_id,
            agent_type,
            effective_model or "",
            effective_effort or "",
        )
    )
    try:
        slot = await asyncio.shield(request)
    except asyncio.CancelledError:
        # The filesystem reservation may finish after cancellation. Reclaim it
        # when the thread completes rather than leaking a coordinator-owned slot.
        request.add_done_callback(_release_admission_result)
        raise
    stdout_file = None
    stderr_file = None
    event = None
    try:
        stdout_file = stdout_path.open("wb")
        stderr_file = stderr_path.open("wb")
        try:
            depth = int(merged_env.get("TH_SHIM_DEPTH", "0")) + 1
        except ValueError:
            depth = None
        if not any(
            env.get(key)
            for env in (os.environ, merged_env)
            for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID")
        ):
            try:
                event = await asyncio.to_thread(
                    launch_pipeline.start_event,
                    str(status_task_dir or log_dir / agent_id),
                    "spawner",
                    agent_type,
                    command,
                    str(cwd),
                    depth if depth is not None else 0,
                )
            except Exception:  # noqa: BLE001
                pass  # Observation must never prevent the worker from starting.
        # The parent's event describes this launch only, not commands run by
        # the worker. Bypass our shell shim for this one already-observed CLI.
        already_observed = event is not None or any(
            env.get(key)
            for env in (os.environ, merged_env)
            for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID")
        )
        for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID"):
            merged_env.pop(key, None)
        if already_observed:
            try:
                resolved = _skip_path_shim(command, merged_env, cwd)
                if resolved != command and merged_env.get("TH_SHIM") != "0":
                    args = command[1:]
                    eligible = agent_type != "codex" or (
                        "exec" in args
                        and (
                            "resume" not in args
                            or args.index("exec") < args.index("resume")
                        )
                    )
                    if eligible and depth is not None:
                        from team_harness.proc_observer import has_ancestor_command

                        if not has_ancestor_command("th-launch.sh"):
                            merged_env["TH_SHIM_DEPTH"] = str(depth)
                            if (
                                event is not None
                                and merged_env.get("TH_SHIM_QUIET") != "1"
                            ):
                                lines = [
                                    f"[th] {warning}\n"
                                    for warning in event.warnings[:5]
                                ]
                                if len(event.warnings) > 5:
                                    lines.append(
                                        f"[th] 외 {len(event.warnings) - 5}건\n"
                                    )
                                stderr_file.write("".join(lines).encode())
                                stderr_file.flush()
                command = resolved
            except Exception:  # noqa: BLE001
                pass  # Observation must never prevent the worker from starting.
        # The worker is the process-group leader and writes its streams
        # directly to the caller-owned log files. Descendants inherit both the
        # group and file descriptors, preserving crash-recovery visibility.
        proc = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(cwd),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=stdout_file,
            stderr=stderr_file,
            env=merged_env,
            start_new_session=True,
        )
    except BaseException:
        release_slot(slot)
        raise
    finally:
        if stdout_file is not None:
            stdout_file.close()
        if stderr_file is not None:
            stderr_file.close()
    try:
        bind_slot(slot, proc.pid)
    except BaseException:
        from team_harness.agents.process_identity import kill_group

        token = capture_starttime(proc.pid)
        outcome = await asyncio.to_thread(kill_group, proc.pid, token)
        if outcome in {"killed", "already-exited"}:
            release_slot(slot)
        raise
    # Identity capture: retry once while the child is definitely still ours
    # (unreaped) — without a starttime the worker can later only be waited on,
    # never verifiably killed (probe verdict "unverifiable").
    starttime = capture_starttime(pid=proc.pid)
    if starttime is None and proc.returncode is None:
        starttime = capture_starttime(pid=proc.pid)
    # Observational only: this registry is never read by the retry daemon.
    from team_harness.coordinator_identity import capture_current
    from team_harness.status_registry import append
    from team_harness.status_registry import register

    status_dir = status_task_dir or (log_dir / "status_tasks" / agent_id)
    identity = capture_current(status_session or str(os.getpid()), config.model)
    try:
        status_record = register(
            status_dir,
            proc.pid,
            agent_type,
            effective_model,
            stdout_path,
            cwd,
            identity,
        )

    except OSError:
        status_record = None  # Status observation must not prevent execution.

    async def record_exit():
        rc = await proc.wait()
        if status_record is not None:
            try:
                append(
                    {
                        **status_record,
                        "exit_code": rc,
                        "finished": __import__("time").time(),
                    }
                )
            except OSError:
                pass
        if event is not None:
            try:
                await asyncio.to_thread(launch_pipeline.finish_event, event, rc)
            except Exception:  # noqa: BLE001
                pass

    asyncio.create_task(record_exit())
    return SpawnResult(
        proc=proc,
        command=command,
        template=template,
        generated_uuid=generated_uuid,
        pid=proc.pid,
        pgid=proc.pid,
        starttime=starttime,
        effective_model=_recorded_model(
            template=template, effective_model=effective_model, extra_env=extra_env
        ),
        effective_effort=effective_effort,
    )


def _release_admission_result(request: asyncio.Task[str]) -> None:
    try:
        release_slot(request.result())
    except Exception:
        import logging

        logging.getLogger(__name__).exception(
            "Unable to release cancelled worker admission"
        )


def _recorded_model(
    *,
    template: AgentTemplate,
    effective_model: str | None,
    extra_env: dict[str, str] | None,
) -> str | None:
    """The model value the audit trail may honestly claim reached the worker.

    The resolved model only reaches the worker through the template's
    injection surfaces (`model_flag` argv or `model_env_vars`). With no
    surface, nothing was injected — record None, not the requested value.
    For env-only templates the caller's per-spawn env wins the merge
    (spawner env precedence), so record the caller's value when it cleanly
    replaces the whole surface, and None (ambiguous) when it overrides only
    part of it or with conflicting values."""

    if template.model_flag is not None:
        return effective_model
    if not template.model_env_vars:
        return None
    overridden = {
        name: extra_env[name]
        for name in template.model_env_vars
        if extra_env is not None and name in extra_env
    }
    if not overridden:
        return effective_model
    values = set(overridden.values())
    if len(overridden) == len(template.model_env_vars) and len(values) == 1:
        return values.pop()
    return None
