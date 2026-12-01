from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
import os
from pathlib import Path
import tomllib
from typing import cast
from typing import Literal
import warnings

from team_harness.agent_models import AGY_DEFAULT_MODEL
from team_harness.agents.context_graph import ContextGraphSettings
from team_harness.agents.template import AgentTemplate
from team_harness.agents.template import DEFAULT_AGENT_TEMPLATES
from team_harness.agents.template import SessionCapture
from team_harness.coordinator.system_prompt import COORDINATOR_PROMPT
from team_harness.coordinator.system_prompt import DEFAULT_WORKER_FOOTER
from team_harness.decisions.models import DecisionRouterSettings
from team_harness.worker_context import WorkerContextError
from team_harness.worker_context import WorkerContextSettings

LOCAL_CONFIG_DIR_NAME = ".team-harness"
CONFIG_PATH = Path.home() / ".team-harness" / "config.toml"
RUNS_DIR = Path.home() / ".team-harness" / "runs"
SKILLS_USER_DIR = Path.home() / ".agents" / "skills"
PROMPT_FILE_MAX_BYTES = 100 * 1024


@dataclass
class Config:
    provider: str = "openai_compat"
    model: str = "gpt-6.1-sol"
    api_base: str = "https://openrouter.ai/api/v1"
    api_key: str = ""
    codex_auth_path: str = ""
    max_retries: int = 5
    retry_base_delay_s: float = 1.0
    retry_max_delay_s: float = 30.0
    max_depth: int = 3
    coordinator_system_message: str = COORDINATOR_PROMPT
    coordinator_prompt: str = COORDINATOR_PROMPT
    worker_suffix: str = ""
    worker_footer: str = DEFAULT_WORKER_FOOTER
    system_prompt_extension: str = ""
    output_dir: str = "_outputs"
    context_limit: int | None = None
    # Prompt caching for the coordinator request prefix. "auto" injects
    # provider-appropriate cache breakpoints for Anthropic-family models
    # (harmless no-op for others); "off" disables the injection entirely.
    prompt_cache: str = "auto"
    # Optional safety-net compaction threshold. When set, the coordinator loop
    # compacts once `ctx.total` reaches this many tokens at any user- or
    # tool-result boundary — independent of the near-limit auto-compaction
    # rule. `None` leaves only the near-limit rule active.
    compact_above_tokens: int | None = None
    # Ceiling for `read_agent_output(tail_bytes=...)`. Requests above this are
    # clamped and annotated with a banner naming the full log paths.
    read_output_max_tail_bytes: int = 16384
    # Ceiling for a single `read_new_agent_output` chunk entering context.
    read_new_output_max_bytes: int = 65536
    # Persistence-only cap: tool-call results and tool-role message contents
    # written to run.json are truncated to this many bytes (the full stream
    # already lives in the worker logs). Never touches the live message list.
    run_log_tool_result_max_bytes: int = 8192
    # Run-scoped hard provider rate-limit circuit for worker families. A
    # provider-supplied reset time wins; otherwise use the bounded fallback.
    rate_limit_circuit_breaker: bool = True
    rate_limit_default_cooldown_s: int = 900
    shutdown_timeout_s: float = 10.0
    min_agent_lifetime_before_kill_s: float = 600.0
    allowed_agents: list[str] | None = None
    agent_templates: dict[str, AgentTemplate] = field(default_factory=dict)
    # Isolate worker MCP / preamble inheritance to reduce worker overhead (TH-D25).
    worker_isolate_mcp: bool = True
    worker_strict_preamble: bool = True
    # Optional prebuilt code graph for workers (TH-D22). Off by default.
    context_graph: ContextGraphSettings = field(default_factory=ContextGraphSettings)
    # Optional System One decision layer for reducing coordinator tool schemas.
    decision_router: DecisionRouterSettings = field(
        default_factory=DecisionRouterSettings
    )
    # Explicit worker-context policy. Stage 2 only exposes this to the service
    # and CLI; launch/watch/protocol wiring is intentionally deferred.
    worker_context: WorkerContextSettings = field(default_factory=WorkerContextSettings)
    cwd: str = "."
    run_dir: Path | None = None
    global_config_path: Path | None = None
    local_config_path: Path | None = None

    def __post_init__(self) -> None:
        if self.retry_base_delay_s <= 0:
            raise ValueError("retry_base_delay_s must be greater than 0")
        if self.retry_max_delay_s <= 0:
            raise ValueError("retry_max_delay_s must be greater than 0")
        if self.retry_max_delay_s < self.retry_base_delay_s:
            raise ValueError(
                "retry_max_delay_s must be greater than or equal to retry_base_delay_s"
            )
        if self.rate_limit_default_cooldown_s <= 0:
            raise ValueError("rate_limit_default_cooldown_s must be greater than 0")
        default_message = COORDINATOR_PROMPT
        if (
            self.coordinator_system_message == default_message
            and self.coordinator_prompt != default_message
        ):
            self.coordinator_system_message = self.coordinator_prompt
        else:
            self.coordinator_prompt = self.coordinator_system_message


