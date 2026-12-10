"""Deliver standalone detached failures to the launching session's inbox."""

from datetime import datetime
import fcntl
import hashlib
import json
from pathlib import Path
import time

from team_harness.exec_pipeline import ExecEvent
from team_harness.observation_events import inbox_owner
from team_harness.session_route import valid_route_key
from team_harness.workspace_archive import watch_dir


def deliver(event: ExecEvent) -> None:
    route = event.context.get("detached_inbox")
    if (
        event.route != "th_job_start"
        or not event.ended_at
        or event.exit_code in (None, 0)
        or not isinstance(route, dict)
    ):
        return
    owner, session = route.get("owner", ""), route.get("session", "")
    if (
        not isinstance(owner, str)
        or not Path(owner).is_absolute()
        or not Path(owner).is_dir()
    ):
        return
    if not isinstance(session, str) or not valid_route_key(session):
        return
    owner = inbox_owner(owner)
    if not event.event_id or any(c not in "0123456789abcdef" for c in event.event_id):
        return
    inbox_dir = Path(owner) / ".claude"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    inbox = inbox_dir / "inbox.md"
    token = f"event_id={event.event_id}"
    receipt = Path(event.task) / f".th_inbox_delivered.{event.event_id}"
    if receipt.exists():
        return
    log = (
        event.output_paths[0]
        if event.output_paths
        else str(Path(event.task) / "logs/job.log")
    )

    def clean(value: object) -> str:
        return " ".join(str(value).split()).replace("|", "/")

    line = f"{datetime.now():%Y-%m-%d %H:%M} | {clean(event.task)} | 분리 작업 실패 | exit_code={event.exit_code} log={clean(log)} | {token}\n"
    with (inbox_dir / ".inbox_cursor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if receipt.exists():
            return
        inbox.touch(exist_ok=True)
        with inbox.open("rb") as existing:
            if any(token.encode() in row for row in existing):
                receipt.touch()
                return
        offset = inbox.stat().st_size
        with (inbox_dir / "inbox.routes").open("a", encoding="utf-8") as routes:
            routes.write(f"{offset}\t{session}\n")
        with inbox.open("a", encoding="utf-8") as out:
            out.write(line)
        state = (
            watch_dir()
            / "inbox_unread"
            / (hashlib.sha256(owner.encode()).hexdigest() + ".tsv")
        )
        state.parent.mkdir(parents=True, exist_ok=True)
        with state.with_suffix(".tsv.lock").open("a") as state_lock:
            fcntl.flock(state_lock, fcntl.LOCK_EX)
            with state.open("a", encoding="utf-8") as out:
                agent = route.get("agent", "unknown")
                if agent not in ("claude", "codex"):
                    agent = "unknown"
                out.write(
                    f"{int(time.time())}\t{inbox.stat().st_size}\t0\t{owner}\t{session}\t{agent}\n"
                )
        receipt.touch()


def retry_task(task: Path) -> None:
    for path in task.glob(".th_job_exec_event.*"):
        try:
            with path.open(encoding="utf-8") as stream:
                fcntl.flock(stream, fcntl.LOCK_SH)
                deliver(ExecEvent(**json.load(stream)))
        except (OSError, ValueError, TypeError):
            continue
