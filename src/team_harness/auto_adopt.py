"""Start the existing independent adoption check once for a completed conclusion."""

from __future__ import annotations

import argparse
from datetime import datetime
from datetime import timezone
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from team_harness import observation_events
from team_harness.agents.api_error_classifier import classify_agent_failure
from team_harness.agents.process_identity import capture_starttime
from team_harness.internal_python import command
from team_harness.quota_lock import active
from team_harness.result_guard import read_text
from team_harness.result_guard import task_code
from team_harness.result_guard import task_key
from team_harness.session_route import valid_route_key
from team_harness.step_records import parse_task
from team_harness.stop_policy import taken_over
from team_harness.worker_relaunch import persisted_worker_starttime
from team_harness.workspace_archive import watch_dir


def worker_subjob(role: str, route: str) -> bool:
    """Worker launches and spawner events represent the worker's own task."""
    return role == "worker" and route not in {"th_launch", "spawner"}


def _append(owner: str, session: str, message: str) -> None:
    path = Path(observation_events.inbox_owner(owner))
    if path.is_absolute() and path.is_dir():
        (path / ".claude").mkdir(exist_ok=True)
        observation_events._append(str(path), session, message, broadcast=True)


def _experiment(task: Path) -> bool:
    lines = read_text(task / "task.md").splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, sep, value = line.partition(":")
        if sep and key == "kind":
            return value.strip().strip("\"'") == "experiment"
    return False


def _report(task: Path) -> Path | None:
    return next(
        (task / n for n in ("REPORT.md", "WORKLOG.md") if (task / n).is_file()), None
    )


def _stopped_by_signal(task: Path) -> bool:
    if (task / "DONE").exists():
        return False
    try:
        event = json.loads((task / "exec_failure_evidence.json").read_text())
        return event.get("task") == str(task) and event.get("exit_code") in (130, 143)
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _event(task: Path) -> dict:
    if (task / "DONE").exists():
        return {}
    try:
        event = json.loads((task / "exec_failure_evidence.json").read_text())
        logs = event.get("output_paths", [])
        if (
            event.get("task") == str(task)
            and event.get("ended_at")
            and (
                (
                    type(event.get("exit_code")) is int
                    and event["exit_code"] not in (0, 130, 143)
                )
                or (
                    event.get("route") == "th_launch"
                    and event.get("exit_code") is None
                    and (
                        (task / "FAILED").exists()
                        or (task / "VERIFY_FAILED").exists()
                        or any(task.glob("FAILED.*"))
                    )
                )
            )
            and isinstance(logs, list)
            and logs
            and all(isinstance(p, str) and Path(p).is_file() for p in logs)
        ):
            return event
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {}


def _running(task: Path) -> bool:
    try:
        pid = int((task / "worker.pid").read_text().strip())
        saved = persisted_worker_starttime(task, pid)
        current = capture_starttime(pid)
        if current and (saved is None or saved == current):
            return True
    except (OSError, ValueError):
        pass
    unfinished = not any((task / name).exists() for name in ("DONE", "FAILED"))
    unfinished = unfinished and not any(task.glob("FAILED.*"))
    if not unfinished or (task / ".th_daemon.auto_continue").exists():
        return False
    if (task / "worker.pid").exists():
        return True
    return any(record.state == "open" for record in parse_task(task).values())


def _quota_or_auth(task: Path) -> bool:
    event = _event(task)
    for path in event.get("output_paths", []):
        result = classify_agent_failure(read_text(Path(path)))
        if result and result.category in {"quota", "rate_limit", "overloaded", "auth"}:
            return True
    return False


def _eligible(task: Path) -> bool:
    return not (
        os.environ.get("TH_AUTO_ADOPT") == "0"
        or os.environ.get("TH_OBSERVED_VERIFY") == "0"
        or (task / "STOPPED_BY_USER").exists()
        or _stopped_by_signal(task)
        or (
            (task / "FAILED").exists()
            and taken_over(task)
            and not (task / "DONE").exists()
        )
        or (task / ".th_adopt").exists()
        or any(part.startswith(".th_adopt") for part in task.parts)
        or task.name.startswith("ship_")
        or task_key(task).startswith("ship_")
        or (_report(task) is None and not _event(task))
    ) and (
        task_code(task, failed=bool(_event(task))) == 2
        or (_experiment(task) and task_code(task) == 0)
    )


