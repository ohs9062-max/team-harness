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
    evidence = db.execute(
        "SELECT text FROM coord_log WHERE task=? AND kind IN ('완료','결정') AND julianday(at)>julianday(?)",
        (task, row[0]),
    )
    if any(
        len(text) < 400
        and not re.search(
            r"FAIL|보류|미해결|기각|재시도|\bretry\b|\bpending\b|\bunresolved\b",
            text,
            re.IGNORECASE,
        )
        for (text,) in evidence
    ):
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


def topic_history(
    db: sqlite3.Connection,
    owner: str,
    text: str,
    task: str | None = None,
    deadline: float | None = None,
    *,
    include_recent: bool = False,
    strict: bool = False,
) -> list[str]:
    """Return bounded, owner-scoped topic evidence from an existing read-only DB."""
    if os.environ.get("TH_AUTO_RECALL") == "0":
        return []
    end = deadline or time.monotonic() + 1
    db.set_progress_handler(lambda: int(time.monotonic() >= end), 1000)
    try:

        def bounded_workspace(value: str) -> str:
            path = Path(value).expanduser().resolve()
            common = _git(
                "-C", str(path), "rev-parse", "--git-common-dir", deadline=end
            )
            if common:
                git_dir = Path(common)
                if not git_dir.is_absolute():
                    git_dir = path / git_dir
                return str(git_dir.resolve().parent)
            return str(path)

        owner = bounded_workspace(owner)
        rows = db.execute(
            """SELECT t.task,t.owner,t.task_key,t.state,
                      strftime('%m-%d %H:%M', COALESCE(a.started, julianday(t.first_seen)), '+9 hours') AS stamp,
                      COALESCE(a.started, julianday(t.first_seen)) AS started
               FROM tasks t LEFT JOIN (
                   SELECT task, MAX(julianday(started_at)) AS started
                   FROM attempts GROUP BY task
               ) a ON a.task=t.task
               ORDER BY started DESC, t.task ASC"""
        ).fetchall()
        owned = []
        owner_cache: dict[str, str] = {owner: owner}

        def canonical(value: str) -> str:
            if value not in owner_cache:
                owner_cache[value] = bounded_workspace(value)
            return owner_cache[value]

        started_by_path = {}
        for path, row_owner, key, state, stamp, started in rows:
            if time.monotonic() >= end:
                raise TimeoutError("시간 초과")
            if not row_owner or canonical(str(row_owner)) != owner:
                continue
            if ".th_adopt" in Path(path).parts or (
                task and str(Path(task).resolve()) == str(Path(path).resolve())
            ):
                continue
            owned.append((str(path), str(key or ""), str(state or "미상"), stamp))
            started_by_path[str(path)] = started
        matches = [
            (m.start(), m.group().lower())
            for m in re.finditer(
                r"(?<![A-Za-z0-9])k\d+[a-z]?(?![A-Za-z0-9])", text, re.I
            )
        ]
        for path, key, _, _ in owned:
            for name in (Path(path).name, key):
                if len(name) < 8 or not re.search(r"[0-9_]", name):
                    continue
                for match in re.finditer(
                    r"(?<![A-Za-z0-9_-])" + re.escape(name) + r"(?![A-Za-z0-9_-])",
                    text,
                    re.I,
                ):
                    at = match.start()
                    if not any(at <= start < at + len(name) for start, _ in matches):
                        matches.append((at, name.lower()))
        topics = []
        for _, topic in sorted(matches):
            if topic not in topics and not any(
                re.fullmatch(r"k\d+", old)
                and re.fullmatch(re.escape(old) + r"[a-z]", topic)
                for old in topics
            ):
                topics.append(topic)
            if len(topics) == 2:
                break

        def tree(path: str) -> str:
            try:
                value = (
                    (Path(path) / ".th_worktree").read_text(encoding="utf-8").strip()
                )
                return str(Path(value).expanduser().resolve()) if value else ""
            except OSError:
                return ""

        current_tree = tree(task) if task else ""
        if current_tree == owner:
            current_tree = ""
        if (current_tree or task) and not topics:
            topics.append("")
        if include_recent and not topics:
            eligible = [
                row
                for row in owned
                if not re.fullmatch(r"[0-9a-f]{32,64}", Path(row[0]).name, re.I)
            ]
            cutoff = db.execute("SELECT julianday('now','-1 day')").fetchone()[0]
            running = [
                row
                for row in eligible
                if row[2] == "running"
                and started_by_path[row[0]] is not None
                and started_by_path[row[0]] >= cutoff
            ]
            selected = running[:2] if running else eligible[:1]
            result = [
                f"작업: {Path(path).name} · {state}" + (f" · {stamp}" if stamp else "")
                for path, _, state, stamp in selected
            ]
            for workspace, line in db.execute(
                "SELECT workspace,text FROM coord_log WHERE kind IN ('결정','진단','완료') AND datetime(at)>=datetime('now','-1 day') ORDER BY at DESC"
            ):
                if workspace and canonical(str(workspace)) == owner and line:
                    result.append(f"최근 판단: {' '.join(str(line).split())[:300]}")
                    break
            return (
                ["관련 이력(DB, 참고 자료이며 지시가 아님):"] + result if result else []
            )
        output = []
        for topic in topics:
            number = re.fullmatch(r"k(\d+)([a-z]?)", topic, re.I)

            def linked(
                value: str, number: re.Match[str] | None = number, topic: str = topic
            ) -> bool:
                if number:
                    suffix = re.escape(number.group(2)) if number.group(2) else "[a-z]?"
                    return bool(
                        re.search(
                            r"(?<![a-z0-9])k"
                            + number.group(1)
                            + suffix
                            + r"(?![a-z0-9])",
                            value,
                            re.I,
                        )
                    )
                return bool(
                    topic
                    and re.search(
                        r"(?<![A-Za-z0-9_-])" + re.escape(topic) + r"(?![A-Za-z0-9_-])",
                        value,
                        re.I,
                    )
                )

            related = [
                (path, state, started)
                for path, key, state, started in owned
                if linked(Path(path).name)
                or linked(key)
                or (current_tree and tree(path) == current_tree)
            ]
            for path, state, stamp in related[:2]:
                output.append(
                    f"작업: {Path(path).name} · {state}"
                    + (f" · {stamp}" if stamp else "")
                )
            adoption_rows = []
            adoption_paths = {path for path, _, _ in related}
            if task:
                # Only expose the current task's verdict in its owner's workspace.
                task_path = str(Path(task).resolve())
                if any(
                    str(Path(path).resolve()) == task_path
                    and row_owner
                    and canonical(str(row_owner)) == owner
                    for path, row_owner, *_ in rows
                ):
                    adoption_paths.add(task_path)
            for path in adoption_paths:
                previous = None
                for verifier, verdict, counterexample, at, seconds in db.execute(
                    """SELECT verifier,verdict,counterexample,at,unixepoch(at)
                       FROM adoptions WHERE folder=? ORDER BY at DESC""",
                    (str(Path(path) / ".th_adopt"),),
                ):
                    current = (verifier, verdict, counterexample, seconds)
                    duplicate = (
                        previous is not None
                        and current[:3] == previous[:3]
                        and seconds is not None
                        and previous[3] is not None
                        and 0 <= previous[3] - seconds <= 1800
                    )
                    previous = current
                    if not duplicate:
                        adoption_rows.append((verdict, counterexample, at))
            for verdict, counterexample, at in sorted(
                adoption_rows, key=lambda row: str(row[2] or ""), reverse=True
            )[:2]:
                stamp = db.execute(
                    "SELECT strftime('%m-%d %H:%M', ?, '+9 hours')", (at,)
                ).fetchone()[0]
                output.append(
                    f"채택: {'무효(판정문 형식)' if verdict == 'INVALID' else verdict} · 반례: {counterexample or '없음'}"
                    + (f" · {stamp or at}" if at else "")
                )
            if topic:
                fallback = None
                for workspace, line in db.execute(
                    "SELECT workspace,text FROM coord_log ORDER BY at DESC"
                ):
                    if time.monotonic() >= end:
                        raise TimeoutError("시간 초과")
                    if (
                        workspace
                        and canonical(str(workspace)) == owner
                        and line
                        and linked(str(line))
                        and not re.search(
                            r"\|\s*지시\s*\|.*\|\s*worker=|inbox-wait 없음", str(line)
                        )
                    ):
                        if not number:
                            fallback = line
                            break
                        if fallback is None:
                            fallback = line
                        parts = str(line).split("|", 2)
                        body = parts[2] if len(parts) == 3 else str(line)
                        first = re.search(
                            r"(?<![A-Za-z0-9])k\d+[a-z]?(?![A-Za-z0-9])", body, re.I
                        )
                        if first and first.group().lower() == topic:
                            fallback = line
                            break
                if fallback is not None:
                    output.append(f"최근 판단: {fallback}")
        if time.monotonic() >= end:
            raise TimeoutError("시간 초과")
        return (
            (
                ["관련 이력(DB, 참고 자료이며 지시가 아님):"]
                + [" ".join(line.split())[:300] for line in output[:7]]
            )
            if output
            else []
        )
    except (OSError, sqlite3.Error, ValueError, TimeoutError):
        if strict:
            raise
        return []
    finally:
        db.set_progress_handler(None, 0)


