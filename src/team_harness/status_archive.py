"""Deterministic, conservative coordinator status archival (no model calls)."""

from __future__ import annotations

from datetime import date
from datetime import datetime
from datetime import timedelta
import fcntl
import hashlib
import os
from pathlib import Path
import re
import tempfile

MAX_BYTES = 2048
MAX_LINES = 40
KEEP_LATEST = 5
PROTECTED = (
    "사용자 의도·선호",
    "사용자 의도",
    "사용자 선호",
    "fixed principles",
    "adopted model",
    "현재 채택 모델",
    "채택 모델",
    "채택·후보",
    "decisions waiting",
    "사용자 결정 대기",
    "결정 대기",
    "운영 주의",
)
ACTIVE = ("active work", "진행 중")
RECENT = ("recent decisions", "recent mistakes", "recent decisions/mistakes")
DATE = re.compile(r"(?<![\d-])(?:\d{4}-)?\d{2}-\d{2}(?![\d-])")
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
NOTICE = re.compile(r"^- \(\d{4}-\d{2}-\d{2} 자동 이관: (\d+)줄 → history\.md\)\s*$")
ENTRY = re.compile(r"^\s*(?:[-*+] |\d+[.)] |\|)")


def _date(text: str, today: date) -> date | None:
    match = DATE.search(text)
    if not match:
        return None
    value = match[0]
    if len(value) == 10:
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    # A yearless date denotes its most recent occurrence, including leap days.
    for year in range(today.year, max(0, today.year - 8), -1):
        try:
            stamp = date.fromisoformat(f"{year:04}-{value}")
        except ValueError:
            continue
        if stamp <= today:
            return stamp
    return None


def _named(title: str, names: tuple[str, ...]) -> bool:
    return any(title == name or title.startswith(name + " ") for name in names)


def _title(title: str) -> str:
    return re.split(r"\s*[（(]|\s+—\s*", title.lower(), maxsplit=1)[0].strip()


def _time(text: str) -> str:
    stamp = DATE.search(text)
    clock = re.match(r"\s+(\d{2}:\d{2})", text[stamp.end() :]) if stamp else None
    return clock[1] if clock else "00:00"


def _large(data: bytes) -> bool:
    return len(data) > MAX_BYTES or len(data.splitlines()) > MAX_LINES


