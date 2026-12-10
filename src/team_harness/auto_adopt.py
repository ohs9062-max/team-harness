"""Start the existing independent adoption check once for a completed conclusion."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from team_harness import observation_events
from team_harness.internal_python import command
from team_harness.quota_lock import active
from team_harness.result_guard import read_text
from team_harness.result_guard import task_code
from team_harness.result_guard import task_key
from team_harness.session_route import valid_route_key
from team_harness.workspace_archive import watch_dir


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


def _eligible(task: Path) -> bool:
    return not (
        os.environ.get("TH_AUTO_ADOPT") == "0"
        or os.environ.get("TH_OBSERVED_VERIFY") == "0"
        or (task / "STOPPED_BY_USER").exists()
        or (task / ".th_adopt").exists()
        or ".th_adopt" in task.parts
        or task.name.startswith("ship_")
        or task_key(task).startswith("ship_")
        or not (task / "REPORT.md").is_file()
    ) and (task_code(task) == 2 or (_experiment(task) and task_code(task) == 0))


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
    if not _eligible(task) or (task / ".th_auto_adopt").exists():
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
        if _once(task / ".th_auto_adopt_quota"):
            _append(owner, session, f"자동 검증 대기(쿼터) — {task}")
        return False
    # Exclusive creation protects concurrent watchd and observed post events.
    if not _once(task / ".th_auto_adopt"):
        return False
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
    code = task_code(task)
    quote = json.dumps(
        read_text(task / "REPORT.md").splitlines()[:5], ensure_ascii=False
    )
    claim = f"작업 {task_key(task)}의 REPORT 결론(결과 {code})이 원본 코드·로그로 뒷받침된다 | REPORT 첫 5줄: {quote}"
    source = read_text(task / ".th_worktree").strip()
    try:
        result = adopt(
            argparse.Namespace(
                folder=str(task),
                claim=claim,
                source=[source] if source else [],
                two=False,
            )
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _append(owner, session, f"자동 독립 검증 시작 실패 — {task}: {exc}")
        return
    if result == 0:
        _append(
            owner, session, f"자동 독립 검증 시작 — {task / '.th_adopt'} (결과 {code})"
        )


if __name__ == "__main__":
    action, folder, *rest = sys.argv[1:]
    if action == "run":
        run(Path(folder), *rest)
    else:
        launch(Path(folder), *rest)