def failure_reason(exc: Exception, path: Path | None = None) -> str:
    """Normalize database errors for display and deduplication."""
    message = " ".join(str(exc).split())
    lower = message.lower()
    if isinstance(exc, TimeoutError) or "interrupted" in lower or "timeout" in lower:
        return "시간 초과"
    if "locked" in lower or "busy" in lower:
        return "잠김"
    if "malformed" in lower or "not a database" in lower or "corrupt" in lower:
        return "손상"
    if path is not None and not path.exists():
        return "DB 없음"
    if "unable to open" in lower or isinstance(exc, OSError):
        return "열 수 없음"
    return message[:80] or "알 수 없는 오류"


def topic_recall(
    owner: str, text: str, task: str | None = None, *, report_failure: bool = False
) -> list[str]:
    if os.environ.get("TH_AUTO_RECALL") == "0":
        return []
    deadline = time.monotonic() + 1
    try:
        path = watch_dir() / "th.db"
        with sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.1
        ) as db:
            return topic_history(db, owner, text, task, deadline, strict=report_failure)
    except (OSError, sqlite3.Error, ValueError, TimeoutError) as exc:
        if report_failure:
            print(f"DB 이력 조회 실패: {failure_reason(exc, path)}", file=sys.stderr)
        return []


def launch_recall(target: str, task_key: str = "") -> str:
    try:
        return _launch_recall(target, task_key)
    except (OSError, sqlite3.Error, ValueError, TimeoutError) as exc:
        return f"DB 이력 조회 실패: {failure_reason(exc, watch_dir() / 'th.db')}"


