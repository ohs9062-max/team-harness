"""Classify terminal worker markers for automatic continuation."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from datetime import timezone
import fcntl
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time
from typing import Literal

from team_harness.one_line import one_line
from team_harness.worker_digest import live_pids
from team_harness.worker_digest import quota_lock_active
from team_harness.worker_digest import verify
from team_harness.worker_relaunch import launch_arguments
from team_harness.worker_relaunch import relaunch_worker

StopClassification = Literal["ok", "self_stop", "allowed_fail"]

_REMAINING = re.compile(
    r"남음|남은|remaining|incomplete|partial|미구현|not implemented|일부만",
    re.IGNORECASE,
)
_ALLOWED = re.compile(
    r"quota|쿼터|rate[ -]?limit|속도 제한|\b429\b|too many requests|"
    r"resource[_ -]exhausted|capacity|용량|"
    r"(?:permission|권한|authentication|인증|license|라이선스)"
    r".{0,30}(?:denied|failed|failure|error|거부|실패|오류|없음|만료)|"
    r"time[ -]?limit|timeout|시간 제한|시간 초과|"
    r"(?:같은|동일|same).{0,30}(?:수정|fix).{0,30}(?:2회|두 번|twice|two times).{0,30}(?:실패|fail)|"
    r"(?:설정|setup).{0,30}(?:3회|세 번|three times).{0,30}(?:실패|fail)|"
    r"(?:다른|서로 다른|different).{0,30}(?:방식|방법|approach).{0,30}(?:2회|두 번|twice|two times).{0,30}(?:거부|deni)",
    re.IGNORECASE | re.DOTALL,
)


def _allowed_failure(reason: str) -> bool:
    if _ALLOWED.search(reason):
        return True
    twice = re.search(
        r"2\s*(?:회|차례|번)|두\s*(?:번|차례)|twice|two times", reason, re.IGNORECASE
    )
    failure = re.search(r"실패|fail", reason, re.IGNORECASE)
    if twice and failure and re.search(r"같은|동일|same", reason, re.IGNORECASE):
        return bool(re.search(r"수정|fix", reason, re.IGNORECASE))
    three = re.search(
        r"3\s*(?:회|차례|번)|세\s*(?:번|차례)|three times", reason, re.IGNORECASE
    )
    if three and failure and re.search(r"설정|setup", reason, re.IGNORECASE):
        return True
    denial = re.search(r"거부|deni", reason, re.IGNORECASE)
    return bool(
        twice
        and denial
        and re.search(r"다른|different", reason, re.IGNORECASE)
        and re.search(r"방식|방법|approach", reason, re.IGNORECASE)
    )


def classify_stop_text(text: str, task_dir: Path | None = None) -> StopClassification:
    """Classify an explicit terminal result card when no marker directory exists."""
    if task_dir is not None and (
        (task_dir / "DONE").is_file() or (task_dir / "FAILED").is_file()
    ):
        return classify_stop(task_dir)
    match = re.search(
        r"(?im)^\s*(?:\*\*)?(FAILED|DONE)(?:\*\*)?\s*[:：-]?\s*(.*)$", text
    )
    if match is None:
        return "ok"
    reason = text[match.start(2) :]
    if match.group(1).upper() == "FAILED":
        return "allowed_fail" if _allowed_failure(reason) else "self_stop"
    return "self_stop" if _REMAINING.search(reason) else "ok"


def continuation_prompt(
    prompt: str, reason: str, count: int, task_dir: Path | None = None
) -> str:
    """Append the previous result without discarding the original assignment."""
    if task_dir is not None and (task_dir / "verify_result.txt").is_file():
        reason += "\n" + (task_dir / "verify_result.txt").read_text(
            encoding="utf-8", errors="replace"
        )
    return (
        f"{prompt}\n\n## 자동 계속 ({count}차)\n\n직전 사유:\n{reason}\n\n"
        "남은 항목을 이어서 끝까지 하라, 이미 된 것은 다시 하지 마라."
    )


def classify_stop(task_dir: Path) -> StopClassification:
    """Classify the current terminal marker; uncertainty favors continuation."""
    failed = task_dir / "FAILED"
    done = task_dir / "DONE"
    if failed.is_file():
        reason = failed.read_text(encoding="utf-8", errors="replace")
        return "allowed_fail" if _allowed_failure(reason) else "self_stop"
    if done.is_file():
        result_path = task_dir / "verify_result.json"
        if (task_dir / "verify.sh").is_file() and (
            not result_path.is_file()
            or result_path.stat().st_mtime_ns < done.stat().st_mtime_ns
        ):
            verify(task_dir, "done")
        try:
            result = json.loads(result_path.read_text())
            failures = [
                name
                for name, item in result["items"].items()
                if item["verdict"] == "FAIL"
            ]
            state = result["items"].get("상태", {})
            if failures == ["상태"] and "작업 미완료" in state.get("reason", ""):
                if live_pids(task_dir):
                    return "ok"
                result, _ = verify(task_dir, "done")
            script = result["items"]["verify"]
            if (
                (task_dir / "verify.sh").is_file()
                and (task_dir / "verify_result.json").stat().st_mtime_ns
                >= done.stat().st_mtime_ns
                and (
                    script.get("script_exit_code") == "0"
                    or (
                        "script_exit_code" not in script
                        and script["verdict"] in {"PASS", "WARN"}
                    )
                )
            ):
                return "ok"
        except (OSError, ValueError, KeyError, TypeError):
            pass
        fingerprint_path = task_dir / ".auto_continue_done_fingerprint"
        if (
            fingerprint_path.is_file()
            and fingerprint_path.read_text().strip() == _done_fingerprint(task_dir)
        ):
            return "ok"
        if (task_dir / "VERIFY_FAILED").is_file():
            return "self_stop"
        body = done.read_text(encoding="utf-8", errors="replace")
        return "self_stop" if _REMAINING.search(body) else "ok"
    return "ok"


def _done_fingerprint(task: Path) -> str:
    """Hash DONE and task outputs, excluding harness bookkeeping and logs."""
    digest = hashlib.sha256((task / "DONE").read_bytes())
    excluded = {
        "DONE",
        "STATUS",
        "WORKLOG.md",
        "task.md",
        "verify.sh",
        "VERIFIED",
        "VERIFY_NONE",
        "VERIFY_FAILED",
        "verify_result.json",
        "verify_result.txt",
        "digest.md",
        "worker.pid",
        "job.pid",
    }
    for path in sorted(task.rglob("*")):
        relative = path.relative_to(task)
        if (
            any(part.startswith(".") for part in relative.parts)
            or path.name in excluded
            or path.suffix == ".log"
            or not path.is_file()
            or path.is_symlink()
        ):
            continue
        digest.update(str(relative).encode())
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def remember_done(task: Path) -> None:
    """Record the result before a continuation, for every execution path."""
    if (task / "DONE").is_file() and not (task / "FAILED").is_file():
        (task / ".auto_continue_done_fingerprint").write_text(
            _done_fingerprint(task) + "\n"
        )


# TH-D44 was deployed at 10:33 Asia/Seoul on 2026-10-29.
_DEPLOYED = datetime(
    2026, 10, 29, 10, 33, tzinfo=timezone(timedelta(hours=9))
).timestamp()


def _last_launch_time(task: Path, watch_dir: Path) -> float | None:
    """Find the latest launch, rejecting malformed matching evidence."""
    times: list[float] = []
    ledger = watch_dir / "usage.jsonl"
    if ledger.exists():
        for line in ledger.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    return None
                if Path(row["task"]).resolve() != task.resolve():
                    continue
                at = datetime.fromisoformat(row["at"].replace("Z", "+00:00"))
                if at.tzinfo is None:
                    return None
                times.append(at.timestamp())
            except (ValueError, KeyError, TypeError, AttributeError):
                return None
    status = task / "STATUS"
    if status.exists():
        for line in status.read_text(encoding="utf-8").splitlines():
            if " LAUNCH " in line:
                try:
                    times.append(
                        datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").timestamp()
                    )
                except ValueError:
                    return None
    return max(times) if times else None


def _eligible_signature(task: Path, watch_dir: Path) -> str | None:
    marker = task / ("FAILED" if (task / "FAILED").is_file() else "DONE")
    stat = marker.stat()
    now = time.time()
    launched = _last_launch_time(task, watch_dir)
    if (
        launched is None
        or launched <= _DEPLOYED
        or not (0 <= now - stat.st_mtime <= 30 * 60)
        or stat.st_mtime <= launched
    ):
        return None
    signature = f"{marker.name} {stat.st_mtime_ns} {stat.st_size}"
    seen = task / ".auto_continue_signature"
    if seen.exists() and seen.read_text(encoding="utf-8").strip() == signature:
        return None
    return signature


TAKEN_OVER = ".th_taken_over"


def taken_over(task: Path) -> bool:
    """A coordinator looked this stop up after it happened (th-why)."""
    seen = task / TAKEN_OVER
    stops = [task / name for name in ("FAILED", "DONE") if (task / name).is_file()]
    try:
        return bool(stops) and seen.stat().st_mtime_ns >= max(
            stop.stat().st_mtime_ns for stop in stops
        )
    except OSError:
        return False


def note_taken_over(target: str) -> None:
    """Record a coordinator's lookup so the watcher does not relaunch the worker."""
    import os

    if os.environ.get("TH_ROLE") == "worker" or any(
        os.environ.get(key) for key in ("TH_JOB_TASK", "TH_WORKER_OUTPUT_DIR")
    ):
        return
    task = Path(target).expanduser()
    if (task / "FAILED").is_file() or (task / "DONE").is_file():
        try:
            (task / TAKEN_OVER).touch()
        except OSError:
            pass