def _exclusion_reason(task: Path) -> str:
    if (
        os.environ.get("TH_AUTO_ADOPT") == "0"
        or os.environ.get("TH_OBSERVED_VERIFY") == "0"
    ):
        return "disabled"
    if (task / "STOPPED_BY_USER").exists():
        return "user_stopped"
    if _stopped_by_signal(task):
        return "stopped_by_signal"
    if any(part.startswith(".th_adopt") for part in task.parts):
        return "internal_verifier"
    if task.name.startswith("ship_") or task_key(task).startswith("ship_"):
        return "internal_ship"
    if _report(task) is None and not _event(task):
        return "no_conclusion_or_trusted_failure"
    return "result_outside_policy"


def _once(path: Path) -> bool:
    try:
        with path.open("x"):
            pass
        return True
    except FileExistsError:
        return False


def launch(task: Path, owner: str = "", session: str = "") -> bool:
    """Do only short eligibility checks here; the child owns adoption startup."""
    task = task.resolve()

    def decision(reason: str) -> None:
        try:
            (task / ".th_auto_adopt_decision.json").write_text(
                json.dumps(
                    {"eligible": reason in ("eligible", "quota"), "reason": reason},
                    ensure_ascii=False,
                )
            )
        except OSError:
            pass

    if (task / ".th_job_only").exists() and not (task / "worker.pid").exists():
        try:
            job_event = json.loads((task / ".th_job_exec_event").read_text())
            if worker_subjob(job_event.get("role", ""), job_event.get("route", "")):
                decision("worker_subjob")
                return False
        except (OSError, ValueError, AttributeError):
            pass
    if (task / "FAILED").exists() and not (task / "DONE").exists() and taken_over(task):
        decision("coordinator_took_over")
        return False
    if (task / ".th_auto_adopt").exists() or (task / ".th_adopt").exists():
        decision("duplicate")
        return False
    if _running(task):
        decision("task_still_running")
        return False
    if _quota_or_auth(task):
        decision("quota_or_auth")
        return False
    if _report(task) == task / "WORKLOG.md" and not _event(task):
        decision("no_current_evidence")
        return False
    if not _eligible(task):
        decision(_exclusion_reason(task))
        return False
    owner = (
        owner
        or read_text(task / ".th_owner").strip()
        or os.environ.get("TH_INBOX_OWNER", "")
    )
    session = session or read_text(task / ".th_session").strip()
    if not valid_route_key(session):
        session = "*"
    if active(watch_dir() / "quota_lock.codex"):
        decision("quota")
        if _once(task / ".th_auto_adopt_quota"):
            _append(owner, session, f"자동 검증 대기(쿼터) — {task}")
        return False
    # Exclusive creation protects concurrent watchd and observed post events.
    if not _once(task / ".th_auto_adopt"):
        decision("duplicate")
        return False
    decision("eligible")
    try:
        subprocess.Popen(
            command("-m", "team_harness.auto_adopt", "run", str(task), owner, session),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as exc:
        decision("launch_failed")
        _append(owner, session, f"자동 독립 검증 시작 실패 — {task}: {exc}")
        return False
    return True


def run(task: Path, owner: str, session: str) -> None:
    """Reuse crosscheck.adopt and its default single codex terra verifier."""
    from team_harness.crosscheck import adopt

    # A stop or quota lock may arrive between scheduling and child startup.
    if not _eligible(task):
        return
    if active(watch_dir() / "quota_lock.codex"):
        if _once(task / ".th_auto_adopt_quota"):
            _append(owner, session, f"자동 검증 대기(쿼터) — {task}")
        return
    event = _event(task)
    code = task_code(task, failed=bool(event))
    report = _report(task)
    if event:
        claim = f"작업 {task_key(task)} 실행 실패(exit {event['exit_code']})의 원인과 영향을 원본 사건·로그로 검증한다"
    else:
        assert report is not None
        lines = [line for line in read_text(report).splitlines() if line.strip()]
        quote = json.dumps(
            lines[: 5 if report.name == "REPORT.md" else 12], ensure_ascii=False
        )
        label = "REPORT" if report.name == "REPORT.md" else report.name
        claim = f"작업 {task_key(task)}의 {label} 결론(결과 {code})이 원본 코드·로그로 뒷받침된다 | {report.name} 앞부분: {quote}"
    source = read_text(task / ".th_worktree").strip()
    sources = [source] if source else ([event.get("cwd", str(task))] if event else [])
    if event:
        sources.append(str(task / "exec_failure_evidence.json"))
        sources.extend(event["output_paths"])
    try:
        result = adopt(
            argparse.Namespace(
                folder=str(task),
                claim=claim,
                source=sources,
                allow_missing_task=bool(event),
                two=False,
                automatic=True,
                attempt_identity=_attempt_identity(task),
            )
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _append(owner, session, f"자동 독립 검증 시작 실패 — {task}: {exc}")
        return
    if result == 0:
        _append(
            owner, session, f"자동 독립 검증 시작 — {task / '.th_adopt'} (결과 {code})"
        )


MAX_ADMISSION_AGE = 24 * 60 * 60
ADMISSION_INTERVAL = 10 * 60


def _attempt_identity(task: Path) -> dict:
    identity: dict = {}
    for name in ("worker.pid", "task.md"):
        try:
            st = (task / name).stat()
            identity[name] = [st.st_ino, st.st_mtime_ns, st.st_size]
        except FileNotFoundError:
            identity[name] = None
    for name in (".th_exec_event", ".th_job_exec_event"):
        try:
            with (task / name).open() as stream:
                fcntl.flock(stream, fcntl.LOCK_SH)
                identity[name] = json.load(stream).get("event_id")
        except (OSError, ValueError, AttributeError):
            identity[name] = None
    return identity


def mark_pending(task: Path, folder: Path, name: str, identity: dict) -> None:
    pending = {
        "name": name,
        "attempts": 1,
        "created": time.time(),
        "next": time.time() + ADMISSION_INTERVAL,
        "identity": identity,
    }
    (folder / ".admission_pending").write_text(json.dumps(pending))


def retry(folder: Path) -> None:
    """Retry only a capacity rejection, under the original task's launch lock."""
    from team_harness import crosscheck

    pending_path = folder / ".admission_pending"
    try:
        with (folder / ".admission_retry.lock").open("a") as retry_lock:
            try:
                fcntl.flock(retry_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            if not pending_path.exists():
                return
            pending = json.loads(pending_path.read_text())
            data = crosscheck.load(folder)
            task = Path(data["task"])
            if data.get("launching"):
                return
            with (task / ".th_launch.lock").open("a") as task_lock:
                fcntl.flock(task_lock, fcntl.LOCK_EX)
                if (
                    (task / "STOPPED_BY_USER").exists()
                    or _stopped_by_signal(task)
                    or _running(task)
                    or _attempt_identity(task) != pending["identity"]
                ):
                    (folder / ".admission_cancelled").write_text(
                        "original attempt changed or stopped\n"
                    )
                    pending_path.unlink(missing_ok=True)
                    return
                now = time.time()
                if now - pending["created"] >= MAX_ADMISSION_AGE:
                    (folder / pending["name"] / "LAUNCH_FAILED").write_text(
                        "admission retry limit exhausted\n"
                    )
                    pending_path.unlink(missing_ok=True)
                    return
                if active(watch_dir() / "quota_lock.codex"):
                    return
                if now < pending.get("next", pending["created"] + ADMISSION_INTERVAL):
                    return
                name = pending["name"]
                own = folder / name
                env = os.environ.copy()
                env["TH_WORKSPACE"] = crosscheck.crosscheck_owner(task)
                env.pop("TH_BRIEF_OK", None)
                env.pop("TH_IGNORE_BUDGET", None)
                env["TH_CODEX_REASON"] = env["TH_HIGH_REASON"] = (
                    "independent claim crosscheck"
                )
                env["TH_ADOPT_TIMEOUT_SEC"] = "900"
                result = subprocess.run(
                    [
                        str(crosscheck.ROOT / "scripts/th-launch.sh"),
                        str(own),
                        "codex",
                        data["models"][name],
                        "medium",
                        str(own),
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                output = f"rc={result.returncode}\n{result.stdout}{result.stderr}"
                if result.returncode == 0:
                    (own / "LAUNCH_FAILED").unlink(missing_ok=True)
                    data["started"] = datetime.now(timezone.utc).isoformat()
                    tmp = folder / "crosscheck.json.tmp"
                    tmp.write_text(
                        json.dumps(data, ensure_ascii=False, indent=2) + "\n"
                    )
                    tmp.replace(folder / "crosscheck.json")
                    pending_path.unlink(missing_ok=True)
                elif (
                    result.returncode == 4
                    and "동시 실행" in output
                    and "상한" in output
                ):
                    pending["attempts"] += 1
                    pending["next"] = now + ADMISSION_INTERVAL
                    pending_path.write_text(json.dumps(pending))
                else:
                    (own / "LAUNCH_FAILED").write_text(output)
                    pending_path.unlink(missing_ok=True)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return


if __name__ == "__main__":
    action, folder, *rest = sys.argv[1:]
    if action == "run":
        run(Path(folder), *rest)
    elif action == "retry":
        retry(Path(folder))
    else:
        launch(Path(folder), *rest)