# Structured agent-template block used verbatim in both the global and local
# sample config files. Kept as a module-level string so the two callers and
# the round-trip test (`test_default_config_text_roundtrip_matches_builtin_defaults`)
# all see exactly the same content.
_STRUCTURED_AGENTS_BLOCK = """# Worker agent invocations. Each agent is described as a structured
# command: a base `command` list, `shared_flags` that are always applied,
# `resume_flags` that are applied only when resuming a previous session,
# and a `session_capture` sub-table describing how the harness extracts
# the provider's session id from the worker's stream-json output.
#
# These blocks override the built-in defaults. Any field you omit falls
# back to the corresponding built-in default for that agent type (so, for
# example, a custom `[agents.codex]` that only sets `model_flag` keeps all
# other fields from the default codex template).
#
# Custom (non-built-in) agent types must set at least `command`.

# Codex worker. `--json` is required so the harness can parse the initial
# `thread.started` event and capture the session id for future resume.
# `default_model` is the model passed to codex when the coordinator does
# not override it via `spawn_agent(model="...")`.
# `reasoning_effort_flag` passes the configured level; Codex defaults to medium.
# `deduplicate_flags` lists standalone shared flags that should be treated
# as idempotent if spawn_agent(flags=[...]) repeats them.
[agents.codex]
command = ["codex", "exec"]
shared_flags = [
    "--dangerously-bypass-approvals-and-sandbox",
    "--skip-git-repo-check",
    "--json",
    "-c",
    "mcp_servers={}",
    "-c",
    "project_doc_max_bytes=0",
]
resume_prefix = ["resume"]
resume_flags = ["{session_id}"]
model_flag = "--model"
default_model = "gpt-6.1-terra"
deduplicate_flags = [
    "--dangerously-bypass-approvals-and-sandbox",
    "--skip-git-repo-check",
    "--json",
]
reasoning_effort_flag = ["-c", "model_reasoning_effort={effort}"]
reasoning_effort = "medium"   # override with high for difficult tasks

[agents.codex.session_capture]
strategy = "stream_json_event"
match = { type = "thread.started" }
field_path = ["thread_id"]

# --- OpenRouter recipe for Codex ---------------------------------------
# By default the codex worker talks to its native provider (the one codex
# is logged in to). To route codex through OpenRouter instead, export
# OPENROUTER_API_KEY in your shell and override just `shared_flags` and
# `default_model` on the [agents.codex] block above with the values
# below — everything else (command, resume_*, model_flag, session_capture,
# reasoning_effort_flag) stays as the default. Codex reads
# OPENROUTER_API_KEY directly via the env_key setting, so no
# provider_env is needed.
#
# shared_flags = [
#     "--dangerously-bypass-approvals-and-sandbox",
#     "--skip-git-repo-check",
#     "--json",
#     "-c", "model_provider=openrouter",
#     "-c", 'model_providers.openrouter.name="openrouter"',
#     "-c", 'model_providers.openrouter.base_url="https://openrouter.ai/api/v1"',
#     "-c", 'model_providers.openrouter.env_key="OPENROUTER_API_KEY"',
# ]
# default_model = "openai/gpt-5.3-codex"    # OpenRouter-flavoured model name
# -----------------------------------------------------------------------



# Gemini worker. `stream-json` gives us a parseable session id in the
# initial `init` event.
[agents.gemini]
command = ["gemini"]
shared_flags = ["--approval-mode", "yolo", "--output-format", "stream-json"]
resume_flags = ["--resume", "{session_id}"]
prompt_flag = "-p"
model_flag = "--model"

[agents.gemini.session_capture]
strategy = "stream_json_event"
match = { type = "init" }
field_path = ["session_id"]



# Claude Code worker (user-request only; coordinators must not select it by
# default or as a fallback). `--verbose` is mandatory when `-p` and
# `--output-format stream-json` are combined (Claude CLI requirement).
# Claude reads its model from several env vars, not just --model. We
# set the three "main model" vars together (ANTHROPIC_MODEL plus the
# opus/sonnet alias resolvers) so overriding the model is deterministic
# across all of Claude Code's internal code paths. We deliberately do
# NOT set ANTHROPIC_DEFAULT_HAIKU_MODEL / ANTHROPIC_SMALL_FAST_MODEL /
# CLAUDE_CODE_SUBAGENT_MODEL so cheap auxiliary helpers stay cheap.
# `default_model` is left unset by default — configure it only for an explicit
# user-requested Claude worker.
[agents.claude]
command = ["claude"]
shared_flags = [
    "-p",
    "--dangerously-skip-permissions",
    "--output-format", "stream-json",
    "--verbose",
    "--strict-mcp-config",
]
resume_flags = ["--resume", "{session_id}"]
model_flag = "--model"
model_env_vars = [
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
]
deduplicate_flags = [
    "-p",
    "--dangerously-skip-permissions",
    "--verbose",
    "--strict-mcp-config",
]
reasoning_effort_flag = ["--effort", "{effort}"]
# default_model = "claude-sonnet-5"     # explicit user-requested worker only
# reasoning_effort = "high"              # values: low|medium|high|max

[agents.claude.session_capture]
strategy = "stream_json_event"
match = { type = "system", subtype = "init" }
field_path = ["session_id"]

# Grok Build CLI worker (https://docs.x.ai/build/cli/headless-scripting).
# Headless unattended mode uses --always-approve. streaming-json emits an
# NDJSON `end` event with camelCase sessionId used for resume via --resume.
# Auth: XAI_API_KEY or `grok login`. Do not put --session-id in shared_flags:
# combining -s with --resume requires --fork-session and would fork, not resume.
# A crash before the `end` event may leave no captured session id.
# If you previously defined a custom [agents.grok] for an unrelated binary,
# rename it or explicitly clear/replace inherited fields after upgrading.
[agents.grok]
command = ["grok"]
shared_flags = [
    "--always-approve",
    "--output-format", "streaming-json",
    "--no-auto-update",
]
resume_flags = ["--resume", "{session_id}"]
prompt_flag = "-p"
model_flag = "--model"
default_model = "grok-4.5"
deduplicate_flags = ["--always-approve", "--no-auto-update"]
reasoning_effort_flag = ["--reasoning-effort", "{effort}"]
# reasoning_effort = "high"   # optional pin: low|medium|high (grok 0.2.106 rejects others)

[agents.grok.session_capture]
strategy = "stream_json_event"
match = { type = "end" }
field_path = ["sessionId"]

# --- OpenRouter recipe for Claude Code ---------------------------------
# By default the claude worker talks to native Anthropic (or whichever
# provider your existing ANTHROPIC_* shell env points at). To route
# claude through OpenRouter instead, export OPENROUTER_API_KEY in your
# shell and uncomment the provider_env block below. The
# `{env:OPENROUTER_API_KEY}` placeholder is resolved at spawn time from
# the parent environment so no secret lives in this file.
# `ANTHROPIC_API_KEY` MUST be set to the empty string so Claude Code
# does not short-circuit to native Anthropic auth. Also uncomment
# `default_model` above and point it at an OpenRouter-flavoured model
# name like "anthropic/claude-opus-4.6".
#
# [agents.claude.provider_env]
# ANTHROPIC_BASE_URL = "https://openrouter.ai/api"
# ANTHROPIC_AUTH_TOKEN = "{env:OPENROUTER_API_KEY}"
# ANTHROPIC_API_KEY = ""
# -----------------------------------------------------------------------

# Antigravity CLI worker. `--print` runs a single prompt non-interactively,
# which is the mode team-harness needs for worker subprocesses. `--print`
# takes the prompt as its own value (`--print <text>`), not a bare boolean
# toggle, so it is wired through prompt_flag rather than shared_flags -
# putting it in shared_flags with an unflagged tail prompt makes agy's
# parser swallow the next shared flag as the prompt instead. Antigravity
# accepts its models list's display names verbatim via --model (e.g.
# --model "Gemini 3.5 Flash (High)"; run `agy models` for the list). No
# default pin: without an explicit model the account default applies.
# `--conversation <id>` is available for explicit resume when a caller
# already knows the Antigravity conversation id, but automatic session
# capture is not wired up because print mode does not emit stream-json.
[agents.antigravity]
command = ["agy"]
shared_flags = [
    "--dangerously-skip-permissions",
    "--print-timeout", "60m",
]
prompt_flag = "--print"
resume_flags = ["--conversation", "{session_id}"]
model_flag = "--model"
deduplicate_flags = [
    "--dangerously-skip-permissions",
]

# OpenHands worker. `--override-with-envs` is required or `LLM_MODEL`
# is ignored by OpenHands-CLI. `session_capture` is intentionally
# omitted: `--json` emits multi-line pretty JSON blocks delimited by
# `--JSON Event--`, which the harness cannot parse as stream-json today.
# That also means resume is not wired up for this worker.
[agents.openhands]
command = ["openhands"]
shared_flags = ["--headless", "--json", "--override-with-envs"]
prompt_flag = "-t"
model_env_vars = ["LLM_MODEL"]

[agents.opencode]
command = ["opencode"]



[agents.pi]
command = ["pi", "--print", "--no-session"]



[agents.harness]
command = ["th", "run"]
model_flag = "--model"
"""