def continue_stopped_task(task: Path, watch_dir: Path, owner: Path) -> str:
    """Continue a stopped th-launch task, returning an event description if needed."""
    lock_path = task / ".auto_continue.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (
            (task / "STOPPED_BY_USER").exists()
            or (task / "KILLED").exists()
            or classify_stop(task) != "self_stop"
        ):
            (task / ".th_daemon.settled").touch()
            return ""
        fingerprint_path = task / ".auto_continue_done_fingerprint"
        fingerprint = (
            _done_fingerprint(task)
            if (task / "DONE").is_file() and not (task / "FAILED").is_file()
            else None
        )
        if (
            fingerprint
            and fingerprint_path.exists()
            and fingerprint_path.read_text().strip() == fingerprint
        ):
            (task / ".th_daemon.settled").touch()
            return ""
        signature = _eligible_signature(task, watch_dir)
        if signature is None:
            return ""
        if taken_over(task):
            return "자동 계속 중지 — 코디네이터가 실패를 조회해 이어받음 (th-why)"
        task_file = task / "task.md"
        try:
            text = task_file.read_text(encoding="utf-8")
        except OSError as exc:
            return f"자동 계속 실패: {exc}"
        if (
            (task / "FAILED").is_file()
            and not (task / "verify.sh").is_file()
            and re.search(r"(?m)^\s*kind:\s*['\"]?research['\"]?\s*(?:#.*)?$", text)
        ):
            return ""
        try:
            args = launch_arguments(task, watch_dir)
        except (FileNotFoundError, ValueError):
            return ""
        if quota_lock_active(watch_dir / f"quota_lock.{args[1]}"):
            return ""
        count_path = task / ".auto_continue_count"
        count = int(count_path.read_text().strip()) if count_path.exists() else 0
        if count >= 2:
            return "자동 계속 소진 — 작업 분할 필요"
        reason_path = task / ("FAILED" if (task / "FAILED").is_file() else "DONE")
        reason = reason_path.read_text(encoding="utf-8", errors="replace")
        evidence = ""
        if (task / "VERIFY_FAILED").is_file():
            evidence = (task / "VERIFY_FAILED").read_text(
                encoding="utf-8", errors="replace"
            )
        section = f"\n\n## 자동 계속 ({count + 1}차)\n\n직전 사유:\n{reason}\n"
        section += "\n" + evidence
        section += "\n남은 항목을 이어서 끝까지 하라, 이미 된 것은 다시 하지 마라.\n"
        if (task / "VERIFY_FAILED").exists():
            result = task / ".th_verify_output.txt"
            if not result.exists():
                result = task / "VERIFY_FAILED"
            if result.exists():
                tail = "\n".join(
                    result.read_text(encoding="utf-8", errors="replace").splitlines()[
                        -20:
                    ]
                )
                section += f"\n검수 출력 마지막 20줄:\n{tail}\n"
        previous_signature = (
            (task / ".auto_continue_signature").read_bytes()
            if (task / ".auto_continue_signature").exists()
            else None
        )
        previous_fingerprint = (
            fingerprint_path.read_bytes() if fingerprint_path.exists() else None
        )
        had_count = count_path.exists()
        (task / ".auto_continue_signature").write_text(
            signature + "\n", encoding="utf-8"
        )
        if fingerprint:
            fingerprint_path.write_text(fingerprint + "\n")
        with task_file.open("a", encoding="utf-8") as stream:
            stream.write(section)
        count_path.write_text(str(count + 1), encoding="utf-8")
        try:
            relaunch_worker(task, args, owner, auto_continue=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            if isinstance(exc, subprocess.CalledProcessError) and exc.returncode == 75:
                task_file.write_text(text, encoding="utf-8")
                for path, previous in (
                    (task / ".auto_continue_signature", previous_signature),
                    (fingerprint_path, previous_fingerprint),
                ):
                    if previous is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.write_bytes(previous)
                if had_count:
                    count_path.write_text(str(count), encoding="utf-8")
                else:
                    count_path.unlink(missing_ok=True)
                return ""
            detail = str(exc)
            if isinstance(exc, subprocess.CalledProcessError):
                detail = (
                    b"".join(
                        part
                        for part in (exc.stdout, exc.stderr)
                        if isinstance(part, bytes)
                    )
                    .decode(errors="replace")
                    .strip()
                    or detail
                )
            return one_line(f"자동 계속 실패: {detail}")
        event_reason = one_line(reason).strip()
        if evidence:
            event_reason += " | 검수 근거: " + (
                " ".join(
                    line.strip() for line in evidence.splitlines() if "[FAIL]" in line
                )
                or " ".join(evidence.splitlines())[:500]
            )
        return one_line(f"자동 계속({count + 1}/2): {event_reason}")


def main() -> None:
    import sys

    task, watch_dir, owner = (Path(arg) for arg in sys.argv[1:])
    try:
        print(continue_stopped_task(task, watch_dir, owner))
    except (OSError, ValueError) as exc:
        print(f"자동 계속 실패: {exc}")


if __name__ == "__main__":
    main()