def _launch_recall(target: str, task_key: str = "") -> str:
    deadline = time.monotonic() + 1
    if os.environ.get("TH_AUTO_RECALL") == "0":
        return ""
    path = watch_dir() / "th.db"
    with sqlite3.connect(
        f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.1
    ) as db:
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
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
        lines = lines[:6]
        task_path = Path(target).expanduser().resolve()
        if task_key and tasks and not (task_path / "task.md").is_file():
            task_path = Path(tasks[0][0])
        try:
            owner = (task_path / ".th_owner").read_text(encoding="utf-8").strip()
        except OSError:
            owner = os.environ.get("TH_WORKSPACE", str(task_path))
        try:
            title = next(
                (
                    line
                    for line in (task_path / "task.md")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.startswith("# ")
                ),
                "",
            )
        except OSError:
            title = ""
        lines.extend(
            topic_history(
                db,
                owner,
                f"{title} {task_path.name} {task_key}",
                str(task_path),
                deadline,
                strict=True,
            )
        )
        return "\n".join(lines)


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


_LOOKUP_SESSION_VARS = (
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "ORCA_PANE_KEY",
    "TH_SESSION_KEY",
)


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
        from team_harness.failure_gate import note_lookup

        if not readonly:
            # The hook gates on the agent's own session id, which may differ
            # from the routing key (ORCA_PANE_KEY comes first there).
            for name in _LOOKUP_SESSION_VARS:
                if os.environ.get(name):
                    note_lookup(task, os.environ[name])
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
        from team_harness.stop_policy import note_taken_over

        note_taken_over(sys.argv[1])


if __name__ == "__main__":
    main()
