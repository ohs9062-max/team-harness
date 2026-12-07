"""Best effort, bounded context additions for the journal hook."""

from __future__ import annotations

import os
import re
import signal
import sqlite3
import sys

from team_harness import state_recall


def main() -> None:
    signal.alarm(2)
    if os.environ.get("TH_AUTO_RECALL") == "0":
        if sys.argv[1] == "events":
            print(sys.stdin.read(), end="")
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
            count = 0
            additions = 0
            for line in data.splitlines():
                result.append(line)
                fields = [part.strip() for part in line.split("|")]
                if count >= 2 or additions >= 40:
                    continue
                if len(fields) < 3:
                    # Older inbox entries use a leading kind followed by a path.
                    legacy = re.fullmatch(r"(실패|중단)\s+(\S+)", line.strip())
                    if not legacy:
                        continue
                    kind, name = legacy.groups()
                else:
                    name, kind = fields[1:3]
                adoption = kind == "채택 검증"
                verdict = fields[3] if len(fields) > 3 else ""
                problem = (
                    "실패" in kind
                    or "중단" in kind
                    or kind == "워커 오류(쿼터·용량)"
                    or (
                        kind == "검증 결과"
                        and len(fields) > 4
                        and bool(re.match(r"(?:FAIL|실패)(?:\b|\s|$)", fields[4], re.I))
                    )
                    or (
                        adoption
                        and bool(re.search(r"(?:\bFAIL\b|보류)", verdict, re.I))
                    )
                )
                if not problem:
                    continue
                name = re.sub(r"/\.th_adopt/[^/]+/?$", "", name).rstrip("/")
                matches = [
                    task for task in tasks if task == name or task.endswith("/" + name)
                ]
                if len(matches) != 1:
                    continue
                task = matches[0]
                extra = state_recall.why(task, 12, readonly=True).splitlines()
                if adoption:
                    row = db.execute(
                        "SELECT verdict,counterexample FROM adoptions WHERE folder=? ORDER BY at DESC LIMIT 1",
                        (task.rstrip("/") + "/.th_adopt",),
                    ).fetchone()
                    if row:
                        extra.insert(
                            0,
                            f"채택 검증: {row[0] or '없음'} · 반례: {row[1] or '없음'}",
                        )
                extra = [
                    " ".join(text.splitlines())[:300]
                    for text in extra[: 40 - additions]
                ]
                result.extend(extra)
                additions += len(extra)
                count += 1
        print("\n".join(result), end="\n" if data.endswith("\n") else "")
    except Exception:
        print(data, end="")


if __name__ == "__main__":
    main()
