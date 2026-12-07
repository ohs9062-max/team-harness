"""Human-readable explanations from the disposable state index."""

from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

from team_harness.state_index import update
from team_harness.workspace_archive import watch_dir

# A successful later attempt resolves an earlier failure even if the task snapshot lags.
UNRESOLVED = """t.state IN ('failed','verify_failed') AND NOT EXISTS (
 SELECT 1 FROM attempts a WHERE a.task=t.task AND a.attempt>f.attempt
 AND lower(a.result) IN ('done','verified'))"""


def _git(*args: str, deadline: float | None = None) -> str | None:
    try:
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            timeout=max(0.001, min(0.1, deadline - time.monotonic()))
            if deadline is not None
            else 0.1,
            check=True,
        )
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def unresolved_failure(
    db: sqlite3.Connection,
    task: str,
    owner: str,
    key: str,
    *,
    deadline: float | None = None,
) -> bool:
    """Check the indexed failure and bounded, read-only resolution evidence."""
    row = db.execute(
        f"SELECT f.at FROM failures f JOIN tasks t ON t.task=f.task WHERE f.task=? AND {UNRESOLVED} ORDER BY f.at DESC LIMIT 1",
        (task,),
    ).fetchone()
    if not row:
        return False
    if db.execute(
        "SELECT 1 FROM coord_log WHERE task=? AND kind IN ('완료','결정') AND julianday(at)>julianday(?) LIMIT 1",
        (task, row[0]),
    ).fetchone():
        return False
    if not owner or not key:
        return True
    base = _git(
        "-C", owner, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", deadline=deadline
    )
    if base:
        base = "refs/heads/" + base.removeprefix("refs/remotes/origin/")
    else:
        for candidate in ("refs/heads/main", "refs/heads/master"):
            if (
                _git(
                    "-C",
                    owner,
                    "rev-parse",
                    "--verify",
                    "-q",
                    candidate,
                    deadline=deadline,
                )
                is not None
            ):
                base = candidate
                break
    if not base:
        return True
    commit = _git(
        "-C",
        owner,
        "rev-parse",
        "--verify",
        "-q",
        f"refs/heads/task/{key}^{{commit}}",
        deadline=deadline,
    )
    if not commit:
        try:
            worktree = (Path(task) / ".th_worktree").read_text().strip()
        except OSError:
            worktree = ""
        if worktree:
            commit = _git(
                "-C",
                worktree,
                "rev-parse",
                "--verify",
                "HEAD^{commit}",
                deadline=deadline,
            )
    if not commit:
        return True
    return (
        _git(
            "-C", owner, "merge-base", "--is-ancestor", commit, base, deadline=deadline
        )
        is None
    )