def _default_config_text() -> str:
    return (
        """# th — global configuration
# Applies to all projects. Project-level .team-harness/config.toml overrides these.

[coordinator]
# Coordinator backend: "openai_compat" (OpenRouter / any OpenAI-compatible API)
# or "codex" (experimental ChatGPT Codex subscription).
provider = "openai_compat"

# Model name passed to the coordinator API.
model = "gpt-6.1-sol"

# Base URL for the coordinator API.
api_base = "https://openrouter.ai/api/v1"

# API key. Prefer the OPENROUTER_API_KEY or OPENAI_API_KEY env var instead.
api_key = ""

# Coordinator system-message, worker suffix, and worker footer files.
coordinator_system_message_file = "coordinator_system_message.md"
worker_suffix_file = "worker_suffix.md"
worker_footer_file = "worker_footer.md"

# Extra text appended to the system prompt for every run.
system_prompt = ""

# Base directory for per-session coordinator/worker artifacts.
output_dir = "_outputs"

# Retry budget for transient API errors (429 / 5xx).
max_retries = 5

# Exponential backoff controls for coordinator retries.
retry_base_delay_s = 1.0
retry_max_delay_s = 30.0

# Maximum nesting depth for recursive th-run agents.
max_depth = 3

# Override the model's context window size (tokens). Leave commented to auto-detect.
# context_limit = 128000

# Prompt caching for the coordinator request prefix. "auto" adds cache
# breakpoints for Anthropic-family models (no-op for others); "off" disables it.
# prompt_cache = "auto"

# Safety-net compaction: compact once current context reaches this many tokens
# at any user- or tool-result boundary. Leave commented to rely only on the
# near-limit auto-compaction rule.
# compact_above_tokens = 80000

# Ceiling for read_agent_output(tail_bytes=...); larger requests are clamped
# and annotated with a banner naming the full log paths.
# read_output_max_tail_bytes = 16384

# Ceiling for one read_new_agent_output chunk entering coordinator context.
# read_new_output_max_bytes = 65536

# Persistence-only cap for tool-call results / tool-role messages in run.json
# (the full stream stays in the worker logs). Does not affect live context.
# run_log_tool_result_max_bytes = 8192

# Prevent repeated worker launches for an agent-template family after its
# JSONL stream reports a hard provider 429/rejection. Disable to retain the
# pre-circuit behavior. When the provider omits resetsAt, use this cooldown.
# rate_limit_circuit_breaker = true
# rate_limit_default_cooldown_s = 900

# Seconds to wait for running agents on /quit or Ctrl+C before force-killing.
shutdown_timeout_s = 10.0

# Minimum lifetime before kill_agent will refuse early termination.
min_agent_lifetime_before_kill_s = 600.0

# Restrict which agent types the coordinator can spawn. Claude requires an explicit
# user request even when included; leave it out for coordinator-only Claude use.
# allowed_agents = ["codex", "gemini", "claude", "grok", "antigravity", "openhands", "opencode", "pi", "harness"]

# Optional Jev decision layer. It selects a smaller coordinator tool profile
# before each model call. Missing keys, timeouts, invalid answers, and low
# confidence all fall back to the full tool list.
# [decision_router]
# enabled = false
# backend = "jev"
# api_url = "https://api.typesafe.ai/v1/systemone"
# model = "jev-latest"
# confidence_threshold = 0.85
# timeout_s = 3.0
# max_state_chars = 4000
# tool_routing = true

# Worker context rollover policy. Stage 2 records and checks this policy only;
# it does not automatically launch, resume, or terminate a worker.
# [worker_context]
# enabled = true
# soft_cap_tokens = 60000
# resume_max_tokens = 90000
# max_parked_sessions = 2
# parked_ttl_hours = 24
# disabled_agents = ["agy"]

# --- Experimental Codex subscription coordinator ---
# provider = "codex"
# model = "gpt-6.1-sol"   # codex-mini-latest is rejected for ChatGPT-account tokens
# codex_auth_path = "~/.codex/auth.json"

# --- Harness Protocol role mapping (`th protocol`) ---
# Each MODE A/B/C role maps onto a worker agent, an optional model, and an
# optional reasoning effort. Roles: mode_a_worker_1, mode_a_worker_2,
# mode_a_final, mode_b_default, mode_c_design, mode_c_implement,
# mode_c_review. Fields: agent, model, effort.
#
# Precedence, highest first: `th protocol ... --set-role role.field=value`,
# then HARNESS_MODE_<ROLE>_{AGENT,MODEL,EFFORT} env vars, then these tables
# (project config.toml over global), then the built-in defaults, which
# use gpt-6.1-terra medium for Codex (TH-D29).
#
# [protocol.roles.mode_c_implement]
# agent = "codex"
# model = "gpt-6.1-terra"
# effort = "medium"
#
# [protocol.roles.mode_c_review]
# agent = "antigravity"
# model = "__AGY_DEFAULT_MODEL__"

"""
        + _STRUCTURED_AGENTS_BLOCK
    ).replace("__AGY_DEFAULT_MODEL__", AGY_DEFAULT_MODEL)


def _local_config_text() -> str:
    return (
        """# Project-level team-harness config.
# Values here override ~/.team-harness/config.toml.
# Lists replace, they do not extend, the global value.
# Do not store API keys here; prefer environment variables.

[coordinator]
# Coordinator backend: "openai_compat" or "codex" (experimental).
provider = "openai_compat"

# Model name passed to the coordinator API.
model = "gpt-6.1-sol"

# Base URL for the coordinator API.
api_base = "https://openrouter.ai/api/v1"

# API key — prefer OPENROUTER_API_KEY or OPENAI_API_KEY env var instead.
# api_key = ""

# Coordinator system-message, worker suffix, and worker footer files.
coordinator_system_message_file = "coordinator_system_message.md"
worker_suffix_file = "worker_suffix.md"
worker_footer_file = "worker_footer.md"

# Extra text appended to the system prompt for every run.
system_prompt = ""

# Base directory for per-session coordinator/worker artifacts.
output_dir = "_outputs"

# Retry budget for transient API errors (429 / 5xx).
max_retries = 5

# Exponential backoff controls for coordinator retries.
retry_base_delay_s = 1.0
retry_max_delay_s = 30.0

# Maximum nesting depth for recursive th-run agents.
max_depth = 3

# Override the model's context window size (tokens). Leave commented to auto-detect.
# context_limit = 128000

# Prompt caching for the coordinator request prefix. "auto" adds cache
# breakpoints for Anthropic-family models (no-op for others); "off" disables it.
# prompt_cache = "auto"

# Safety-net compaction: compact once current context reaches this many tokens
# at any user- or tool-result boundary. Leave commented to rely only on the
# near-limit auto-compaction rule.
# compact_above_tokens = 80000

# Ceiling for read_agent_output(tail_bytes=...); larger requests are clamped
# and annotated with a banner naming the full log paths.
# read_output_max_tail_bytes = 16384

# Ceiling for one read_new_agent_output chunk entering coordinator context.
# read_new_output_max_bytes = 65536

# Persistence-only cap for tool-call results / tool-role messages in run.json
# (the full stream stays in the worker logs). Does not affect live context.
# run_log_tool_result_max_bytes = 8192

# Prevent repeated worker launches for an agent-template family after its
# JSONL stream reports a hard provider 429/rejection. Disable to retain the
# pre-circuit behavior. When the provider omits resetsAt, use this cooldown.
# rate_limit_circuit_breaker = true
# rate_limit_default_cooldown_s = 900

# Seconds to wait for running agents on /quit or Ctrl+C before force-killing.
shutdown_timeout_s = 10.0

# Minimum lifetime before kill_agent will refuse early termination.
min_agent_lifetime_before_kill_s = 600.0

# Restrict which agent types the coordinator can spawn. Claude requires an explicit
# user request even when included; leave it out for coordinator-only Claude use.
# allowed_agents = ["codex", "gemini", "claude", "grok", "antigravity", "openhands", "opencode", "pi", "harness"]

# Optional Jev decision layer. Export TYPESAFE_API_KEY (or JEV_API_KEY).
# [decision_router]
# enabled = false
# backend = "jev"
# api_url = "https://api.typesafe.ai/v1/systemone"
# model = "jev-latest"
# confidence_threshold = 0.85
# timeout_s = 3.0
# max_state_chars = 4000
# tool_routing = true

# Worker context rollover policy. Stage 2 records and checks this policy only;
# it does not automatically launch, resume, or terminate a worker.
# [worker_context]
# enabled = true
# soft_cap_tokens = 60000
# resume_max_tokens = 90000
# max_parked_sessions = 2
# parked_ttl_hours = 24
# disabled_agents = ["agy"]

# --- Experimental Codex subscription coordinator ---
# provider = "codex"
# model = "gpt-6.1-sol"   # codex-mini-latest is rejected for ChatGPT-account tokens
# codex_auth_path = ".team-harness/codex-auth.json"


# --- Harness Protocol role mapping (`th protocol`) ---
# Each MODE A/B/C role maps onto a worker agent, an optional model, and an
# optional reasoning effort. Roles: mode_a_worker_1, mode_a_worker_2,
# mode_a_final, mode_b_default, mode_c_design, mode_c_implement,
# mode_c_review. Fields: agent, model, effort.
#
# Precedence, highest first: `th protocol ... --set-role role.field=value`,
# then HARNESS_MODE_<ROLE>_{AGENT,MODEL,EFFORT} env vars, then these tables
# (project config.toml over global), then the built-in defaults, which
# use gpt-6.1-terra medium for Codex (TH-D29).
#
# [protocol.roles.mode_c_implement]
# agent = "codex"
# model = "gpt-6.1-terra"
# effort = "medium"
#
# [protocol.roles.mode_c_review]
# agent = "antigravity"
# model = "__AGY_DEFAULT_MODEL__"

"""
        + _STRUCTURED_AGENTS_BLOCK
    ).replace("__AGY_DEFAULT_MODEL__", AGY_DEFAULT_MODEL)