def plan(data: bytes, today: date) -> tuple[bytes, bytes, bool]:
    """Archive only recognized dated records; preserve all other original bytes."""
    lines = data.decode("utf-8").splitlines(keepends=True)
    removed: set[int] = set()
    notices: dict[int, str] = {}
    replaced_notices: set[int] = set()
    protected_level = 0
    cutoff = today - timedelta(days=1)  # Today and yesterday.
    i = 0
    while i < len(lines):
        heading = HEADING.match(lines[i].rstrip("\r\n"))
        if not heading:
            i += 1
            continue
        level = len(heading[1])
        title = _title(heading[2])
        if protected_level and level <= protected_level:
            protected_level = 0
        if protected_level or _named(title, PROTECTED):
            if not protected_level and level > 1:
                protected_level = level
            i += 1
            continue
        end = i + 1
        while end < len(lines) and not HEADING.match(lines[end].rstrip("\r\n")):
            end += 1
        stamp = _date(title, today)
        dated = level == 2 and DATE.match(title) is not None and stamp is not None
        # A nested heading makes dated-section ownership ambiguous: keep it all.
        nested = (
            end < len(lines) and len(lines[end]) - len(lines[end].lstrip("#")) > level
        )
        section_removed: set[int] = set()
        if dated and not nested and stamp is not None and stamp < cutoff:
            section_removed.update(range(i, end))
        elif level > 1 and (
            _named(title, ACTIVE)
            or _named(title, RECENT)
            or re.fullmatch(r"최근 .*기록", title)
        ):
            entries: list[tuple[date, int, int]] = []
            j = i + 1
            while j < end:
                entry_date = _date(lines[j], today) if ENTRY.match(lines[j]) else None
                if entry_date is None or NOTICE.match(lines[j]):
                    j += 1
                    continue
                stop = j + 1
                if not lines[j].lstrip().startswith("|"):
                    while stop < end and re.match(r"^(?: {2,}|\t)\S", lines[stop]):
                        stop += 1
                entries.append((entry_date, j, stop))
                j = stop
            latest = {
                start
                for _, start, _ in sorted(
                    entries,
                    key=lambda e: (e[0], _time(lines[e[1]]), -e[1]),
                    reverse=True,
                )[:KEEP_LATEST]
            }
            for entry_date, start, stop in entries:
                eligible = (
                    (today - entry_date).days >= 3
                    if _named(title, ACTIVE)
                    else entry_date < cutoff and start not in latest
                )
                if eligible:
                    section_removed.update(range(start, stop))
        if section_removed:
            prior = [j for j in range(i + 1, end) if NOTICE.match(lines[j])]
            total = len(section_removed - set(prior))
            for j in prior:
                match = NOTICE.match(lines[j])
                if match:
                    total += int(match[1])
            replaced_notices.update(prior)
            removed.update(section_removed - set(prior))
            newline = "\r\n" if lines[i].endswith("\r\n") else "\n"
            position = i if i in section_removed else i + 1
            notices[position] = (
                f"- ({today.isoformat()} 자동 이관: {total}줄 → history.md){newline}"
            )
        i = end
    kept: list[str] = []
    for index, line in enumerate(lines):
        if index in notices:
            kept.append(notices[index])
        if index not in removed and index not in replaced_notices:
            kept.append(line)
    keep = "".join(kept).encode()
    old = "".join(line for index, line in enumerate(lines) if index in removed).encode()
    return keep, old, _large(keep)


def _signature(path: Path) -> tuple[int, int, int, int]:
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _sync_write(path: Path, data: bytes) -> None:
    with path.open("wb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())


def archive_status(root: Path, now: datetime, *, dry_run: bool = False) -> bool:
    """Archive under an advisory lock and recheck noncooperating editor writes."""
    status = root / "current_status.md"
    if not status.is_file() or status.is_symlink():
        return False
    with (root / ".status_archive.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        signature = _signature(status)
        original = status.read_bytes()
        try:
            keep, old, oversized = plan(original, now.date())
        except UnicodeDecodeError:
            return False
        if _signature(status) != signature:
            return False
        if dry_run:
            return bool(old)
        if oversized:
            from team_harness.workspace_archive import watch_dir

            wd = watch_dir()
            wd.mkdir(parents=True, exist_ok=True)
            with (wd / "events.log").open("a", encoding="utf-8") as out:
                out.write(
                    f"{now.isoformat()} status archive warning: {status} exceeds {MAX_BYTES} bytes/{MAX_LINES} lines; protected/unknown/recent content retained\n"
                )
        if not old:
            return False
        archive = root / "archive"
        archive.mkdir(exist_ok=True)
        digest = hashlib.sha256(original).hexdigest()
        backup = archive / f"current_status_{digest}.md"
        if not backup.exists():
            _sync_write(backup, original)
        if _signature(status) != signature:
            return False
        history = root / "history.md"
        marker = f"<!-- status-archive:{hashlib.sha256(old).hexdigest()} -->\n".encode()
        # One transaction marker makes retries after append-before-rename safe.
        with history.open("a+b") as out:
            fcntl.flock(out, fcntl.LOCK_EX)
            out.seek(0)
            previous = out.read()
            if marker not in previous:
                out.seek(0, os.SEEK_END)
                out.write(b"\n" + marker + old + b"\n")
                out.flush()
                os.fsync(out.fileno())
        fd, temporary = tempfile.mkstemp(prefix=".current_status.", dir=root)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(keep)
                out.flush()
                os.fsync(out.fileno())
            os.chmod(temporary, status.stat().st_mode & 0o777)
            if _signature(status) != signature:
                return False
            os.replace(temporary, status)
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return True