def failure_signature(detail: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return normalized failing checks and causes, excluding diagnostic noise."""
    checks = tuple(
        sorted(set(re.findall(r"(?m)^\s*-?\s*([^\n:]+):\s*\[FAIL\]", detail)))
    )
    checks = tuple(x.strip() for x in checks)
    causes = []
    for pattern, label in (
        (r"STOPPED_BY_USER", "STOPPED_BY_USER"),
        (r"\b429\b|rate[ -]?limit|quota|쿼터", "quota"),
        (r"\bQUEUED\b|프로세스 소실", "process_lost"),
        (r"\bauth(?:entication|orization)?\b|unauthorized|forbidden|인증", "auth"),
    ):
        if re.search(pattern, detail, re.I):
            causes.append(label)
    step = re.search(r"\bstep=([^\s,]+).*?\brc=(\d+)", detail)
    if step:
        causes.append(f"{step.group(1)} rc={step.group(2)}")
    for line in detail.splitlines():
        if re.search(r"error|exception|오류|실패", line, re.I) and not re.search(
            r"\[(?:SKIP|FAIL)\]|Traceback", line, re.I
        ):
            line = re.sub(r"(?:/[^\s:]+)+", "<path>", line.strip())
            line = re.sub(r"\b[0-9a-f]{8,}\b|\d+", "#", line, flags=re.I)
            causes.append(line.lower()[:120])
            break
    if not checks and not causes and len(detail.splitlines()) == 1:
        line = re.sub(r"(?:/[^\s:]+)+", "<path>", detail.strip())
        line = re.sub(r"\b[0-9a-f]{8,}\b|\d+", "#", line, flags=re.I)
        if line:
            causes.append(line.lower()[:120])
    return checks, tuple(sorted(causes))


def _failure_summary(category: str, detail: str) -> str:
    checks, causes = failure_signature(detail or "")
    parts = [category, *(causes or ()), *(f"FAIL {item}" for item in checks)]
    return " · ".join(parts)[:200]


def _failure_reasons(detail: str) -> list[str]:
    return [
        m.group(1).strip()
        for line in (detail or "").splitlines()
        if (m := re.search(r"\[FAIL\]\s*(.+)", line)) and m.group(1).strip()
    ]


def similar_failures(
    db: sqlite3.Connection,
    task: str,
    category: str,
    detail: str,
    *,
    limit: int = 2,
    reason: str | None = None,
    deadline: float | None = None,
) -> list[str]:
    """Find matching indexed failures; reason mode handles unindexed command failures."""
    signature = failure_signature(detail or "")
    reasons = _failure_reasons(detail)
    candidates = db.execute(
        "SELECT f.task,f.detail,t.owner,t.task_key FROM failures f JOIN tasks t ON t.task=f.task WHERE f.category=? AND f.task!=? AND datetime(f.at)>=datetime('now','-30 days') ORDER BY f.at DESC LIMIT 100",
        (category, task),
    ).fetchall()
    matches = []
    seen = set()
    for other, other_detail, owner, key in candidates:
        if deadline is not None and time.monotonic() >= deadline:
            break
        if reason is None:
            matches_reason = (
                failure_signature(other_detail or "") == signature
                and _failure_reasons(other_detail) == reasons
            )
        else:
            found = re.search(r"(?m)^이유:\s*(.+)$", other_detail or "")
            matches_reason = bool(
                found and failure_signature(found.group(1)) == failure_signature(reason)
            )
        if other in seen or not matches_reason:
            continue
        seen.add(other)
        resolved = not unresolved_failure(db, other, owner, key, deadline=deadline)
        matches.append((not resolved, other, other_detail))
    matches.sort(key=lambda x: x[0])
    lines = []
    for unresolved, other, other_detail in matches[:limit]:
        record = db.execute(
            "SELECT text FROM coord_log WHERE task=? AND kind IN ('진단','결정','실패') ORDER BY at DESC LIMIT 1",
            (other,),
        ).fetchone()
        text = f"유사 실패: {other} · {'미해결' if unresolved else '해결됨'} · {_failure_summary(category, other_detail)}"
        if record and record[0]:
            text += f" · 기록: {record[0]}"
        lines.append(text)
    return lines


def notification_summary(
    db: sqlite3.Connection,
    task: str,
    notice: str,
    adoption: bool = False,
    adoption_folder: str | None = None,
) -> list[str]:
    """Compact read-only context for one notification."""
    row = db.execute("SELECT state FROM tasks WHERE task=?", (task,)).fetchone()
    lines = [f"작업: {task}", f"상태: {row[0]}" if row and row[0] else ""]
    if adoption:
        verdict = db.execute(
            "SELECT verdict,counterexample FROM adoptions WHERE folder=? ORDER BY at DESC LIMIT 1",
            (adoption_folder or task.rstrip("/") + "/.th_adopt",),
        ).fetchone()
        if verdict:
            parts = [
                f"판정: {'무효(판정문 형식)' if verdict[0] == 'INVALID' else verdict[0]}"
                if verdict[0] and str(verdict[0]) not in notice
                else "",
                f"반례: {verdict[1]}"
                if verdict[0] != "INVALID"
                and verdict[1]
                and str(verdict[1]) not in notice
                else "",
            ]
            if any(parts):
                lines.append("채택 검증: " + " · ".join(x for x in parts if x))
    failures = db.execute(
        "SELECT category,detail FROM failures WHERE task=? ORDER BY at DESC LIMIT 2",
        (task,),
    ).fetchall()
    for _category, detail in failures:
        reasons = _failure_reasons(detail)
        if not reasons and detail:
            reasons = [" ".join(detail.split())]
        for reason in reasons[-2:]:
            if reason not in notice:
                lines.append(f"실패 이유: {reason}")
    lines = lines[
        : (
            3
            if adoption and len(lines) > 2 and lines[2].startswith("채택 검증:")
            else 2
        )
        + 2
    ]
    if failures:
        category, detail = failures[0]
        reasons = _failure_reasons(detail)
        if reasons:
            lines.extend(similar_failures(db, task, category, detail, limit=2))
    record = db.execute(
        "SELECT text FROM coord_log WHERE task=? AND kind NOT IN ('지시','경고') AND text NOT LIKE '%inbox-wait 없음%' ORDER BY at DESC LIMIT 1",
        (task,),
    ).fetchone()
    if record and record[0] and record[0] not in notice:
        if len(lines) >= 6:
            lines = lines[:5]
        lines.append(f"코디네이터: {record[0]}")
    return [" ".join(line.split())[:300] for line in lines if line][:6]


def normalize_workspace(workspace: str) -> str:
    path = Path(workspace).expanduser().resolve()
    try:
        common = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=1,
            check=True,
        ).stdout.strip()
        git_dir = Path(common)
        if not git_dir.is_absolute():
            git_dir = path / git_dir
        return str(git_dir.resolve().parent)
    except (OSError, subprocess.SubprocessError):
        return str(path)


def resolve_target(db: sqlite3.Connection, target: str) -> str | None:
    if target.isdigit():
        row = db.execute(
            "SELECT task FROM processes WHERE pid=? ORDER BY last_seen DESC LIMIT 1",
            (int(target),),
        ).fetchone()
    else:
        path = str(Path(target).expanduser().resolve())
        row = db.execute(
            "SELECT task FROM tasks WHERE task=? OR task_key=? ORDER BY updated_at DESC LIMIT 1",
            (path, target),
        ).fetchone()
    return str(row[0]) if row else None


def launch_recall(target: str, task_key: str = "") -> str:
    if os.environ.get("TH_AUTO_RECALL") == "0":
        return ""
    path = watch_dir() / "th.db"
    if not path.exists():
        return ""
    with sqlite3.connect(
        f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1
    ) as db:
        tasks = db.execute(
            "SELECT task FROM tasks WHERE task=? OR (task_key != '' AND task_key=?)",
            (str(Path(target).expanduser().resolve()), task_key or Path(target).name),
        ).fetchall()
        lines = []
        for (task,) in tasks:
            task_path = Path(task)
            if (
                any(part.startswith("pytest-of-") for part in task_path.parts)
                and not task_path.exists()
            ):
                continue
            (count,) = db.execute(
                "SELECT count(*) FROM attempts WHERE task=?", (task,)
            ).fetchone()
            if not count:
                continue
            last = db.execute(
                "SELECT result FROM attempts WHERE task=? ORDER BY attempt DESC LIMIT 1",
                (task,),
            ).fetchone()
            failure = db.execute(
                "SELECT category,detail FROM failures WHERE task=? ORDER BY attempt DESC, at DESC LIMIT 1",
                (task,),
            ).fetchone()
            lines.append(
                f"이전 작업: {task} · 시도 {count}회 · 마지막 결과 {last[0] or '미상'}"
            )
            if failure:
                lines.append(
                    f"실패 원인: {failure[0]} · {' '.join((failure[1] or '').splitlines())}"
                )
        return "\n".join(lines[:6])


_SKIPPED_UPDATE = "(색인 갱신 생략: 다른 프로세스가 갱신 중)"


class _RecallConnection(sqlite3.Connection):
    update_skipped = False


def connect() -> sqlite3.Connection:
    path = watch_dir() / "th.db"
    exists = path.exists()
    skipped = False
    if not exists or time.time() - path.stat().st_mtime > 30:
        try:
            update()
        except sqlite3.OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if not exists or code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            skipped = True
    db = (
        sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=1,
            factory=_RecallConnection,
        )
        if skipped
        else sqlite3.connect(path, timeout=1, factory=_RecallConnection)
    )
    db.update_skipped = skipped
    present = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='processes'"
    ).fetchone()
    if not present:
        db.close()
        update()
        db = sqlite3.connect(path, timeout=1)
    return db


def why(target: str, limit: int = 30, *, readonly: bool = False) -> str:
    path = watch_dir() / "th.db"
    connection = (
        sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1)
        if readonly
        else connect()
    )
    with connection as db:
        task = resolve_target(db, target)
        if not task:
            message = "작업을 찾지 못했습니다."
            return message + (
                f"\n{_SKIPPED_UPDATE}" if getattr(db, "update_skipped", False) else ""
            )
        lines = [f"작업: {task}"]
        row = db.execute(
            "SELECT state,last_step FROM tasks WHERE task=?", (task,)
        ).fetchone()
        if row:
            lines.append(f"상태: {row[0]} · 마지막 단계: {row[1] or '없음'}")
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cause_verdicts'"
        ).fetchone():
            verdict = db.execute(
                "SELECT verdict FROM cause_verdicts WHERE task=?", (task,)
            ).fetchone()
            if verdict:
                lines.append(f"지시 원인: {verdict[0]}")
        processes = db.execute(
            "SELECT pid,ended_at,origin,session_id,workspace,worker_task FROM processes WHERE task=? ORDER BY last_seen DESC LIMIT 3",
            (task,),
        ).fetchall()
        for pid, ended, origin, session, workspace, worker in processes:
            lines.append(
                f"프로세스: {pid} {'종료' if ended else '관찰 중'} · 출처 {origin} · 세션 {session or '없음'} · 워커 {worker or '없음'} · {workspace or ''}"
            )
        for model, result, tokens in db.execute(
            "SELECT model,result,tokens FROM attempts WHERE task=? ORDER BY attempt DESC LIMIT 3",
            (task,),
        ):
            lines.append(
                f"시도: {model or '미상'} · {result or '미상'} · 토큰 {tokens if tokens is not None else '미상'}"
            )
        failure = db.execute(
            "SELECT category,detail FROM failures WHERE task=? ORDER BY at DESC LIMIT 1",
            (task,),
        ).fetchone()
        if failure:
            owner, key = db.execute(
                "SELECT owner,task_key FROM tasks WHERE task=?", (task,)
            ).fetchone()
            unresolved = unresolved_failure(db, task, owner, key)
            summary = _failure_summary(failure[0], failure[1])
            for reason in _failure_reasons(failure[1]):
                lines.append(f"실패 이유: {reason}")
            if not unresolved:
                lines.append(f"지난 실패(해결됨): {summary}")
            else:
                lines.append(f"실패: {summary}")
                signature = failure_signature(failure[1] or "")
                prefix = (key or "").split("_")[0]
                candidates = db.execute(
                    f"SELECT f.task,f.detail,t.owner,t.task_key FROM failures f JOIN tasks t ON t.task=f.task WHERE f.category=? AND f.task!=? AND datetime(f.at)>=datetime('now','-7 days') AND {UNRESOLVED} ORDER BY f.at DESC LIMIT 12",
                    (failure[0], task),
                ).fetchall()
                matches = []
                seen = set()
                for other, detail, other_owner, other_key in candidates:
                    if other in seen:
                        continue
                    seen.add(other)
                    if (
                        signature != ((), ())
                        and failure_signature(detail or "") == signature
                    ):
                        priority = bool(owner and owner == other_owner) or bool(
                            prefix and (other_key or "").split("_")[0] == prefix
                        )
                        matches.append(
                            (not priority, other, detail, other_owner, other_key)
                        )
                matches.sort(key=lambda item: item[0])
                matches = [
                    match
                    for match in matches[:4]
                    if unresolved_failure(db, match[1], match[3], match[4])
                ]
                if not matches:
                    lines.append("유사 실패 없음")
                for _, other, detail, _, _ in matches[:3]:
                    lines.append(
                        f"유사 실패: {other} · {_failure_summary(failure[0], detail)}"
                    )
                    for (text,) in db.execute(
                        "SELECT text FROM coord_log WHERE task=? AND kind IN ('진단','결정','실패') ORDER BY at DESC LIMIT 1",
                        (other,),
                    ):
                        lines.append(f"  관련 기록: {text}")
        for (text,) in db.execute(
            "SELECT text FROM events WHERE task=? OR text LIKE ? ORDER BY at DESC LIMIT 3",
            (task, f"%{Path(task).name}%"),
        ):
            lines.append(f"사건: {text}")
        for (text,) in db.execute(
            "SELECT text FROM coord_log WHERE task=? ORDER BY at DESC LIMIT 3", (task,)
        ):
            lines.append(f"코디네이터: {text}")
        for name in ("worker.log", "codex.log", "claude.log", "agy.log"):
            try:
                with (Path(task) / name).open("rb") as stream:
                    stream.seek(0, os.SEEK_END)
                    stream.seek(max(0, stream.tell() - 65536))
                    tail = stream.read().decode(errors="replace").splitlines()[-15:]
            except OSError:
                continue
            lines.extend(
                f"로그: {line[:300]}"
                for line in tail
                if re.search(r"error|fail|exception|오류|실패", line, re.I)
            )
        result = "\n".join(lines[:limit])
        if getattr(db, "update_skipped", False):
            result += f"\n{_SKIPPED_UPDATE}"
        return result


def main() -> None:
    if (
        os.environ.get("TH_AUTO_RECALL") == "0"
        and len(sys.argv) > 1
        and sys.argv[1] == "recent"
    ):
        return
    if len(sys.argv) > 1 and sys.argv[1] == "recent":
        workspace = normalize_workspace(sys.argv[2])
        with connect() as db:
            rows = db.execute(
                "SELECT text FROM coord_log WHERE workspace=? AND kind='결정' AND datetime(at)>=datetime('now','-1 day') ORDER BY at DESC LIMIT 5",
                (workspace,),
            ).fetchall()
            failures = db.execute(
                f"SELECT t.task,f.category,t.owner,t.task_key FROM failures f JOIN tasks t ON t.task=f.task WHERE t.owner=? AND datetime(f.at)>=datetime('now','-1 day') AND {UNRESOLVED} GROUP BY t.task ORDER BY f.at DESC LIMIT 4",
                (workspace,),
            ).fetchall()
            failures = [
                (task, category)
                for task, category, owner, key in failures
                if unresolved_failure(db, task, owner, key)
            ]
        if rows or failures:
            print("## 미해결 실패·최근 결정")
            for task, category in failures:
                print(f"실패: {task} · {category}")
            for (text,) in rows:
                print(f"결정: {text}")
    else:
        print(why(sys.argv[1]))


if __name__ == "__main__":
    main()
