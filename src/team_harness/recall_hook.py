"""Best effort, bounded context additions for the journal hook."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import signal
import sqlite3
import sys
import tempfile
import time

from team_harness import state_recall


def session_output(
    session: object, lines: list[str], failure: str = "", reset: bool = False
) -> list[str]:
    if not isinstance(session, str) or not session:
        return [f"DB 이력 조회 실패: {failure}"] if failure else lines
    directory = state_recall.watch_dir() / "recall_seen"
    name = hashlib.sha256(session.encode()).hexdigest()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / ".lock").open("a") as lock:
            lock_deadline = time.monotonic() + 0.1
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= lock_deadline:
                        raise
                    time.sleep(0.005)
            path = directory / f"{name}.json"
            try:
                state = json.loads(path.read_text())
                if not isinstance(state, dict):
                    state = {}
            except (OSError, ValueError):
                state = {}
            seen = state.get("seen", [])
            if not isinstance(seen, list):
                seen = []
            if reset:
                seen = []
                result: list[str] = []
                old_failure = ""
            elif failure:
                result = (
                    []
                    if state.get("failure") == failure
                    else [f"DB 이력 조회 실패: {failure}"]
                )
                old_failure = failure
            else:
                header = (
                    lines[:1] if lines and lines[0].startswith("관련 이력(") else []
                )
                body = lines[1:] if header else lines
                result = []
                for line in body:
                    digest = hashlib.sha256(line.encode()).hexdigest()
                    if digest not in seen:
                        seen.append(digest)
                        result.append(line)
                if result:
                    result = header + result
                old_failure = ""
            fd, tmp = tempfile.mkstemp(prefix=f".{name}.", dir=directory)
            try:
                with os.fdopen(fd, "w") as out:
                    json.dump({"seen": seen[-500:], "failure": old_failure}, out)
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            for entry in directory.iterdir():
                if re.fullmatch(r"[0-9a-f]{64}\.json", entry.name) and entry != path:
                    try:
                        if entry.stat().st_mtime < time.time() - 7 * 86400:
                            entry.unlink()
                    except OSError:
                        pass
            return result
    except (OSError, ValueError):
        return [f"DB 이력 조회 실패: {failure}"] if failure else lines


def prompt_recall(owner: str, prompt: str) -> list[str]:
    path = state_recall.watch_dir() / "th.db"
    with sqlite3.connect(
        f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.1
    ) as db:
        return state_recall.topic_history(
            db,
            owner,
            prompt,
            deadline=time.monotonic() + 0.65,
            include_recent=True,
            strict=True,
        )


def adoption_problem(verdict: str) -> bool:
    return bool(
        re.match(r"(?:채택 검증\s+)?(?:FAIL\b|보류(?:\s|$|[—:]))", verdict, re.I)
    )


def main() -> None:
    signal.alarm(2)
    if os.environ.get("TH_ROLE") == "worker":
        if sys.argv[1] == "events":
            print(sys.stdin.read(), end="")
        return
    if os.environ.get("TH_AUTO_RECALL") == "0":
        if sys.argv[1] == "events":
            print(sys.stdin.read(), end="")
        return
    if sys.argv[1] in ("prompt", "session", "timeout"):
        try:
            payload = json.load(sys.stdin)
            session = payload.get("session_id")
            if sys.argv[1] == "session":
                if payload.get("source") in ("compact", "clear"):
                    session_output(session, [], reset=True)
                return
            if sys.argv[1] == "timeout":
                lines = session_output(session, [], "시간 초과")
                if lines:
                    print("\n".join(lines))
                return
            prompt = payload.get("prompt", "")
            if isinstance(prompt, str):
                prompt = re.sub(
                    r"<system-reminder>\s*\[SYSTEM NOTIFICATION - NOT USER INPUT\]"
                    r"(?:(?!</system-reminder>).)*<task-notification(?:\s[^>]*)?>"
                    r".*?</task-notification>\s*</system-reminder>"
                    r"|<task-notification(?:\s[^>]*)?>.*?</task-notification>",
                    "",
                    prompt,
                    flags=re.S,
                ).strip()
                if not prompt:
                    return

                def timed_out(_signum: int, _frame: object) -> None:
                    raise TimeoutError("시간 초과")

                signal.signal(signal.SIGALRM, timed_out)
                signal.setitimer(signal.ITIMER_REAL, 0.8)
                try:
                    recalled = prompt_recall(sys.argv[2], prompt)
                    failure = ""
                except (OSError, sqlite3.Error, ValueError, TimeoutError) as exc:
                    recalled = []
                    failure = state_recall.failure_reason(
                        exc, state_recall.watch_dir() / "th.db"
                    )
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
                lines = session_output(session, recalled, failure)
                if lines:
                    print("\n".join(lines))
        except (ValueError, AttributeError, OSError):
            pass
        return
    if sys.argv[1] == "launch":
        try:

            def launch_timeout(_signum: int, _frame: object) -> None:
                raise TimeoutError("시간 초과")

            signal.signal(signal.SIGALRM, launch_timeout)
            signal.setitimer(signal.ITIMER_REAL, 0.8)
            print(
                state_recall.launch_recall(
                    sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else ""
                ),
                end="\n",
            )
        except Exception:
            pass
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
        return
    if sys.argv[1] == "recent":
        try:
            sys.argv = [sys.argv[0], "recent", sys.argv[2]]
            state_recall.main()
        except Exception:
            pass
        return
    data = sys.stdin.read()

    # Buffer all output until complete so a timeout cannot suppress or duplicate input.
    def timed_out(_signum: int, _frame: object) -> None:
        raise TimeoutError

    signal.signal(signal.SIGALRM, timed_out)
    try:
        path = state_recall.watch_dir() / "th.db"
        with sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.2
        ) as db:
            tasks = [row[0] for row in db.execute("SELECT task FROM tasks")]
            result: list[str] = []
            seen: set[str] = set()
            lines = data.splitlines()
            for line in lines:
                result.append(line)
                fields = [part.strip() for part in line.split("|")]
                if len(fields) < 3:
                    legacy = re.fullmatch(r"(실패|중단)\s+(\S+)", line.strip())
                    start_failure = re.search(
                        r"자동 독립 검증 시작 실패\s*—\s*(\S+?):\s*.+", line
                    )
                    if legacy:
                        kind, name = legacy.groups()
                    elif start_failure:
                        kind, name = "실패", start_failure.group(1)
                    else:
                        continue
                else:
                    name, kind = fields[1:3]
                adoption = kind == "채택 검증"
                verdict = fields[3] if len(fields) > 3 else ""
                inspection = fields[4] if len(fields) > 4 else ""
                problem = (
                    "실패" in kind
                    or "중단" in kind
                    or kind == "워커 오류(쿼터·용량)"
                    or (
                        kind in ("검증 결과", "완료", "관찰 종료")
                        and bool(
                            re.match(r"(?:FAIL|실패)(?:\b|\s|$)", inspection, re.I)
                        )
                    )
                    or (kind == "자동 계속" and bool(re.search(r"소진|실패", verdict)))
                    or (adoption and adoption_problem(verdict))
                )
                if not problem:
                    continue
                original_name = name.rstrip("/")
                name = re.sub(r"/\.th_adopt/[^/]+$", "", original_name)
                matches = [
                    task for task in tasks if task == name or task.endswith("/" + name)
                ]
                if not matches and adoption and name != original_name:
                    matches = [
                        task
                        for task in tasks
                        if task == original_name or task.endswith("/" + original_name)
                    ]
                if len(matches) != 1 or matches[0] in seen or len(seen) >= 2:
                    continue
                task = matches[0]
                seen.add(task)
                adoption_folder = None
                for item in lines:
                    parts = [part.strip() for part in item.split("|")]
                    if (
                        len(parts) < 4
                        or parts[2] != "채택 검증"
                        or not adoption_problem(parts[3])
                    ):
                        continue
                    notice_name = parts[1].rstrip("/")
                    parent = re.sub(r"/\.th_adopt/[^/]+$", "", notice_name)
                    parents = [
                        t for t in tasks if t == parent or t.endswith("/" + parent)
                    ]
                    selected = parents
                    if not parents and parent != notice_name:
                        selected = [
                            t
                            for t in tasks
                            if t == notice_name or t.endswith("/" + notice_name)
                        ]
                    if selected == [task]:
                        adoption_folder = (
                            task
                            if parent == notice_name
                            else re.sub(r"/\.th_adopt/[^/]+$", "", task)
                        ) + "/.th_adopt"
                        break
                result.extend(
                    state_recall.notification_summary(
                        db,
                        task,
                        "\n".join(lines),
                        adoption_folder is not None,
                        adoption_folder,
                    )
                )
        print("\n".join(result), end="\n" if data.endswith("\n") else "")
    except Exception:
        print(data, end="")


if __name__ == "__main__":
    main()
