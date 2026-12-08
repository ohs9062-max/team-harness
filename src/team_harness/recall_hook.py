"""Best effort, bounded context additions for the journal hook."""

from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import sys

from team_harness import state_recall


def adoption_problem(verdict: str) -> bool:
    return bool(
        re.match(r"(?:채택 검증\s+)?(?:FAIL\b|보류(?:\s|$|[—:]))", verdict, re.I)
    )


def main() -> None:
    signal.alarm(2)
    if os.environ.get("TH_AUTO_RECALL") == "0":
        if sys.argv[1] == "events":
            print(sys.stdin.read(), end="")
        return
    if sys.argv[1] == "prompt":
        try:
            payload = json.load(sys.stdin)
            prompt = payload.get("prompt", "")
            if isinstance(prompt, str):
                lines = state_recall.topic_recall(sys.argv[2], prompt)
                if lines:
                    print("\n".join(lines))
        except (ValueError, AttributeError, OSError):
            pass
        return
    if sys.argv[1] == "launch":
        try:
            print(
                state_recall.launch_recall(
                    sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else ""
                ),
                end="\n",
            )
        except Exception:
            pass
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