def _parse_allowed_agents(raw: str | list[str] | None) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, list):
        return [item.strip() for item in raw if item.strip()]
    return [item.strip() for item in raw.split(",") if item.strip()]


def _parse_provider(raw: object) -> str:
    provider = str(raw).strip().lower()
    if not provider:
        return "openai_compat"
    if provider == "openai_compat":
        return provider
    if provider == "codex":
        return provider
    if provider == "openrouter":
        warnings.warn(
            "Provider 'openrouter' is deprecated; use 'openai_compat' instead.",
            stacklevel=2,
        )
        return "openai_compat"
    raise SystemExit(
        f"Invalid provider {provider!r}. Expected one of: 'openai_compat', 'codex'."
    )


def _coordinator_file_key(
    *,
    local_section: dict[str, object],
    local_config_path: Path | None,
    global_section: dict[str, object],
    global_config_path: Path | None,
    new_key: str,
    old_key: str,
) -> tuple[str, bool, str | None, Path | None]:
    for section, config_path, scope in (
        (local_section, local_config_path, "local"),
        (global_section, global_config_path, "global"),
    ):
        if config_path is None:
            continue
        has_new = new_key in section
        has_old = old_key in section if old_key != new_key else False
        if not has_new and not has_old:
            continue
        if has_new and has_old:
            warnings.warn(
                f"Both coordinator.{old_key} and coordinator.{new_key} are set in the "
                f"{scope} config; coordinator.{new_key} wins.",
                stacklevel=2,
            )
        if has_new:
            value = section.get(new_key)
            return True, False, value if isinstance(value, str) else None, config_path
        value = section.get(old_key)
        return True, True, value if isinstance(value, str) else None, config_path
    return False, False, None, None


