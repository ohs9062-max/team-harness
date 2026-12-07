# pyright: reportMissingParameterType=false

import asyncio
import atexit
import os
from pathlib import Path
import shutil
import sys
import tempfile

# Establish HOME before application modules cache paths during test collection.
_test_home = tempfile.mkdtemp(prefix="th-test-home-")
atexit.register(shutil.rmtree, _test_home, ignore_errors=True)
os.environ["HOME"] = _test_home
os.environ["TH_NO_DAEMON"] = "1"
os.environ["TH_WATCH_DIR"] = str(Path(os.environ["HOME"]) / "watch")
os.environ["PATH"] = (
    str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")
)
for _key in (
    "TH_INBOX_OWNER",
    "TH_WORKSPACE",
    "CLAUDE_PROJECT_DIR",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_PID",
    "TH_ROLE",
    "TH_SESSION_KEY",
    "TH_JOB_TASK",
    "TH_WORKER_OUTPUT_DIR",
    "TH_WORKER_ALLOW_PATHS",
    "ORCA_PANE_KEY",
):
    os.environ.pop(_key, None)

import pytest  # noqa: E402

from team_harness.agents.manager import AgentManager  # noqa: E402
from team_harness.config import Config  # noqa: E402
from team_harness.tracking.context import ContextTracker  # noqa: E402


def _maintenance_leaks(base: Path, proc: Path = Path("/proc")) -> list[str]:
    """Find maintenance processes belonging to this pytest temporary tree."""
    leaks = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            args = (entry / "cmdline").read_bytes().split(b"\0")
            env = (entry / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"team_harness.maintenance" not in args:
            continue
        if not any(value.startswith(b"PYTEST_CURRENT_TEST=") for value in env):
            continue
        prefix = os.fsencode(str(base)) + b"/"
        if any(value.partition(b"=")[2].startswith(prefix) for value in env):
            leaks.append(entry.name)
    return sorted(leaks, key=int)


_session_tmp_base: Path | None = None


@pytest.fixture(scope="session", autouse=True)
def record_session_tmp_base(tmp_path_factory: pytest.TempPathFactory) -> None:
    global _session_tmp_base
    _session_tmp_base = tmp_path_factory.getbasetemp()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if _session_tmp_base is None or not Path("/proc").is_dir():
        return
    leaks = _maintenance_leaks(_session_tmp_base)
    if leaks:
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_sep(
                "=", "Leaked maintenance process PIDs: " + ", ".join(leaks), red=True
            )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture(autouse=True)
def isolate_worker_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Tests must never register real workers or start persistent maintenance.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.setenv("TH_AUTO_ADOPT", "0")
    monkeypatch.setenv("TH_NO_DAEMON", "1")
    monkeypatch.setenv("TH_NO_MAINTENANCE", "1")
    monkeypatch.setenv("TH_OBSERVE", "0")
    monkeypatch.setenv("TH_SKIP_COORD_LOG", "1")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.invalid")
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "isolated-watch"))
    monkeypatch.setenv("TH_CODEX_SESSIONS_DIR", str(tmp_path / "isolated-sessions"))
    for key in (
        "TH_JOB_TASK",
        "TH_WORKER_OUTPUT_DIR",
        "TH_WORKER_ALLOW_PATHS",
        "TH_ROLE",
        "TH_SESSION_KEY",
        "ORCA_PANE_KEY",
    ):
        monkeypatch.delenv(key, raising=False)


class DummyToolContext:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool]] = []

    def result(self, text: str, is_error: bool = False) -> None:
        self.results.append((text, is_error))


class DummyUI:
    def __init__(self) -> None:
        self.turns: list[int] = []
        self.messages: list[str] = []
        self.tokens: list[str] = []
        self.tool_calls: list[tuple[str, dict, DummyToolContext]] = []
        self.agent_events: list[tuple[str, str]] = []
        self.compaction_started = 0
        self.compaction_events: list[tuple[int, int]] = []
        self.compaction_begin_calls: int = 0
        self.compaction_end_calls: list[tuple[int, int]] = []
        self.compaction_end_results: list[tuple[int, int, bool]] = []
        self.warning_count = 0
        self.reset_count = 0
        self.inline_count = 0
        self.pause_count = 0
        self.resume_count = 0

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def print_welcome(self, model: str, cwd: str, provider: str) -> None:
        return None

    def pause_for_input(self) -> None:
        self.pause_count += 1

    def resume_after_input(self) -> None:
        self.resume_count += 1

    def begin_turn(self, n: int) -> None:
        self.turns.append(n)

    def begin_streaming(self) -> None:
        return None

    def stream_token(self, token: str) -> None:
        self.tokens.append(token)

    def end_streaming(self) -> None:
        return None

    def end_turn(self) -> None:
        return None

    def begin_compaction(self) -> None:
        self.compaction_started += 1
        self.compaction_begin_calls += 1

    def end_compaction(
        self, before_tokens: int, after_tokens: int, success: bool = True
    ) -> None:
        self.compaction_events.append((before_tokens, after_tokens))
        self.compaction_end_calls.append((before_tokens, after_tokens))
        self.compaction_end_results.append((before_tokens, after_tokens, success))

    def tool_call_start(self, name: str, args: dict) -> DummyToolContext:
        ctx = DummyToolContext()
        self.tool_calls.append((name, args, ctx))
        return ctx

    def agent_event(self, event: str, state) -> None:
        self.agent_events.append((event, state.id))

    def context_warning(self) -> None:
        self.warning_count += 1

    def reset_separator(self) -> None:
        self.reset_count += 1

    def print(self, msg: str) -> None:
        self.messages.append(msg)

    def print_user_prompt(self, text: str) -> None:
        return None

    def print_agent_panel_inline(self) -> None:
        self.inline_count += 1


@pytest.fixture(autouse=True)
def isolate_protocol_worktrees(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep protocol worktrees out of the real ~/.team-harness/worktrees.

    Most MODE A/C tests don't pass worktrees_base_dir, so without this they
    create real worktrees under the user's home directory and never clean them
    up. That accumulation caused spurious FileExistsError collisions between
    runs, and makes any blanket cleanup of that directory dangerous to live
    protocol runs that share it.
    """
    base = tmp_path / "th-worktrees"
    monkeypatch.setattr("team_harness.protocol.worktree.DEFAULT_WORKTREES_DIR", base)
    return base


@pytest.fixture
def config(tmp_path: Path) -> Config:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    return Config(
        provider="openai_compat",
        model="test/model",
        api_base="http://localhost:9999",
        api_key="test-key",
        cwd=str(tmp_path),
        run_dir=run_dir,
        min_agent_lifetime_before_kill_s=0.0,
    )


@pytest.fixture
def manager() -> AgentManager:
    return AgentManager()


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    path = tmp_path / "run"
    path.mkdir()
    return path


@pytest.fixture
def ctx() -> ContextTracker:
    return ContextTracker(model_id="openai/gpt-4o", model_limit=128_000)


@pytest.fixture
def ui() -> DummyUI:
    return DummyUI()


@pytest.fixture
async def sleep_process(tmp_path: Path):
    proc = await asyncio.create_subprocess_exec("sleep", "5")
    yield proc
    if proc.returncode is None:
        proc.kill()
        await proc.wait()


@pytest.fixture
def quota_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TH_QUOTA_LOCK", "1")
