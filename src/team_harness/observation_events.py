"""Best-effort notifications and observation-only session breakers."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from datetime import UTC
import fcntl
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import pwd
import sqlite3
import subprocess
from typing import Callable

from team_harness import usage_ledger
from team_harness.session_route import valid_route_key
from team_harness.workspace_archive import watch_dir


def coordinator_workspace(
    workspace: str, pid: int | str | None = None, session_pid: int | str | None = None
) -> str:
    """Resolve the observed session owner without changing its stored workspace."""
    for candidate in (pid, session_pid):
        if not candidate:
            continue
        try:
            entries = (
                (Path("/proc") / str(int(candidate)) / "environ")
                .read_bytes()
                .split(b"\0")
            )
            for entry in entries:
                if entry.startswith(b"TH_WORKSPACE="):
                    value = os.fsdecode(entry.partition(b"=")[2])
                    if value and Path(value).is_absolute():
                        env_path = Path(value)
                        if not (env_path.exists() and not env_path.is_dir()):
                            return value
        except (OSError, ValueError):
            pass
    git_cwd = workspace
    target = Path(workspace)
    if target.is_absolute() and not target.is_dir():
        for parent in target.parents:
            if parent.is_dir():
                git_cwd = str(parent)
                break
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                git_cwd,
                "rev-parse",
                "--is-inside-work-tree",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        lines = result.stdout.splitlines()
        if len(lines) == 2 and lines[0] == "true":
            common = Path(lines[1])
            if common.is_absolute() and common.parent.is_dir():
                return str(common.parent)
    except (OSError, subprocess.SubprocessError):
        pass
    return workspace


def inbox_owner(workspace: str) -> str:
    """Match the shell project_owner rule while preserving the task owner."""
    override = os.environ.get("TH_INBOX_OWNER")
    if override:
        workspace = override
    else:
        try:
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    workspace,
                    "rev-parse",
                    "--path-format=absolute",
                    "--git-common-dir",
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=5,
            )
            common = Path(result.stdout.strip())
            if common.name == ".git":
                workspace = str(common.parent)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        account = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        owner = Path(workspace).resolve()
        watch = watch_dir().resolve()
        current_home = Path(os.environ.get("HOME", str(account))).resolve()
        default_watch = (account / ".team-harness/watch").resolve()
        is_test_home = current_home != account and owner.is_relative_to(current_home)
        if (
            watch != default_watch
            and owner.is_relative_to(account)
            and not is_test_home
        ):
            isolated = watch / "isolated-inbox"
            (isolated / ".claude").mkdir(parents=True, exist_ok=True)
            return str(isolated)
    except (OSError, KeyError, RuntimeError, ValueError):
        pass
    return workspace


def _append(
    workspace: str, session: str, message: str, *, broadcast: bool = False
) -> None:
    workspace = inbox_owner(workspace)
    owner = Path(workspace)
    if not owner.is_absolute() or not owner.is_dir():
        return
    directory = owner / ".claude"
    if not directory.is_dir():
        return
    if not valid_route_key(session) and not (broadcast and session == "*"):
        return
    route = session
    with (directory / ".inbox_cursor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        inbox = directory / "inbox.md"
        with inbox.open("ab") as out:
            offset = out.tell()
            with (directory / "inbox.routes").open("a", encoding="utf-8") as routes:
                routes.write(f"{offset}\t{route}\n")
            out.write((message.replace("\n", " ") + "\n").encode())
            out.flush()
            unread = watch_dir() / "inbox_unread"
            unread.mkdir(parents=True, exist_ok=True)
            key = hashlib.sha256(workspace.encode()).hexdigest()
            state_path = unread / f"{key}.tsv"
            with state_path.with_suffix(".tsv.lock").open("a") as state_lock:
                fcntl.flock(state_lock, fcntl.LOCK_EX)
                with state_path.open("a", encoding="utf-8") as state:
                    state.write(
                        f"{int(datetime.now(UTC).timestamp())}\t{out.tell()}\t0\t{workspace}\t{route}\tunknown\n"
                    )


def _summary(task: str, command: str) -> str:
    if task:
        try:
            lines = (
                (Path(task) / "task.md")
                .read_text(encoding="utf-8", errors="replace")
                .splitlines()
            )
            heading = next(
                (line.lstrip("# ").strip() for line in lines if line.startswith("# ")),
                "",
            )
            if heading:
                return heading[:160]
        except OSError:
            pass
    return Path(task).name if task else (command or "관찰 작업")


def _result(task: str) -> str:
    if task:
        for name in ("FAILED", "DONE", "STATUS"):
            try:
                lines = (
                    (Path(task) / name)
                    .read_text(encoding="utf-8", errors="replace")
                    .splitlines()
                )
                if lines:
                    return next(
                        (line.strip() for line in reversed(lines) if line.strip()),
                        "결과 표식 없음",
                    )[:300]
            except OSError:
                continue
    return "결과 표식 없음"


def _threshold(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def _stamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        result = datetime.fromisoformat(value)
        return (
            result.astimezone(UTC)
            if result.tzinfo
            else result.astimezone().astimezone(UTC)
        )
    except ValueError:
        result = usage_ledger.parse_time(value)
        return result.astimezone(UTC) if result else None


def _shim_only_reservation(
    location: str, pid: int, start: str, has_pre: Callable[[int, str], bool]
) -> bool:
    """An unbound shim slot is not an independently registered th task."""
    if not has_pre(pid, start):
        return False
    wd = watch_dir()
    try:
        for name in ("tasks.txt", "tasks_done.txt"):
            path = wd / name
            if path.exists() and Path(location).resolve() in {
                Path(line.strip()).expanduser().resolve()
                for line in path.read_text().splitlines()
                if line.strip()
            }:
                return False
        rows = json.loads((wd / "admission.json").read_text())
        matching = [row for row in rows.values() if row.get("task") == location]
        return bool(matching) and all(
            not row.get("bound") and row.get("pid") == pid and row.get("start") == start
            for row in matching
        )
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def process_events(
    db: sqlite3.Connection,
    registered: set[Path],
    now: str,
    archived: dict[Path, datetime] | None = None,
) -> None:
    """Called only by maintenance, after processes and attempts have been indexed."""
    now_dt = datetime.fromisoformat(now)
    from team_harness.exec_pipeline import ExecEvent
    from team_harness.exec_pipeline import index_pre_events

    @lru_cache(maxsize=1)
    def pre_events() -> dict[tuple[int, str], dict]:
        return index_pre_events()

    def has_pre(pid: int, start: str) -> bool:
        return bool(start) and (pid, start) in pre_events()

    notify = os.environ.get("TH_OBSERVED_NOTIFY") != "0"
    if notify or os.environ.get("TH_OBSERVED_VERIFY") != "0":
        rows = db.execute(
            "SELECT pid,start,route_key,workspace,worker_task,task,cmd, (SELECT claude_pid FROM sessions WHERE sessions.session_id=processes.session_id), origin, ended_at FROM processes WHERE ended_at IS NOT NULL AND COALESCE(kind, '') != '작업' AND origin IN ('worker','coordinator','user')"
        ).fetchall()
        for (
            pid,
            start,
            session,
            workspace,
            worker_task,
            task,
            cmd,
            claude_pid,
            origin,
            ended_at,
        ) in rows:
            location = task or worker_task or ""
            if not notify and (origin not in {"user", "coordinator"} or not task):
                continue
            if origin == "user" and not task:
                continue
            if origin == "user" and not workspace and task:
                workspace = task
            archived_at = (archived or {}).get(Path(location)) if location else None
            try:
                ended = datetime.fromisoformat(ended_at)
                if ended.tzinfo is None:
                    ended = ended.astimezone()
                archived_worker = (
                    origin == "worker"
                    and archived_at is not None
                    and ended <= archived_at
                    and not _shim_only_reservation(location, pid, start, has_pre)
                )
            except (TypeError, ValueError):
                archived_worker = False
            if archived_worker:
                continue
            if not workspace or (
                location
                and Path(location) in registered
                and not _shim_only_reservation(location, pid, start, has_pre)
            ):
                continue
            identity = "task:" + location if location else f"pid:{pid}:{start}"
            if db.execute(
                "SELECT 1 FROM observed_notices WHERE identity=?", (identity,)
            ).fetchone():
                continue
            if (
                location
                and db.execute(
                    "SELECT 1 FROM processes WHERE ended_at IS NULL AND (task=? OR worker_task=?)",
                    (location, location),
                ).fetchone()
            ):
                continue
            summary = _summary(location, cmd or "")
            command = cmd or ""
            label = command[:60] or (
                os.path.relpath(location, workspace) if location else "관찰 작업"
            )
            detail = f"{summary} — " if summary and summary != command else ""
            owner = coordinator_workspace(workspace, pid, claude_pid)
            message = f"{now_dt.astimezone().strftime('%Y-%m-%d %H:%M')} | 관찰:{label} | 관찰 종료 | {detail}{_result(location)}"
            if origin in {"user", "coordinator"} and task:
                from team_harness.exec_pipeline import run_post

                data = pre_events().get((pid, start)) if start else None
                event = (
                    ExecEvent(**data)
                    if data is not None
                    else ExecEvent(
                        pid=pid,
                        cwd=workspace,
                        task=task,
                        owner=owner,
                        session=session or "",
                        argv=[command],
                        ended_at=ended_at,
                        route=(session or "") if notify else "",
                        message=message,
                    )
                )
                event.ended_at = ended_at
                event.route = (session or "") if notify else ""
                event.message = message
                event.owner = owner
                event.task = task
                results = run_post(event)
                if results and results[0].code == 0:
                    db.execute(
                        "INSERT OR IGNORE INTO observed_notices VALUES (?,?)",
                        (identity, now),
                    )
                    continue
                message += " | 검수 없음"
            if notify:
                _append(owner, session or "", message + " | -")
            db.execute(
                "INSERT OR IGNORE INTO observed_notices VALUES (?,?)", (identity, now)
            )

    sessions = db.execute(
        "SELECT DISTINCT session_id,workspace FROM processes WHERE session_id IS NOT NULL AND workspace IS NOT NULL UNION SELECT DISTINCT session_id,workspace FROM shim_decisions WHERE session_id IS NOT NULL AND workspace IS NOT NULL"
    ).fetchall()
    for session, workspace in sessions:
        tasks = {
            row[0]
            for row in db.execute(
                "SELECT task FROM processes WHERE session_id=? AND task IS NOT NULL UNION SELECT worker_task FROM processes WHERE session_id=? AND worker_task IS NOT NULL UNION SELECT worker_task FROM shim_decisions WHERE session_id=? AND worker_task IS NOT NULL",
                (session, session, session),
            )
            if row[0]
        }
        attempts = []
        for task in tasks:
            attempts.extend(
                db.execute(
                    "SELECT task,attempt,started_at,tokens,result FROM attempts WHERE task=?",
                    (task,),
                ).fetchall()
            )
        attempts.sort(
            key=lambda row: _stamp(row[2]) or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )
        tokens = sum(
            row[3] or 0
            for row in attempts
            if (stamp := _stamp(row[2])) and stamp >= now_dt - timedelta(hours=1)
        )
        recent = attempts[:10]
        retries = sum(
            1
            for row in recent
            if row[1] > 1
            or "fail" in (row[4] or "").lower()
            or "실패" in (row[4] or "")
        )
        triggers: list[tuple[str, str]] = []
        if tokens >= _threshold("TH_BREAKER_TOKENS", 300000):
            triggers.append(("tokens", f"최근 1시간 토큰 {tokens}"))
        if len(recent) >= 10 and retries >= _threshold("TH_BREAKER_RETRIES", 6):
            triggers.append(("retries", f"최근 10회 중 재실행·실패 {retries}회"))
        groups: dict[tuple[str, str, str], set[tuple[str, int]]] = {}
        for task, verdicts in db.execute(
            "SELECT worker_task,verdicts_json FROM shim_decisions WHERE session_id=? AND worker_task IS NOT NULL",
            (session,),
        ):
            try:
                data = json.loads(verdicts)
                location, prompt = data.get("work_location"), data.get("prompt_hash")
                if not location or not prompt:
                    continue
                for attempt, category in db.execute(
                    "SELECT attempt,category FROM failures WHERE task=?", (task,)
                ):
                    groups.setdefault((location, prompt, category), set()).add(
                        (task, attempt)
                    )
            except (ValueError, TypeError, AttributeError):
                continue
        for (location, prompt, category), failures in groups.items():
            if len(failures) >= _threshold("TH_BREAKER_FAILURES", 2):
                triggers.append(
                    (
                        f"failure:{location}:{prompt}:{category}",
                        f"같은 원인 반복 실패 {len(failures)}회 ({category}, {location})",
                    )
                )
        evidence_times = [_stamp(row[2]) for row in attempts]
        failure_tasks = tasks | {
            row[0]
            for row in db.execute(
                "SELECT worker_task FROM shim_decisions WHERE session_id=? AND worker_task IS NOT NULL",
                (session,),
            )
        }
        for task in failure_tasks:
            evidence_times.extend(
                _stamp(row[0])
                for row in db.execute("SELECT at FROM failures WHERE task=?", (task,))
            )
        for reason, value in triggers:
            previous = db.execute(
                "SELECT at,value FROM breaker_events WHERE session_id=? AND reason=? ORDER BY at DESC LIMIT 1",
                (session, reason),
            ).fetchone()
            if previous:
                last_at = _stamp(previous[0])
                if (
                    previous[1] == value
                    or not last_at
                    or not any(stamp and stamp > last_at for stamp in evidence_times)
                ):
                    continue
            db.execute(
                "INSERT INTO breaker_events VALUES (?,?,?,?,?)",
                (now, session, workspace, reason, value),
            )
            routes = {
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT route_key FROM processes WHERE session_id=? AND workspace=?",
                    (session, workspace),
                )
            }
            if len(routes) == 1:
                route = next(iter(routes))
                if route and valid_route_key(route):
                    _append(
                        coordinator_workspace(workspace),
                        route,
                        f"{now_dt.astimezone().strftime('%Y-%m-%d %H:%M')} | {workspace} | 차단기(관찰) | {value} | -",
                    )