def _parse_string_tuple(raw: object, *, key: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SystemExit(f"agents.*.{key} must be an array of strings.")
    values: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise SystemExit(f"agents.*.{key} must be an array of strings.")
        values.append(item)
    return tuple(values)


def _parse_field_path(raw: object) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        parts = tuple(part for part in raw.split(".") if part)
        return parts or None
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        return tuple(raw)
    raise SystemExit("agents.*.session_capture.field_path must be a string or array.")


def _parse_session_capture(raw: object) -> SessionCapture | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise SystemExit("agents.*.session_capture must be a table.")
    strategy = raw.get("strategy")
    if strategy is None:
        strategy_value: Literal["stream_json_event", "pre_generated_uuid"] | None = None
    elif isinstance(strategy, str) and strategy in {
        "stream_json_event",
        "pre_generated_uuid",
    }:
        strategy_value = cast(
            Literal["stream_json_event", "pre_generated_uuid"], strategy
        )
    else:
        raise SystemExit(
            "agents.*.session_capture.strategy must be "
            "'stream_json_event' or 'pre_generated_uuid'."
        )
    match = raw.get("match")
    match_value: dict[str, str] | None = None
    if match is not None:
        if not isinstance(match, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in match.items()
        ):
            raise SystemExit(
                "agents.*.session_capture.match must be a table of string values."
            )
        match_value = dict(match)
    field_path_value = _parse_field_path(raw.get("field_path"))
    capture = SessionCapture(
        strategy=strategy_value, match=match_value, field_path=field_path_value
    )
    if capture.strategy == "stream_json_event" and (
        capture.match is None or capture.field_path is None
    ):
        raise SystemExit(
            "agents.*.session_capture.strategy='stream_json_event' requires "
            "match and field_path."
        )
    return capture


def _reject_legacy_agent_templates(
    data: dict[str, object], source_path: Path | None
) -> None:
    """Raise a clear migration error if any `[agents.<name>]` table in the
    given raw TOML data still uses the legacy single-string `template` form.

    Called once per source file (global and local) so the error can name
    the exact file the offending key came from — after `_deep_merge` that
    information is lost.
    """

    agents = data.get("agents")
    if not isinstance(agents, dict):
        return
    for agent_name, section in agents.items():
        if not isinstance(agent_name, str) or not isinstance(section, dict):
            continue
        if "template" in section:
            origin = str(source_path) if source_path is not None else "<inline>"
            raise SystemExit(
                f"agents.{agent_name}.template is no longer supported "
                f"(in {origin}).\n"
                "The single-string template form was removed in team-harness "
                "after #16. Migrate to the structured form, e.g.:\n\n"
                f"    [agents.{agent_name}]\n"
                '    command = ["codex", "exec"]\n'
                "    shared_flags = ["
                '"--dangerously-bypass-approvals-and-sandbox", "--json"]\n\n'
                "See README.md → 'Adding custom agent types' for the full schema "
                "(command / shared_flags / resume_prefix / resume_flags / "
                "session_capture / model_flag / deduplicate_flags), or run "
                "`th init --force` to regenerate a structured sample config."
            )


def _structured_agent_keys_present(section: dict[str, object]) -> bool:
    return any(
        key in section
        for key in (
            "command",
            "shared_flags",
            "resume_prefix",
            "resume_flags",
            "prompt_flag",
            "prompt_position",
            "model_flag",
            "model_env_vars",
            "default_model",
            "reasoning_effort",
            "reasoning_effort_flag",
            "provider_env",
            "deduplicate_flags",
            "session_capture",
        )
    )


def _parse_provider_env(raw: object, *, agent_name: str) -> tuple[tuple[str, str], ...]:
    """Parse a `provider_env` config value into a frozen tuple of
    `(name, value)` pairs. Accepts either the TOML table form::

        [agents.claude.provider_env]
        ANTHROPIC_BASE_URL = "..."

    or the list-of-pairs form::

        provider_env = [["ANTHROPIC_BASE_URL", "..."]]
    """

    if isinstance(raw, dict):
        pairs: list[tuple[str, str]] = []
        for key, value in raw.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise SystemExit(
                    f"agents.{agent_name}.provider_env entries must map "
                    "string names to string values."
                )
            pairs.append((key, value))
        return tuple(pairs)
    if isinstance(raw, list):
        pairs = []
        for item in raw:
            if (
                not isinstance(item, list)
                or len(item) != 2
                or not all(isinstance(x, str) for x in item)
            ):
                raise SystemExit(
                    f"agents.{agent_name}.provider_env list entries must be "
                    "two-element [name, value] pairs of strings."
                )
            pairs.append((item[0], item[1]))
        return tuple(pairs)
    raise SystemExit(
        f"agents.{agent_name}.provider_env must be a table or a list of "
        "[name, value] pairs."
    )


def _parse_agent_template(agent_name: str, section: dict[str, object]) -> AgentTemplate:
    base = DEFAULT_AGENT_TEMPLATES.get(agent_name)
    command_raw = section.get("command")
    if command_raw is None:
        if base is None:
            raise SystemExit(
                f"agents.{agent_name}.command is required for structured custom agents."
            )
        command = base.command
    else:
        command = _parse_string_tuple(command_raw, key="command")
        if not command:
            raise SystemExit(f"agents.{agent_name}.command must not be empty.")

    prompt_position_raw = section.get("prompt_position")
    prompt_position: Literal["tail", "after_command"]
    if prompt_position_raw is None:
        prompt_position = base.prompt_position if base else "tail"
    elif isinstance(prompt_position_raw, str) and prompt_position_raw in {
        "tail",
        "after_command",
    }:
        prompt_position = cast(Literal["tail", "after_command"], prompt_position_raw)
    else:
        raise SystemExit(
            f"agents.{agent_name}.prompt_position must be 'tail' or 'after_command'."
        )

    def _string_or_none(raw: object, *, key: str, fallback: str | None) -> str | None:
        if raw is None:
            return fallback
        if raw is False:
            return None
        if isinstance(raw, str):
            return raw
        raise SystemExit(f"agents.{agent_name}.{key} must be a string.")

    shared_flags = (
        _parse_string_tuple(section["shared_flags"], key="shared_flags")
        if "shared_flags" in section
        else base.shared_flags
        if base
        else ()
    )
    resume_prefix = (
        _parse_string_tuple(section["resume_prefix"], key="resume_prefix")
        if "resume_prefix" in section
        else base.resume_prefix
        if base
        else ()
    )
    resume_flags = (
        _parse_string_tuple(section["resume_flags"], key="resume_flags")
        if "resume_flags" in section
        else base.resume_flags
        if base
        else ()
    )
    prompt_flag = _string_or_none(
        section.get("prompt_flag"),
        key="prompt_flag",
        fallback=base.prompt_flag if base else None,
    )
    model_flag = _string_or_none(
        section.get("model_flag"),
        key="model_flag",
        fallback=base.model_flag if base else "--model",
    )
    model_env_vars = (
        _parse_string_tuple(section["model_env_vars"], key="model_env_vars")
        if "model_env_vars" in section
        else base.model_env_vars
        if base
        else ()
    )
    # `default_model` accepts:
    #   - absent (key not present)                → inherit from base
    #   - `false`                                  → explicitly clear (None)
    #   - `""` (empty string)                      → explicitly clear (None)
    #   - any non-empty string                     → use that value
    if "default_model" not in section:
        default_model = base.default_model if base else None
    else:
        default_model_raw = section["default_model"]
        if default_model_raw is False or default_model_raw == "":
            default_model = None
        elif isinstance(default_model_raw, str):
            default_model = default_model_raw
        else:
            raise SystemExit(
                f"agents.{agent_name}.default_model must be a string, "
                "false, or omitted."
            )

    # `reasoning_effort` — same inheritance/clearing semantics as default_model.
    if "reasoning_effort" not in section:
        reasoning_effort = base.reasoning_effort if base else None
    else:
        reasoning_effort_raw = section["reasoning_effort"]
        if reasoning_effort_raw is False or reasoning_effort_raw == "":
            reasoning_effort = None
        elif isinstance(reasoning_effort_raw, str):
            reasoning_effort = reasoning_effort_raw
        else:
            raise SystemExit(
                f"agents.{agent_name}.reasoning_effort must be a string, "
                "false, or omitted."
            )

    # `reasoning_effort_flag` — list of argv token strings with optional
    # `{effort}` placeholders. Inherits from base when absent.
    reasoning_effort_flag = (
        _parse_string_tuple(
            section["reasoning_effort_flag"], key="reasoning_effort_flag"
        )
        if "reasoning_effort_flag" in section
        else base.reasoning_effort_flag
        if base
        else ()
    )

    # `provider_env` — accepts TOML table form or list-of-pairs form.
    if "provider_env" not in section:
        provider_env = base.provider_env if base else ()
    else:
        provider_env = _parse_provider_env(
            section["provider_env"], agent_name=agent_name
        )

    deduplicate_flags = (
        _parse_string_tuple(section["deduplicate_flags"], key="deduplicate_flags")
        if "deduplicate_flags" in section
        else base.deduplicate_flags
        if base
        else ()
    )

    session_capture = (
        _parse_session_capture(section["session_capture"])
        if "session_capture" in section
        else base.session_capture
        if base
        else None
    )
    return AgentTemplate(
        command=command,
        shared_flags=shared_flags,
        resume_prefix=resume_prefix,
        resume_flags=resume_flags,
        prompt_flag=prompt_flag,
        prompt_position=prompt_position,
        model_flag=model_flag,
        model_env_vars=model_env_vars,
        default_model=default_model,
        reasoning_effort=reasoning_effort,
        reasoning_effort_flag=reasoning_effort_flag,
        provider_env=provider_env,
        deduplicate_flags=deduplicate_flags,
        session_capture=session_capture,
    )


def load_protocol_role_tables(start: Path | None = None) -> dict[str, dict[str, str]]:
    """Read `[protocol.roles.<role>]` tables from the config.toml layers.

    The Harness Protocol maps each role (``mode_c_implement``, ``mode_a_final``,
    ...) onto an agent backend plus an optional model and reasoning effort.
    Those knobs used to be reachable only through ``HARNESS_MODE_*`` environment
    variables, which left the documented config.toml layers out of the chain
    entirely. This returns the global-then-local merged section so
    ``load_protocol_config`` can slot it in below the environment and above the
    protocol defaults.

    Values are returned as plain strings keyed by role name, e.g.
    ``{"mode_c_implement": {"agent": "codex", "model": "gpt-6.1-terra"}}``.
    Unparseable entries are dropped here rather than raising, so an unrelated
    typo in a rarely used table cannot break every protocol run; role and field
    names are validated by the protocol layer that consumes this.
    """
    merged = _merged_config_layers(start)
    roles = _get_section(_get_section(merged, "protocol"), "roles")

    tables: dict[str, dict[str, str]] = {}
    for role_name, table in roles.items():
        if not isinstance(table, dict):
            continue
        fields = {
            key: value.strip()
            for key, value in cast(dict[str, object], table).items()
            if isinstance(value, str) and value.strip()
        }
        if fields:
            tables[role_name] = fields
    return tables


def _merged_config_layers(start: Path | None = None) -> dict[str, object]:
    """Global-then-local config.toml data, merged, for readers outside load_config."""

    start_dir = (start or Path.cwd()).resolve()
    global_path = CONFIG_PATH.resolve() if CONFIG_PATH.exists() else None
    local_path = find_local_config(start_dir)
    if (
        global_path is not None
        and local_path is not None
        and local_path.resolve() == global_path.resolve()
    ):
        local_path = None
    return _deep_merge(
        base=_load_toml_file(global_path) if global_path else {},
        override=_load_toml_file(local_path) if local_path else {},
    )


_TRUE_STRINGS = frozenset({"1", "true", "yes", "on"})
_FALSE_STRINGS = frozenset({"0", "false", "no", "off"})


def _parse_context_graph(config_data: dict[str, object]) -> ContextGraphSettings:
    """Parse the ``[context_graph]`` table plus ``TEAM_HARNESS_CONTEXT_GRAPH``.

    The env var only toggles ``enabled`` (so a single run can try the feature
    without editing config.toml); the other keys come from the table.
    """

    section = _get_section(config_data, "context_graph")
    defaults = ContextGraphSettings()

    enabled_raw = section.get("enabled", defaults.enabled)
    if not isinstance(enabled_raw, bool):
        raise SystemExit("context_graph.enabled must be true or false")
    enabled = enabled_raw
    env_enabled = os.environ.get("TEAM_HARNESS_CONTEXT_GRAPH")
    if env_enabled is not None and env_enabled.strip():
        value = env_enabled.strip().lower()
        if value in _TRUE_STRINGS:
            enabled = True
        elif value in _FALSE_STRINGS:
            enabled = False
        else:
            raise SystemExit(
                "TEAM_HARNESS_CONTEXT_GRAPH must be one of 1/0, true/false, "
                f"yes/no, on/off (got {env_enabled!r})"
            )

    command = defaults.command
    if "command" in section:
        command_raw = section["command"]
        if (
            not isinstance(command_raw, list)
            or not command_raw
            or not all(isinstance(item, str) and item for item in command_raw)
        ):
            raise SystemExit(
                "context_graph.command must be a non-empty array of strings."
            )
        command = tuple(cast(list[str], command_raw))

    timeout_raw = section.get("build_timeout_s", defaults.build_timeout_s)
    if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, int | float):
        raise SystemExit("context_graph.build_timeout_s must be a number")

    graphs_dir = section.get("graphs_dir", defaults.graphs_dir)
    if not isinstance(graphs_dir, str):
        raise SystemExit("context_graph.graphs_dir must be a string")

    return ContextGraphSettings(
        enabled=enabled,
        command=command,
        build_timeout_s=float(timeout_raw),
        graphs_dir=graphs_dir,
    )


