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
    "채택 모델",
    "active work",
    "진행 중",
    "decisions waiting",
    "결정 대기",
)
RECENT = ("recent decisions", "recent mistakes and lessons")
DATE = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def _date(text: str) -> date | None:
    match = DATE.search(text)
    try:
        return date.fromisoformat(match[1]) if match else None
    except ValueError:
        return None


def _named(title: str, names: tuple[str, ...]) -> bool:
    return any(title == name or title.startswith(name + " ") for name in names)


def _large(data: bytes) -> bool:
    return len(data) > MAX_BYTES or len(data.splitlines()) > MAX_LINES


def plan(data: bytes, today: date) -> tuple[bytes, bytes, bool]:
    """Return retained and removed bytes; unknown and protected text is immutable."""
    text = data.decode("utf-8")  # Invalid UTF-8 is never rewritten.
    lines = text.splitlines(keepends=True)
    protected: list[str] = []
    groups: dict[str, list[tuple[date, int, int]]] = {}
    section = ""
    preserve = False
    protected_level = 0
    i = 0
    while i < len(lines):
        heading = HEADING.match(lines[i].rstrip("\r\n"))
        if heading:
            level = len(heading[1])
            section = heading[2].lower()
            if protected_level and level <= protected_level:
                protected_level = 0
            preserve = bool(protected_level) or _named(section, PROTECTED)
            if preserve and not protected_level:
                protected_level = level
            if (
                not preserve
                and level == 2
                and re.match(r"^\d{4}-\d{2}-\d{2}(?:\s|$)", section)
                and _date(section) is not None
            ):
                end = i + 1
                while end < len(lines):
                    following = HEADING.match(lines[end].rstrip("\r\n"))
                    if following and len(following[1]) <= level:
                        break
                    end += 1
                stamp = _date(section)
                # Nested headings may contain protected or unknown sections.
                # Preserve the entire dated container rather than infer ownership.
                if not any(
                    HEADING.match(line.rstrip("\r\n")) for line in lines[i + 1 : end]
                ):
                    if stamp is not None:
                        groups.setdefault("dated sections", []).append((stamp, i, end))
                    i = end
                    continue
        if preserve:
            protected.append(lines[i])
        elif _named(section, RECENT) and re.match(
            r"^\s*(?:[-*+] |\d+[.)] |\|)", lines[i]
        ):
            stamp = _date(lines[i])
            if stamp is not None:
                end = i + 1
                # Keep multiline list entries together; table rows are atomic.
                if not lines[i].lstrip().startswith("|"):
                    while end < len(lines) and re.match(r"^(?: {2,}|\t)\S", lines[end]):
                        end += 1
                groups.setdefault(section, []).append((stamp, i, end))
                i = end
                continue
        i += 1
    if _large("".join(protected).encode()):
        return data, b"", True
    removed: set[int] = set()
    cutoff = today - timedelta(days=1)  # Today and yesterday.
    for entries in groups.values():
        latest = {
            start
            for _, start, _ in sorted(
                entries, key=lambda e: (e[0], e[1]), reverse=True
            )[:KEEP_LATEST]
        }
        for stamp, start, end in entries:
            if stamp < cutoff and start not in latest:
                removed.update(range(start, end))
    keep = "".join(
        line for index, line in enumerate(lines) if index not in removed
    ).encode()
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
