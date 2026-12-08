"""Disposable, incrementally updated SQLite copy of file-backed state."""

from __future__ import annotations

import argparse
from datetime import datetime
from datetime import timedelta
from datetime import UTC
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

from team_harness import crosscheck
from team_harness import loss_report
from team_harness import proc_observer
from team_harness import usage_ledger
from team_harness.workspace_archive import watch_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS shim_decisions(at TEXT, pid INTEGER, session_id TEXT, workspace TEXT, worker_task TEXT, tool TEXT, model TEXT, effort TEXT, depth INTEGER, verdicts_json TEXT, would_block INTEGER, mode TEXT);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS tasks(task TEXT PRIMARY KEY, owner TEXT, task_key TEXT, kind TEXT, first_seen TEXT, state TEXT, last_step TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS cause_verdicts(task TEXT PRIMARY KEY, verdict TEXT);
CREATE TABLE IF NOT EXISTS attempts(task TEXT, attempt INTEGER, worker TEXT, model TEXT, effort TEXT, started_at TEXT, minutes REAL, tokens INTEGER, result TEXT, override TEXT, PRIMARY KEY(task, attempt));
CREATE TABLE IF NOT EXISTS failures(task TEXT, attempt INTEGER, at TEXT, category TEXT, detail TEXT, source TEXT, UNIQUE(task, attempt, source, detail));
CREATE TABLE IF NOT EXISTS events(source TEXT, line_hash TEXT UNIQUE, at TEXT, task TEXT, kind TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS adoptions(folder TEXT, verifier TEXT, claim TEXT, verdict TEXT, counterexample TEXT, at TEXT, UNIQUE(folder, verifier, at));
CREATE TABLE IF NOT EXISTS sessions(session_id TEXT PRIMARY KEY, claude_pid TEXT, workspace TEXT, model TEXT, first_seen TEXT, last_seen TEXT);
CREATE TABLE IF NOT EXISTS processes(pid INTEGER, start TEXT, first_seen TEXT, last_seen TEXT, ended_at TEXT, kind TEXT, origin TEXT, session_id TEXT, workspace TEXT, worker_task TEXT, task TEXT, cmd TEXT, route_key TEXT, PRIMARY KEY(pid, start));
CREATE TABLE IF NOT EXISTS observed_notices(identity TEXT PRIMARY KEY, at TEXT);
CREATE TABLE IF NOT EXISTS breaker_events(at TEXT, session_id TEXT, workspace TEXT, reason TEXT, value TEXT);
CREATE TABLE IF NOT EXISTS coord_log(workspace TEXT, at TEXT, kind TEXT, task TEXT, text TEXT, line_hash TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS ingest_state(source TEXT PRIMARY KEY, inode INTEGER, offset INTEGER);
CREATE INDEX IF NOT EXISTS idx_tasks_owner ON tasks(owner);
CREATE INDEX IF NOT EXISTS idx_tasks_task_key ON tasks(task_key);
CREATE INDEX IF NOT EXISTS idx_failures_task_at ON failures(task, at);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task);
CREATE INDEX IF NOT EXISTS idx_events_at ON events(at);
CREATE INDEX IF NOT EXISTS idx_coord_log_workspace_kind_at ON coord_log(workspace, kind, at);
CREATE INDEX IF NOT EXISTS idx_processes_workspace ON processes(workspace);
CREATE INDEX IF NOT EXISTS idx_processes_session ON processes(session_id);
CREATE INDEX IF NOT EXISTS idx_processes_ended ON processes(ended_at);
CREATE INDEX IF NOT EXISTS idx_sessions_workspace ON sessions(workspace);
"""


def _warn(path: Path, exc: Exception) -> None:
    print(f"state index: {path}: {exc}", file=sys.stderr)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""
    except OSError as exc:
        _warn(path, exc)
        return ""


def _time(value: str) -> datetime | None:
    match = usage_ledger.STATUS_TIME_RE.match(value.strip())
    return usage_ledger.parse_time(match.group(1)) if match else None


def _lines(db: sqlite3.Connection, path: Path, start: datetime):
    try:
        with path.open("rb") as stream:
            stat = path.stat()
            row = db.execute(
                "SELECT inode, offset FROM ingest_state WHERE source=?", (str(path),)
            ).fetchone()
            offset = (
                row[1]
                if row and row[0] == stat.st_ino and row[1] <= stat.st_size
                else 0
            )
            stream.seek(offset)
            while True:
                pos = stream.tell()
                raw = stream.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    stream.seek(pos)
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                stamp = _time(line)
                if stamp and stamp >= start:
                    yield line, stamp
            position = stream.tell()
            if row != (stat.st_ino, position):
                db.execute(
                    "INSERT OR REPLACE INTO ingest_state VALUES (?,?,?)",
                    (str(path), stat.st_ino, position),
                )
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError as exc:
        _warn(path, exc)


def _paths(wd: Path) -> set[Path]:
    tasks = {
        Path(line.strip()).expanduser().resolve()
        for name in ("tasks.txt", "tasks_done.txt")
        for line in _read(wd / name).splitlines()
        if line.strip()
    }
    try:
        admission = json.loads(_read(wd / "admission.json") or "{}")
        tasks.update(
            Path(row["task"]).expanduser().resolve()
            for row in admission.values()
            if isinstance(row, dict) and row.get("task")
        )
    except (ValueError, AttributeError, TypeError) as exc:
        _warn(wd / "admission.json", exc)
    return tasks


def _archived_paths(registered: set[Path]) -> dict[Path, datetime]:
    """Recover old registered paths from the existing workspace archive logs."""
    logs: set[Path] = set()
    for task in registered:
        if "_archive" not in task.parts:
            continue
        owner = _read(task / ".th_owner").strip()
        if owner and Path(owner).is_absolute():
            logs.add(Path(owner) / ".claude/archive/archive.log")
    aliases: dict[Path, datetime] = {}
    for log in logs:
        for line in _read(log).splitlines():
            parts = line.split(" | ")
            if len(parts) != 3 or parts[2] not in {"VERIFIED", "VERIFY_NONE"}:
                continue
            source, sep, dest = parts[1].partition(" → ")
            if not sep or Path(dest) not in registered:
                continue
            try:
                stamp = datetime.fromisoformat(parts[0])
                if stamp.tzinfo is None:
                    stamp = stamp.astimezone()
                aliases[Path(source)] = stamp
            except ValueError:
                continue
    return aliases


def _modified(path: Path, start: datetime) -> bool:
    try:
        return path.stat().st_mtime >= start.timestamp()
    except OSError:
        return False


def _verdict_at(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()


def _indexed_verdict(own: Path) -> tuple[str, str]:
    return crosscheck.read_verdict(own, adopted=True) or ("INVALID", "판정문 형식 무효")


def _correct_verdict(
    db: sqlite3.Connection, folder: Path, name: str, path: Path
) -> None:
    judgment, counter = _indexed_verdict(path.parent)
    db.execute(
        """UPDATE adoptions SET verdict=?, counterexample=?
        WHERE folder=? AND verifier=? AND at=?
        AND (verdict IS NOT ? OR counterexample IS NOT ?)""",
        (judgment, counter, str(folder), name, _verdict_at(path), judgment, counter),
    )


def _legacy_coord_log_kind(line: str) -> str:
    parts = line.split("|", 2)
    field = parts[1].strip() if len(parts) > 1 else ""
    match = re.match(
        r"^(지시|시작|완료|실패|결정|진단|질문|교훈|실수)(?:$|[:/ (])", field
    )
    if match:
        return match.group(1)
    if field.startswith("원인:"):
        return "진단"
    if field.startswith("승인"):
        return "지시"
    if "FAIL" in field[:20] or "실패" in field[:20]:
        return "실패"
    return "기타"


def _coord_log_kind(line: str) -> str:
    legacy = _legacy_coord_log_kind(line)
    if legacy != "기타":
        return legacy
    parts = line.split("|", 2)
    field = parts[1].strip() if len(parts) > 1 else ""
    words = [word.strip() for word in re.split(r"[·/,:()]+", field)]
    priorities = (
        ("결정", {"결정", "판정", "채택", "기각"}),
        ("실패", {"실패", "FAIL"}),
        ("진단", {"원인", "진단", "판단"}),
        ("완료", {"완료", "완료확인"}),
        ("지시", {"지시", "승인"}),
        ("시작", {"시작"}),
        ("질문", {"질문"}),
        ("교훈", {"교훈"}),
        ("실수", {"실수"}),
    )
    return next(
        (kind for kind, names in priorities if names.intersection(words)), "기타"
    )


class _CoordTasks:
    """Build lookups once; matching cost depends on text, not task count."""

    def __init__(self, rows: list[tuple[str, str | None]]):
        self.paths = {task for task, _ in rows}
        self.owners: dict[str, str] = {}
        self.names: dict[tuple[str, str], list[str]] = {}
        for task, owner in rows:
            name = Path(task).name
            if (
                owner
                and ".th_adopt" not in Path(task).parts
                and len(name) >= 8
                and re.search(r"[0-9_]", name)
            ):
                self.names.setdefault((self._owner(owner), name), []).append(task)

    def _owner(self, raw: str) -> str:
        if raw not in self.owners:
            root = Path(raw).resolve()
            try:
                dotgit = root / ".git"
                if dotgit.is_file():
                    content = dotgit.read_text().strip()
                    if content.startswith("gitdir: "):
                        gitdir = Path(content[8:])
                        if not gitdir.is_absolute():
                            gitdir = root / gitdir
                        common = (
                            gitdir / (gitdir / "commondir").read_text().strip()
                        ).resolve()
                        if common.name == ".git":
                            root = common.parent
            except OSError:
                pass
            self.owners[raw] = str(root)
        return self.owners[raw]

    def match(
        self, line: str, workspace: str, *, truncated: bool = False
    ) -> str | None:
        if truncated:
            return None
        # Try only path-shaped substrings ending at a delimiter; dictionary lookups
        # also allow spaces inside a registered path without scanning all tasks.
        starts = list(re.finditer(r"(?<![A-Za-z0-9_./-])/", line))
        masked = list(line)
        for start in starts:
            tail = line[start.start() :]
            stop = re.search(r"[|,;:()<>\"'`]", tail)
            if stop:
                tail = tail[: stop.start()]
            candidates: list[str] = []
            for end in [m.start() for m in re.finditer(r"\s+", tail)] + [len(tail)]:
                candidate = tail[:end].rstrip(".]/")
                if candidate.endswith("/task.md"):
                    candidate = candidate.removesuffix("/task.md")
                if candidate in self.paths:
                    candidates.append(candidate)
            if candidates:
                return max(candidates, key=len)
            token = re.match(r"[^\s|,;:()<>\"'`]+", tail)
            if token:
                masked[start.start() : start.start() + len(token.group())] = " " * len(
                    token.group()
                )
        line = "".join(masked)
        owner = self._owner(workspace)
        for token in re.finditer(r"[A-Za-z0-9_-]+", line):
            name = token.group()
            if len(name) < 8 or not re.search(r"[0-9_]", name):
                continue
            matches = self.names.get((owner, name), [])
            if len(matches) == 1:
                return matches[0]
        return None


WORKER_KINDS = ("하위 워커", "job", "작업")


def _keep_days(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def prune(db: sqlite3.Connection, now: datetime) -> bool:
    """Prune at most once per day, within the caller's transaction."""
    previous = db.execute("SELECT value FROM meta WHERE key='last_prune'").fetchone()
    if previous:
        try:
            if now - datetime.fromisoformat(previous[0]) < timedelta(days=1):
                return False
        except (ValueError, TypeError):
            pass
    aux = (now - timedelta(days=_keep_days("TH_DB_KEEP_AUX_DAYS", 7))).isoformat()
    worker = (
        now - timedelta(days=_keep_days("TH_DB_KEEP_WORKER_DAYS", 90))
    ).isoformat()
    db.execute(
        "DELETE FROM processes WHERE ended_at IS NOT NULL AND "
        "((COALESCE(kind, '') IN (?,?,?) AND julianday(ended_at)<julianday(?)) OR "
        "(COALESCE(kind, '') NOT IN (?,?,?) AND julianday(ended_at)<julianday(?)))",
        (*WORKER_KINDS, worker, *WORKER_KINDS, aux),
    )
    cutoff = (now - timedelta(days=30)).isoformat()
    db.execute(
        "DELETE FROM observed_notices WHERE identity LIKE 'pid:%' AND "
        "julianday(at)<julianday(?) AND NOT EXISTS "
        "(SELECT 1 FROM processes WHERE observed_notices.identity = "
        "'pid:' || processes.pid || ':' || processes.start)",
        (cutoff,),
    )
    db.execute(
        "INSERT OR REPLACE INTO meta VALUES ('last_prune',?)", (now.isoformat(),)
    )
    return True


def copied_database(db: sqlite3.Connection, wd: Path) -> bool:
    """Identify a foreign index, including unbound legacy copies."""
    tables = {
        row[0]
        for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "meta" in tables:
        row = db.execute(
            "SELECT value FROM meta WHERE key='watch_dir_realpath'"
        ).fetchone()
        if row:
            return row[0] != str(wd.resolve())
    if wd.resolve() == (Path.home() / ".team-harness/watch").resolve() or _paths(wd):
        return False
    return (
        "processes" in tables
        and db.execute(
            "SELECT 1 FROM processes WHERE ended_at IS NOT NULL LIMIT 1"
        ).fetchone()
        is not None
    )


def update(
    observations: list[dict] | None = None,
    *,
    maintenance: bool = False,
    extra_tasks: set[Path] | None = None,
) -> None:
    wd = watch_dir()
    wd.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(wd / "th.db", timeout=10) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA busy_timeout=10000")
        db.executescript(SCHEMA)
        if not copied_database(db, wd):
            db.execute(
                "INSERT OR IGNORE INTO meta VALUES ('watch_dir_realpath',?)",
                (str(wd.resolve()),),
            )
        if "route_key" not in {
            row[1] for row in db.execute("PRAGMA table_info(processes)")
        }:
            db.execute("ALTER TABLE processes ADD COLUMN route_key TEXT")
        now = datetime.now(UTC).isoformat()
        db.execute(
            "INSERT INTO meta VALUES ('schema_version','3') ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE value != excluded.value"
        )
        db.execute("INSERT OR IGNORE INTO meta VALUES ('started_at',?)", (now,))
        start = datetime.fromisoformat(
            db.execute("SELECT value FROM meta WHERE key='started_at'").fetchone()[0]
        )
        tasks = _paths(wd)
        registered_tasks = set(tasks)
        tasks.update(extra_tasks or ())
        observed = None
        try:
            observed = (
                observations
                if observations is not None
                else None
                if os.environ.get("TH_OBSERVE") == "0"
                else proc_observer.observe()
            )
            for row in observed or []:
                if row["task"]:
                    tasks.add(Path(row["task"]))
                if row["session_id"]:
                    db.execute(
                        """INSERT INTO sessions VALUES (?,?,?,?,?,?)
                        ON CONFLICT(session_id) DO UPDATE SET claude_pid=excluded.claude_pid,
                        workspace=excluded.workspace, last_seen=excluded.last_seen""",
                        (
                            row["session_id"],
                            row["claude_pid"],
                            row["workspace"],
                            None,
                            now,
                            now,
                        ),
                    )
                db.execute(
                    """INSERT INTO processes (pid,start,first_seen,last_seen,ended_at,kind,origin,session_id,workspace,worker_task,task,cmd,route_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(pid,start) DO UPDATE SET last_seen=excluded.last_seen,
                    ended_at=NULL, kind=excluded.kind, origin=excluded.origin,
                    session_id=excluded.session_id, workspace=excluded.workspace,
                    worker_task=excluded.worker_task, task=excluded.task, cmd=excluded.cmd,
                    route_key=COALESCE(NULLIF(excluded.route_key, ''), processes.route_key)""",
                    (
                        row["pid"],
                        row["start"],
                        now,
                        now,
                        None,
                        row["kind"],
                        row["origin"],
                        row["session_id"],
                        row["workspace"],
                        row["worker_task"],
                        row["task"],
                        row["cmd"],
                        row.get("route_key"),
                    ),
                )
            if observed is not None:
                alive = {(r["pid"], r["start"]) for r in observed}
                for pid, identity in db.execute(
                    "SELECT pid,start FROM processes WHERE ended_at IS NULL"
                ).fetchall():
                    if (pid, identity) not in alive:
                        db.execute(
                            "UPDATE processes SET ended_at=? WHERE pid=? AND start=?",
                            (now, pid, identity),
                        )
        except Exception as exc:
            _warn(wd / "th.db", exc)
        # Do filesystem-heavy calculation outside the preceding write transaction.
        db.commit()
        # Reuse the existing usage calculation, including retry and duration rules.
        entries = usage_ledger.build_attempts(
            wd, Path.cwd(), task_paths=tasks, include_journals=False
        )
        for entry in entries:
            task = Path(entry.task)
            if (
                task in tasks
                and entry.started
                and (stamp := usage_ledger.parse_time(entry.started))
                and stamp >= start
            ):
                db.execute(
                    "INSERT OR REPLACE INTO attempts VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        entry.task,
                        entry.attempt,
                        entry.worker,
                        entry.model,
                        entry.effort,
                        entry.started,
                        entry.wall_min,
                        entry.tokens,
                        entry.result,
                        entry.override,
                    ),
                )
        db.commit()
        for task_number, task in enumerate(tasks, 1):
            if task_number % 100 == 0:
                db.commit()
            files = [
                task / n
                for n in (
                    "task.md",
                    "STATUS",
                    "DONE",
                    "FAILED",
                    "VERIFIED",
                    "VERIFY_FAILED",
                    "VERIFY_NONE",
                )
            ]
            existing = db.execute(
                "SELECT first_seen FROM tasks WHERE task=?", (str(task),)
            ).fetchone()
            if (
                not existing
                and not any(_modified(p, start) for p in files)
                and not any(r["task"] == str(task) for r in (observed or []))
            ):
                continue
            first = existing[0] if existing else now
            task_text = _read(task / "task.md")

            def field(name: str, text: str = task_text) -> str | None:
                match = re.search(rf"(?m)^{name}:\s*(.*?)\s*$", text)
                return match.group(1) if match else None

            status = _read(task / "STATUS").splitlines()
            owner = _read(task / ".th_owner").strip() or None
            state = usage_ledger.task_result(task).replace("검증 없음", "verify_none")
            db.execute(
                "INSERT OR REPLACE INTO tasks VALUES (?,?,?,?,?,?,?,?)",
                (
                    str(task),
                    owner,
                    field("task_key"),
                    field("kind"),
                    first,
                    state,
                    status[-1][:400] if status else None,
                    now,
                ),
            )
            report = "\n".join(
                _read(task / name) for name in ("REPORT.md", "report.md", "WORKLOG.md")
            )
            verdict = re.search(
                r"(?m)^\s*(?:[-*]\s*)?지시 원인\s*:\s*(지지|반박)(?=\s|$|[—–:.,(])",
                report,
            )
            if verdict:
                db.execute(
                    "INSERT OR REPLACE INTO cause_verdicts VALUES (?,?)",
                    (str(task), verdict.group(1)),
                )
            else:
                db.execute("DELETE FROM cause_verdicts WHERE task=?", (str(task),))
            for name in ("FAILED", "VERIFY_FAILED"):
                path = task / name
                if _modified(path, start):
                    detail = _read(path).strip()[:300]
                    if detail:
                        category = (
                            "검증 실패"
                            if name == "VERIFY_FAILED"
                            else loss_report.classify(detail)
                        )
                        if category == "기타" and re.search(
                            r"concurren|동시.*상한", detail, re.I
                        ):
                            category = "동시 실행 상한"
                        attempt = (
                            db.execute(
                                "SELECT max(attempt) FROM attempts WHERE task=?",
                                (str(task),),
                            ).fetchone()[0]
                            or 1
                        )
                        db.execute(
                            "INSERT OR IGNORE INTO failures VALUES (?,?,?,?,?,?)",
                            (
                                str(task),
                                attempt,
                                datetime.fromtimestamp(
                                    path.stat().st_mtime, UTC
                                ).isoformat(),
                                category,
                                detail,
                                str(path),
                            ),
                        )
            folder = task if (task / "crosscheck.json").is_file() else task.parent
            manifest = folder / "crosscheck.json"
            try:
                data = json.loads(_read(manifest) or "{}")
                for name in data.get("names", []):
                    verdict = folder / name / "VERDICT.md"
                    own = verdict.parent
                    adopted = data.get("mode") == "adopt"
                    if not adopted:
                        if not _modified(verdict, start):
                            continue
                        lines = _read(verdict).splitlines()
                        last = next((x for x in reversed(lines) if x.strip()), "")
                        match = re.fullmatch(
                            r"VERDICT: (PASS|FAIL|INSUFFICIENT_EVIDENCE)", last
                        )
                        if match:
                            counter = next(
                                (
                                    x.removeprefix("반례:").strip()
                                    for x in lines
                                    if x.startswith("반례:")
                                ),
                                "",
                            )
                            db.execute(
                                "INSERT OR IGNORE INTO adoptions VALUES (?,?,?,?,?,?)",
                                (
                                    str(folder),
                                    name,
                                    data.get("claim"),
                                    match.group(1),
                                    counter,
                                    datetime.fromtimestamp(
                                        verdict.stat().st_mtime, UTC
                                    ).isoformat(),
                                ),
                            )
                        continue
                    existing_verdict = db.execute(
                        "SELECT 1 FROM adoptions WHERE folder=? AND verifier=? LIMIT 1",
                        (str(folder), name),
                    ).fetchone()
                    if not verdict.is_file() or not (own / "DONE").is_file():
                        continue
                    if (
                        not existing_verdict
                        and not _modified(verdict, start)
                        and not _modified(own / "DONE", start)
                    ):
                        continue
                    current_at = _verdict_at(verdict)
                    archives: dict[str, list[Path]] = {}
                    for previous in folder.parent.glob(folder.name + ".prev-*"):
                        if not re.fullmatch(
                            re.escape(folder.name) + r"\.prev-\d+", previous.name
                        ):
                            continue
                        archived_verdict = previous / name / "VERDICT.md"
                        if archived_verdict.is_file():
                            archives.setdefault(
                                _verdict_at(archived_verdict), []
                            ).append(archived_verdict)
                    for at, paths in archives.items():
                        if at != current_at and len(paths) == 1:
                            _correct_verdict(db, folder, name, paths[0])
                    judgment, counter = _indexed_verdict(own)
                    if current_at not in archives:
                        _correct_verdict(db, folder, name, verdict)
                    db.execute(
                        "INSERT OR IGNORE INTO adoptions VALUES (?,?,?,?,?,?)",
                        (
                            str(folder),
                            name,
                            data.get("claim"),
                            judgment,
                            counter,
                            current_at,
                        ),
                    )
            except (ValueError, TypeError, OSError) as exc:
                _warn(manifest, exc)
        db.commit()
        if maintenance and observed is not None and os.environ.get("TH_OBSERVE") != "0":
            try:
                from team_harness.observation_events import process_events

                process_events(
                    db, registered_tasks, now, _archived_paths(registered_tasks)
                )
            except Exception as exc:
                _warn(wd / "th.db", exc)
        db.commit()
        owner_roots = loss_report.owners(wd)
        workspaces = set(owner_roots)
        from team_harness.observation_events import coordinator_workspace

        workspaces.update(
            Path(
                coordinator_workspace(r["workspace"], r.get("pid"), r.get("claude_pid"))
            )
            for r in (observed or [])
            if r["workspace"] and Path(r["workspace"]).is_absolute()
        )
        known: _CoordTasks | None = None

        def coord_tasks() -> _CoordTasks:
            nonlocal known
            if known is None:
                owners = dict(db.execute("SELECT task, owner FROM tasks").fetchall())
                for task in tasks:
                    if str(task) not in owners:
                        owners[str(task)] = _read(task / ".th_owner").strip() or None
                known = _CoordTasks(list(owners.items()))
            return known

        if not db.execute(
            "SELECT 1 FROM meta WHERE key='coord_log_kind_version' AND value='1'"
        ).fetchone():
            for rowid, text in db.execute(
                "SELECT rowid, text FROM coord_log WHERE kind='기타'"
            ).fetchall():
                kind = _coord_log_kind(text)
                if kind != "기타":
                    db.execute(
                        "UPDATE coord_log SET kind=? WHERE rowid=?", (kind, rowid)
                    )
            db.execute(
                "INSERT OR REPLACE INTO meta VALUES ('coord_log_kind_version','1')"
            )
        if not db.execute(
            "SELECT 1 FROM meta WHERE key='coord_log_link_version' AND value='2'"
        ).fetchone():
            for rowid, workspace, text in db.execute(
                "SELECT rowid, workspace, text FROM coord_log"
            ).fetchall():
                db.execute(
                    "UPDATE coord_log SET task=?, kind=? WHERE rowid=?",
                    (
                        coord_tasks().match(
                            text, workspace, truncated=len(text) >= 400
                        ),
                        _coord_log_kind(text),
                        rowid,
                    ),
                )
            db.execute(
                "INSERT OR REPLACE INTO meta VALUES ('coord_log_link_version','2')"
            )
            db.commit()
        if (
            os.environ.get("TH_ROLE") == "worker"
            or os.environ.get("TH_SKIP_COORD_LOG") == "1"
        ):
            workspaces.clear()
        for workspace in workspaces:
            if not workspace.is_dir():
                continue
            path = workspace / ".claude" / "work_log.md"
            for line_number, (line, stamp) in enumerate(_lines(db, path, start), 1):
                if line_number % 500 == 0:
                    db.commit()
                kind = _coord_log_kind(line)
                matched = coord_tasks().match(line, str(workspace))
                digest = hashlib.sha256((str(path) + "\0" + line).encode()).hexdigest()
                db.execute(
                    "INSERT OR IGNORE INTO coord_log VALUES (?,?,?,?,?,?)",
                    (
                        str(workspace),
                        stamp.isoformat(),
                        kind,
                        matched,
                        line[:400],
                        digest,
                    ),
                )
            db.commit()
        sources = [wd / "events.log"]
        if os.environ.get("TH_ROLE") != "worker":
            sources += [root / ".claude" / "inbox.md" for root in owner_roots]
        for path in sources:
            for line_number, (line, stamp) in enumerate(_lines(db, path, start), 1):
                if line_number % 500 == 0:
                    db.commit()
                digest = hashlib.sha256((str(path) + "\0" + line).encode()).hexdigest()
                parts = line.split(" | ")
                kind = parts[2] if len(parts) >= 4 else "watch"
                task = parts[1] if len(parts) >= 4 else None
                db.execute(
                    "INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?)",
                    (str(path), digest, stamp.isoformat(), task, kind, line[:400]),
                )
            db.commit()
        if maintenance and prune(db, datetime.now(UTC)):
            db.commit()
            try:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            except sqlite3.Error:
                pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["update", "sql"])
    parser.add_argument("query", nargs="?")
    args = parser.parse_args()
    if args.command == "update":
        update()
        return 0
    query = args.query or ""
    if not re.match(r"^\s*(SELECT|WITH)\b", query, re.I):
        print("SELECT or WITH required", file=sys.stderr)
        return 2
    try:
        with sqlite3.connect(
            f"file:{(watch_dir() / 'th.db').resolve().as_posix()}?mode=ro", uri=True
        ) as db:
            db.execute("PRAGMA query_only=ON")
            cursor = db.execute(query)
            if cursor.description is None:
                raise ValueError("query must return rows")
            print("\t".join(column[0] for column in cursor.description))
            for row in cursor.fetchmany(200):
                print("\t".join("" if value is None else str(value) for value in row))
    except (sqlite3.Error, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