def _parse_decision_router(config_data: dict[str, object]) -> DecisionRouterSettings:
    section = _get_section(config_data, "decision_router")
    defaults = DecisionRouterSettings()
    values: dict[str, object] = {
        "enabled": section.get("enabled", defaults.enabled),
        "backend": section.get("backend", defaults.backend),
        "api_url": section.get("api_url", defaults.api_url),
        "model": section.get("model", defaults.model),
        "confidence_threshold": section.get(
            "confidence_threshold", defaults.confidence_threshold
        ),
        "timeout_s": section.get("timeout_s", defaults.timeout_s),
        "max_state_chars": section.get("max_state_chars", defaults.max_state_chars),
        "tool_routing": section.get("tool_routing", defaults.tool_routing),
    }
    env_enabled = os.environ.get("TEAM_HARNESS_JEV")
    if env_enabled is not None and env_enabled.strip():
        normalized = env_enabled.strip().lower()
        if normalized in _TRUE_STRINGS:
            values["enabled"] = True
        elif normalized in _FALSE_STRINGS:
            values["enabled"] = False
        else:
            raise SystemExit(
                "TEAM_HARNESS_JEV must be one of 1/0, true/false, yes/no, on/off"
            )
    for key in ("enabled", "tool_routing"):
        if not isinstance(values[key], bool):
            raise SystemExit(f"decision_router.{key} must be true or false")
    for key in ("backend", "api_url", "model"):
        if not isinstance(values[key], str) or not values[key]:
            raise SystemExit(f"decision_router.{key} must be a non-empty string")
    for key in ("confidence_threshold", "timeout_s"):
        if isinstance(values[key], bool) or not isinstance(values[key], int | float):
            raise SystemExit(f"decision_router.{key} must be a number")
    if isinstance(values["max_state_chars"], bool) or not isinstance(
        values["max_state_chars"], int
    ):
        raise SystemExit("decision_router.max_state_chars must be an integer")
    try:
        return DecisionRouterSettings(
            enabled=cast(bool, values["enabled"]),
            backend=cast(str, values["backend"]),
            api_url=cast(str, values["api_url"]),
            model=cast(str, values["model"]),
            confidence_threshold=float(
                cast(int | float, values["confidence_threshold"])
            ),
            timeout_s=float(cast(int | float, values["timeout_s"])),
            max_state_chars=cast(int, values["max_state_chars"]),
            tool_routing=cast(bool, values["tool_routing"]),
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


def _parse_worker_context(config_data: dict[str, object]) -> WorkerContextSettings:
    """Parse `[worker_context]` with environment overrides for explicit callers."""

    section = _get_section(config_data, "worker_context")
    defaults = WorkerContextSettings()
    values: dict[str, object] = {
        "enabled": section.get("enabled", defaults.enabled),
        "soft_cap_tokens": section.get("soft_cap_tokens", defaults.soft_cap_tokens),
        "resume_max_tokens": section.get(
            "resume_max_tokens", defaults.resume_max_tokens
        ),
        "max_parked_sessions": section.get(
            "max_parked_sessions", defaults.max_parked_sessions
        ),
        "parked_ttl_hours": section.get("parked_ttl_hours", defaults.parked_ttl_hours),
        "disabled_agents": section.get(
            "disabled_agents", list(defaults.disabled_agents)
        ),
    }
    env_prefix = "TEAM_HARNESS_WORKER_CONTEXT_"
    env_enabled = os.environ.get(env_prefix + "ENABLED")
    if env_enabled is not None and env_enabled.strip():
        normalized = env_enabled.strip().lower()
        if normalized in _TRUE_STRINGS:
            values["enabled"] = True
        elif normalized in _FALSE_STRINGS:
            values["enabled"] = False
        else:
            raise SystemExit(
                "TEAM_HARNESS_WORKER_CONTEXT_ENABLED must be one of 1/0, "
                "true/false, yes/no, on/off"
            )
    for key in (
        "soft_cap_tokens",
        "resume_max_tokens",
        "max_parked_sessions",
        "parked_ttl_hours",
    ):
        env_value = os.environ.get(env_prefix + key.upper())
        if env_value is not None and env_value.strip():
            try:
                values[key] = int(env_value)
            except ValueError:
                raise SystemExit(
                    f"{env_prefix}{key.upper()} must be an integer"
                ) from None
    disabled_agents = values["disabled_agents"]
    env_agents = os.environ.get(env_prefix + "DISABLED_AGENTS")
    if env_agents is not None:
        disabled_agents = [
            item.strip() for item in env_agents.split(",") if item.strip()
        ]
    if not isinstance(values["enabled"], bool):
        raise SystemExit("worker_context.enabled must be true or false")
    if not isinstance(disabled_agents, list) or not all(
        isinstance(item, str) and item for item in disabled_agents
    ):
        raise SystemExit("worker_context.disabled_agents must be an array of strings")
    for key in (
        "soft_cap_tokens",
        "resume_max_tokens",
        "max_parked_sessions",
        "parked_ttl_hours",
    ):
        if isinstance(values[key], bool) or not isinstance(values[key], int):
            raise SystemExit(f"worker_context.{key} must be an integer")
    try:
        return WorkerContextSettings(
            enabled=values["enabled"],  # type: ignore[arg-type]
            soft_cap_tokens=values["soft_cap_tokens"],  # type: ignore[arg-type]
            resume_max_tokens=values["resume_max_tokens"],  # type: ignore[arg-type]
            max_parked_sessions=values["max_parked_sessions"],  # type: ignore[arg-type]
            parked_ttl_hours=values["parked_ttl_hours"],  # type: ignore[arg-type]
            disabled_agents=tuple(disabled_agents),
        )
    except WorkerContextError as exc:
        raise SystemExit(str(exc)) from None


def load_worker_context_settings(start: Path | None = None) -> WorkerContextSettings:
    """Read the standard global/project environment-aware context policy."""

    return _parse_worker_context(_merged_config_layers(start))


def load_context_graph_settings(start: Path | None = None) -> ContextGraphSettings:
    """``[context_graph]`` from the config.toml layers relative to *start*.

    For callers that do not go through ``load_config`` — the protocol runner
    builds its own ``Config`` and reads config.toml relative to the target
    repo, the same way ``load_protocol_role_tables`` does.
    """

    return _parse_context_graph(_merged_config_layers(start))


def find_local_config(start: Path | None = None) -> Path | None:
    current = (start or Path.cwd()).resolve()
    while True:
        candidate = current / LOCAL_CONFIG_DIR_NAME / "config.toml"
        if candidate.is_file():
            return candidate
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _deep_merge(
    base: dict[str, object], override: dict[str, object]
) -> dict[str, object]:
    merged = dict(base)
    for key, override_value in override.items():
        base_value = merged.get(key)
        if isinstance(base_value, dict) and isinstance(override_value, dict):
            merged[key] = _deep_merge(base=base_value, override=override_value)
            continue
        merged[key] = override_value
    return merged


def _load_toml_file(path: Path) -> dict[str, object]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise SystemExit(f"Invalid TOML in {path}: {exc}") from exc
    return data


def _get_section(data: dict[str, object], key: str) -> dict[str, object]:
    section = data.get(key, {})
    if isinstance(section, dict):
        return section
    return {}


def _resolve_config_prompt_path(config_path: Path, file_path: str) -> Path:
    prompt_path = Path(file_path).expanduser()
    if prompt_path.is_absolute():
        return prompt_path
    return (config_path.parent / prompt_path).resolve()


def _read_prompt_file(path: Path, *, label: str) -> str:
    try:
        size_bytes = path.stat().st_size
    except FileNotFoundError:
        raise
    except PermissionError as exc:
        raise SystemExit(f"Cannot read {label} {path}: permission denied.") from exc
    except OSError as exc:
        raise SystemExit(f"Cannot read {label} {path}: {exc}") from exc

    if size_bytes > PROMPT_FILE_MAX_BYTES:
        raise SystemExit(
            f"Cannot read {label} {path}: file exceeds {PROMPT_FILE_MAX_BYTES} bytes."
        )

    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise
    except PermissionError as exc:
        raise SystemExit(f"Cannot read {label} {path}: permission denied.") from exc
    except UnicodeDecodeError as exc:
        raise SystemExit(f"Cannot read {label} {path}: file must be UTF-8.") from exc
    except OSError as exc:
        raise SystemExit(f"Cannot read {label} {path}: {exc}") from exc


def _resolve_base_prompt_text(
    *,
    local_section: dict[str, object],
    local_config_path: Path | None,
    global_section: dict[str, object],
    global_config_path: Path | None,
    new_key: str,
    old_key: str | None = None,
    fallback: str,
) -> str:
    configured, used_old_key, file_path, source_config_path = _coordinator_file_key(
        local_section=local_section,
        local_config_path=local_config_path,
        global_section=global_section,
        global_config_path=global_config_path,
        new_key=new_key,
        old_key=old_key or new_key,
    )
    if not configured:
        return fallback
    display_key = old_key if used_old_key and old_key is not None else new_key
    if used_old_key and old_key is not None:
        warnings.warn(
            f"coordinator.{old_key} is deprecated; rename it to "
            f"coordinator.{new_key}. The old key will be removed in 1.0.",
            stacklevel=2,
        )
    if not file_path or not file_path.strip() or source_config_path is None:
        warnings.warn(
            f"Configured coordinator.{display_key} is empty; falling back to built-in "
            "base prompt.",
            stacklevel=2,
        )
        return fallback

    resolved_path = _resolve_config_prompt_path(source_config_path, file_path)
    try:
        text = _read_prompt_file(resolved_path, label=f"coordinator.{display_key}")
    except FileNotFoundError:
        warnings.warn(
            f"Configured coordinator.{display_key} {resolved_path} was not found; "
            "falling back to the built-in base prompt.",
            stacklevel=2,
        )
        return fallback

    if not text.strip():
        warnings.warn(
            f"Configured coordinator.{display_key} {resolved_path} is empty; falling "
            "back to the built-in base prompt.",
            stacklevel=2,
        )
        return fallback
    return text


def _resolve_optional_prompt_text(
    *,
    local_section: dict[str, object],
    local_config_path: Path | None,
    global_section: dict[str, object],
    global_config_path: Path | None,
    key: str,
    fallback: str,
) -> str:
    configured, _, file_path, source_config_path = _coordinator_file_key(
        local_section=local_section,
        local_config_path=local_config_path,
        global_section=global_section,
        global_config_path=global_config_path,
        new_key=key,
        old_key=key,
    )
    if (
        not configured
        or not file_path
        or not file_path.strip()
        or source_config_path is None
    ):
        return fallback

    resolved_path = _resolve_config_prompt_path(source_config_path, file_path)
    try:
        text = _read_prompt_file(resolved_path, label=f"coordinator.{key}")
    except FileNotFoundError:
        return fallback
    if not text.strip():
        return fallback
    return text


def _read_cli_prompt_extension(cli_system_prompt_file: str, cwd: Path) -> str:
    prompt_path = Path(cli_system_prompt_file).expanduser()
    if not prompt_path.is_absolute():
        prompt_path = (cwd / prompt_path).resolve()
    try:
        return _read_prompt_file(prompt_path, label="CLI --system-prompt-file")
    except FileNotFoundError:
        raise SystemExit(f"CLI --system-prompt-file not found: {prompt_path}") from None


def _coordinator_int(
    coordinator: dict[str, object], key: str, default: int | float
) -> int:
    raw = cast(int | float | str, coordinator.get(key, default))
    return int(raw)


def _coordinator_float(
    coordinator: dict[str, object], key: str, default: float
) -> float:
    raw = cast(int | float | str, coordinator.get(key, default))
    return float(raw)


def _coordinator_bool(coordinator: dict[str, object], key: str, default: bool) -> bool:
    raw = coordinator.get(key, default)
    if not isinstance(raw, bool):
        raise ValueError(f"coordinator.{key} must be a boolean")
    return raw


def load_config(
    *,
    provider: str | None = None,
    model: str | None = None,
    api_base: str | None = None,
    api_key: str | None = None,
    codex_auth_path: str | None = None,
    max_retries: int | None = None,
    retry_base_delay_s: float | None = None,
    retry_max_delay_s: float | None = None,
    max_depth: int | None = None,
    compact_above_tokens: int | None = None,
    prompt_cache: str | None = None,
    rate_limit_circuit_breaker: bool | None = None,
    rate_limit_default_cooldown_s: int | None = None,
    system_prompt: str | None = None,
    cli_system_prompt_file: str | None = None,
    allowed_agents: str | None = None,
    output_dir: str | None = None,
    cwd: str | None = None,
) -> Config:
    start_dir = Path(cwd).resolve() if cwd else Path.cwd().resolve()
    global_path = CONFIG_PATH.resolve() if CONFIG_PATH.exists() else None
    local_path = find_local_config(start_dir)
    if (
        global_path is not None
        and local_path is not None
        and local_path.resolve() == global_path.resolve()
    ):
        local_path = None

    global_data = _load_toml_file(global_path) if global_path else {}
    local_data = _load_toml_file(local_path) if local_path else {}

    # Validate each source file separately BEFORE deep-merge so the
    # migration error can cite the exact file that still contains a
    # legacy `template = "..."` key.
    _reject_legacy_agent_templates(global_data, global_path)
    _reject_legacy_agent_templates(local_data, local_path)

    global_coordinator = _get_section(global_data, "coordinator")
    local_coordinator = _get_section(local_data, "coordinator")
    config_data = _deep_merge(base=global_data, override=local_data)

    coordinator = _get_section(config_data, "coordinator")
    agents_section = config_data.get("agents", {})
    if not isinstance(agents_section, dict):
        agents_section = {}

    agent_templates: dict[str, AgentTemplate] = {}
    for agent_name, section in agents_section.items():
        if isinstance(agent_name, str) and isinstance(section, dict):
            if _structured_agent_keys_present(section):
                agent_templates[agent_name] = _parse_agent_template(agent_name, section)

    prompt_parts: list[str] = []
    operating_policy = _resolve_optional_prompt_text(
        local_section=local_coordinator,
        local_config_path=local_path,
        global_section=global_coordinator,
        global_config_path=global_path,
        key="operating_policy_file",
        fallback="",
    )
    if operating_policy:
        prompt_parts.append(operating_policy)
    config_prompt = coordinator.get("system_prompt")
    if isinstance(config_prompt, str) and config_prompt:
        prompt_parts.append(config_prompt)
    if system_prompt:
        prompt_parts.append(system_prompt)
    if cli_system_prompt_file:
        prompt_parts.append(
            _read_cli_prompt_extension(cli_system_prompt_file, start_dir)
        )

    coordinator_system_message = _resolve_base_prompt_text(
        local_section=local_coordinator,
        local_config_path=local_path,
        global_section=global_coordinator,
        global_config_path=global_path,
        new_key="coordinator_system_message_file",
        old_key="coordinator_prompt_file",
        fallback=COORDINATOR_PROMPT,
    )
    worker_suffix = _resolve_optional_prompt_text(
        local_section=local_coordinator,
        local_config_path=local_path,
        global_section=global_coordinator,
        global_config_path=global_path,
        key="worker_suffix_file",
        fallback="",
    )
    worker_footer = _resolve_optional_prompt_text(
        local_section=local_coordinator,
        local_config_path=local_path,
        global_section=global_coordinator,
        global_config_path=global_path,
        key="worker_footer_file",
        fallback=DEFAULT_WORKER_FOOTER,
    )

    env_model = os.environ.get("TEAM_HARNESS_MODEL")
    env_api_base = os.environ.get("TEAM_HARNESS_API_BASE")
    env_provider = os.environ.get("TEAM_HARNESS_PROVIDER")
    env_codex_auth_path = os.environ.get("TEAM_HARNESS_CODEX_AUTH_PATH")
    env_api_key = os.environ.get("OPENROUTER_API_KEY") or os.environ.get(
        "OPENAI_API_KEY"
    )
    cli_allowed_agents = _parse_allowed_agents(allowed_agents)
    provider_value = _parse_provider(
        provider
        if provider is not None
        else env_provider or coordinator.get("provider", Config.provider)
    )
    raw_model = model if model is not None else env_model or coordinator.get("model")
    raw_api_base = (
        api_base
        if api_base is not None
        else env_api_base or coordinator.get("api_base")
    )

    return Config(
        provider=provider_value,
        model=str(raw_model)
        if raw_model
        else "gpt-6.1-sol"
        if provider_value == "openai_compat"
        # ChatGPT-subscription Codex accounts (this provider's whole point —
        # see auth.py) reject "codex-mini-latest": confirmed live against
        # https://chatgpt.com/backend-api/codex/responses on 2026-09-18,
        # error: "The 'codex-mini-latest' model is not supported when using
        # Codex with a ChatGPT account." gpt-6.1-sol is not codex-specific
        # (it is the same default as openai_compat above) but it is the one
        # verified to work for a ChatGPT-account token.
        else "gpt-6.1-sol",
        api_base=str(raw_api_base)
        if raw_api_base
        else "https://openrouter.ai/api/v1"
        if provider_value == "openai_compat"
        else "",
        api_key=api_key
        if api_key is not None
        else env_api_key or str(coordinator.get("api_key", "")),
        codex_auth_path=codex_auth_path
        if codex_auth_path is not None
        else env_codex_auth_path or str(coordinator.get("codex_auth_path", "")),
        max_retries=max_retries
        if max_retries is not None
        else _coordinator_int(coordinator, "max_retries", Config.max_retries),
        retry_base_delay_s=retry_base_delay_s
        if retry_base_delay_s is not None
        else _coordinator_float(
            coordinator, "retry_base_delay_s", Config.retry_base_delay_s
        ),
        retry_max_delay_s=retry_max_delay_s
        if retry_max_delay_s is not None
        else _coordinator_float(
            coordinator, "retry_max_delay_s", Config.retry_max_delay_s
        ),
        max_depth=max_depth
        if max_depth is not None
        else _coordinator_int(coordinator, "max_depth", Config.max_depth),
        coordinator_system_message=coordinator_system_message,
        coordinator_prompt=coordinator_system_message,
        worker_suffix=worker_suffix,
        worker_footer=worker_footer,
        system_prompt_extension="\n\n".join(part for part in prompt_parts if part),
        output_dir=output_dir
        if output_dir is not None
        else str(coordinator.get("output_dir", Config.output_dir)),
        context_limit=(
            int(cast(int | str, coordinator["context_limit"]))
            if coordinator.get("context_limit") is not None
            else None
        ),
        prompt_cache=prompt_cache
        if prompt_cache is not None
        else str(coordinator.get("prompt_cache", Config.prompt_cache)),
        compact_above_tokens=compact_above_tokens
        if compact_above_tokens is not None
        else (
            int(cast(int | str, coordinator["compact_above_tokens"]))
            if coordinator.get("compact_above_tokens") is not None
            else None
        ),
        read_output_max_tail_bytes=_coordinator_int(
            coordinator, "read_output_max_tail_bytes", Config.read_output_max_tail_bytes
        ),
        read_new_output_max_bytes=_coordinator_int(
            coordinator, "read_new_output_max_bytes", Config.read_new_output_max_bytes
        ),
        run_log_tool_result_max_bytes=_coordinator_int(
            coordinator,
            "run_log_tool_result_max_bytes",
            Config.run_log_tool_result_max_bytes,
        ),
        rate_limit_circuit_breaker=(
            rate_limit_circuit_breaker
            if rate_limit_circuit_breaker is not None
            else _coordinator_bool(
                coordinator,
                "rate_limit_circuit_breaker",
                Config.rate_limit_circuit_breaker,
            )
        ),
        rate_limit_default_cooldown_s=(
            rate_limit_default_cooldown_s
            if rate_limit_default_cooldown_s is not None
            else _coordinator_int(
                coordinator,
                "rate_limit_default_cooldown_s",
                Config.rate_limit_default_cooldown_s,
            )
        ),
        shutdown_timeout_s=_coordinator_float(
            coordinator, "shutdown_timeout_s", Config.shutdown_timeout_s
        ),
        min_agent_lifetime_before_kill_s=_coordinator_float(
            coordinator,
            "min_agent_lifetime_before_kill_s",
            Config.min_agent_lifetime_before_kill_s,
        ),
        worker_isolate_mcp=(
            os.environ.get("TEAM_HARNESS_WORKER_ISOLATE_MCP", "").strip().lower()
            in _TRUE_STRINGS
            if os.environ.get("TEAM_HARNESS_WORKER_ISOLATE_MCP", "").strip()
            else _coordinator_bool(
                coordinator,
                "worker_isolate_mcp",
                _coordinator_bool(
                    coordinator, "worker_strict_preamble", Config.worker_isolate_mcp
                ),
            )
        ),
        worker_strict_preamble=(
            os.environ.get("TEAM_HARNESS_WORKER_ISOLATE_MCP", "").strip().lower()
            in _TRUE_STRINGS
            if os.environ.get("TEAM_HARNESS_WORKER_ISOLATE_MCP", "").strip()
            else _coordinator_bool(
                coordinator,
                "worker_isolate_mcp",
                _coordinator_bool(
                    coordinator, "worker_strict_preamble", Config.worker_isolate_mcp
                ),
            )
        ),
        allowed_agents=cli_allowed_agents
        if cli_allowed_agents is not None
        else _parse_allowed_agents(
            cast(str | list[str] | None, coordinator.get("allowed_agents"))
        ),
        agent_templates=agent_templates,
        context_graph=_parse_context_graph(config_data),
        decision_router=_parse_decision_router(config_data),
        worker_context=_parse_worker_context(config_data),
        cwd=str(start_dir),
        global_config_path=global_path,
        local_config_path=local_path,
    )
