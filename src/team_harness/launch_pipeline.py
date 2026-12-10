"""Fail-open execution event adapter for shell entry points."""

from __future__ import annotations

from datetime import datetime
from datetime import UTC
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Mapping

from team_harness.exec_pipeline import ExecEvent
from team_harness.exec_pipeline import run_post
from team_harness.exec_pipeline import run_pre


def state_path(task: str, route: str) -> Path:
    name = ".th_job_exec_event" if route == "th_job_start" else ".th_exec_event"
    return Path(task) / name


def start_event(
    task: str,
    route: str,
    tool: str,
    argv: list[str],
    cwd: str,
    depth: int = 0,
    env: Mapping[str, str] | None = None,
) -> ExecEvent:
    actual_env = os.environ if env is None else env
    event = ExecEvent(
        task=task,
        route=route,
        tool=tool,
        argv=argv,
        cwd=cwd,
        depth=depth,
        role=actual_env.get("TH_ROLE", ""),
        session=actual_env.get("CLAUDE_CODE_SESSION_ID", ""),
        env=env,
    )
    run_pre(event)
    event.task = task
    return event


def finish_event(event: ExecEvent, result: int) -> None:
    event.exit_code = result
    event.ended_at = datetime.now(UTC).isoformat()
    run_post(event)


def pre(task: str, route: str, tool: str, argv: list[str]) -> None:
    if os.environ.get("TH_EXEC_ID") or os.environ.get("TH_EXEC_EVENT_ID"):
        return
    if route == "th_launch":
        (Path(task) / "exec_failure_evidence.json").unlink(missing_ok=True)
    event = ExecEvent(
        task=task,
        route=route,
        tool=tool,
        argv=argv,
        cwd=os.getcwd(),
        role=os.environ.get("TH_ROLE", ""),
        session=os.environ.get("CLAUDE_CODE_SESSION_ID", ""),
        output_paths=[os.environ["TH_PIPELINE_OUTPUT"]]
        if route == "th_job_start" and os.environ.get("TH_PIPELINE_OUTPUT")
        else [],
    )
    run_pre(event)
    event.task = task
    if route == "th_job_start" and os.environ.get("TH_JOB_INBOX_OWNER"):
        event.context["detached_inbox"] = {
            "owner": os.environ["TH_JOB_INBOX_OWNER"],
            "session": os.environ.get("TH_JOB_INBOX_SESSION", ""),
            "agent": os.environ.get("TH_JOB_INBOX_AGENT", "unknown"),
        }
    path = state_path(task, route)
    fd = os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(event.to_json())


def post(task: str, route: str, result: str, attempt_path: str = "") -> None:
    path = Path(attempt_path) if attempt_path else state_path(task, route)
    if not path.exists():
        return
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    with os.fdopen(fd, "r+", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        event = ExecEvent(**json.load(stream))
        if event.ended_at:
            return
        try:
            event.exit_code = int(result)
        except ValueError:
            try:
                exit_file = Path(task) / "exit_code"
                started_at = datetime.fromisoformat(event.started_at).timestamp()
                event.exit_code = (
                    int(exit_file.read_text().strip())
                    if route not in ("th_launch", "th_job_start")
                    and exit_file.stat().st_mtime > started_at
                    else None
                )
            except (ValueError, OSError):
                event.exit_code = None
        if route == "th_launch":
            try:
                report = Path(task) / "REPORT.md"
                started_at = datetime.fromisoformat(event.started_at).timestamp()
                if report.stat().st_mtime > started_at:
                    with report.open(encoding="utf-8") as report_file:
                        match = re.fullmatch(
                            r"결과: ([012])\r?\n?", report_file.readline()
                        )
                    event.result_code = int(match.group(1)) if match else None
            except (OSError, UnicodeError, ValueError):
                event.result_code = None
        event.ended_at = datetime.now(UTC).isoformat()
        event.output_paths = event.output_paths or (
            []
            if route == "git_hook"
            else [
                str(
                    Path(task)
                    / (f"{event.tool}.log" if route == "th_launch" else "logs/job.log")
                )
            ]
        )
        event.result_paths = [
            str(Path(task) / name)
            for name in ("DONE", "FAILED", "exit_code", "REPORT.md")
            if (Path(task) / name).exists()
        ]
        # Persist the claim while locked so repeated notifications do not post twice.
        stream.seek(0)
        stream.write(event.to_json())
        stream.truncate()
        stream.flush()
        run_post(event)


def main() -> int:
    try:
        if len(sys.argv) >= 6 and sys.argv[1] == "pre":
            pre(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5:])
        elif len(sys.argv) == 3 and sys.argv[1] == "deliver":
            from team_harness.detached_inbox import retry_task

            retry_task(Path(sys.argv[2]))
        elif len(sys.argv) >= 4 and sys.argv[1] == "git":
            with tempfile.TemporaryDirectory(prefix="th-git-event-") as task:
                pre(task, "git_hook", "git", ["git", *sys.argv[3:]])
                if sys.argv[2] == "post":
                    post(task, "git_hook", "0")
        elif len(sys.argv) in (5, 6) and sys.argv[1] == "post":
            post(sys.argv[2], sys.argv[3], sys.argv[4], *sys.argv[5:])
        else:
            return 2
    except Exception:  # noqa: BLE001
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
