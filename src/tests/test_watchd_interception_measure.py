"""Measure real recovery launches with an isolated fake worker."""

import json
import os
from pathlib import Path
import subprocess
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("route", ["retry", "continue"])
def test_watchd_recovery_event(tmp_path: Path, route: str) -> None:
    home, watch, work, fake, task = (
        tmp_path / x for x in ("home", "watch", "work", "bin", "task")
    )
    for path in (home, watch, work, fake, task):
        path.mkdir()
    (task / "task.md").write_text("---\nkind: code\ntask_key: measure\n---\n")
    (tmp_path / "suffix").write_text("fake")
    codex = fake / "codex"
    codex.write_text("""#!/bin/sh
if [ ! -e "$TH_WORKER_OUTPUT_DIR/attempt" ]; then
  touch "$TH_WORKER_OUTPUT_DIR/attempt"
  sleep 1
  echo incomplete > "$TH_WORKER_OUTPUT_DIR/FAILED"
  exit 7
fi
echo done > "$TH_WORKER_OUTPUT_DIR/DONE"
exit 0
""")
    codex.chmod(0o755)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("TH_") and k != "PYTHONPATH"
    }
    env.update(
        HOME=str(home),
        PATH=f"{fake}:{os.environ['PATH']}",
        TH_WATCH_DIR=str(watch),
        TH_NO_DAEMON="1",
        TH_NO_MAINTENANCE="1",
        TH_ONCE="1",
        TH_WORKSPACE=str(work),
        TH_WORKER_SUFFIX=str(tmp_path / "suffix"),
        TH_CODEX_5H_BUDGET="1000000",
        TH_CODEX_SESSIONS_DIR=str(tmp_path / "sessions"),
        TH_DIGEST_COMMAND="/bin/true",
        TH_AUTO_RECALL="0",
        TEAM_HARNESS_JEV="0",
        TH_BRIEF_OK="isolated measurement",
    )
    subprocess.run(
        [str(ROOT / "scripts/th-launch.sh"), str(task), "codex", str(work)],
        env=env,
        cwd=work,
        check=True,
        capture_output=True,
        timeout=20,
    )
    deadline = time.monotonic() + 10
    while not (task / "FAILED").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (task / "FAILED").exists()
    if route == "retry":
        (task / "STATUS").write_text(
            "2026-01-01 00:00:00 START step=measure replay=safe\n"
        )
        shell = 'source "$1/scripts/th-watch-lib.sh"; th_python() { "$1/scripts/th-env.sh" "$@"; }; callback() { :; }; safe_step_auto_retry "$2" "$3" "$2/marker" callback "$4"'
        # Positional parameters in th_python are local to the function.
        shell = shell.replace(
            '"$1/scripts/th-env.sh"', '"' + str(ROOT / "scripts/th-env.sh") + '"'
        )
        subprocess.run(
            ["bash", "-c", shell, "bash", str(ROOT), str(task), str(watch), str(work)],
            env=env,
            cwd=work,
            check=True,
            capture_output=True,
            timeout=20,
        )
    else:
        result = subprocess.run(
            [
                str(ROOT / "scripts/th-env.sh"),
                "-m",
                "team_harness.stop_policy",
                str(task),
                str(watch),
                str(work),
            ],
            env=env,
            cwd=work,
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert "자동 계속" in result.stdout, result.stdout + result.stderr
    deadline = time.monotonic() + 10
    while not (task / "DONE").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (task / "DONE").exists()
    subprocess.run(
        [str(ROOT / "scripts/th-watchd.sh")],
        env=env,
        cwd=work,
        check=True,
        capture_output=True,
        timeout=20,
    )
    rows = [
        json.loads(line)
        for line in (watch / "exec_pipeline.jsonl").read_text().splitlines()
    ]
    rows = [row for row in rows if row["event"]["route"] == "th_launch"]
    event_id = rows[-1]["event"]["event_id"]
    event = [row for row in rows if row["event"]["event_id"] == event_id]
    assert {row["phase"] for row in event} == {"pre", "post"}, event
    assert sum(row["phase"] == "post" for row in event) == 1, event
    assert event[-1]["event"]["exit_code"] is None, event
    print(f"\nPASS watchd/{route} route=th_launch pre=1 post=1 exit_code=unknown")


def test_watchd_auto_continue_event(tmp_path: Path) -> None:
    home, watch, work, fake, task = (
        tmp_path / x for x in ("home", "watch", "work", "bin", "task")
    )
    for path in (home, watch, work, fake, task):
        path.mkdir()
    (task / "task.md").write_text("---\nkind: code\ntask_key: measure\n---\n")
    (tmp_path / "suffix").write_text("fake")
    codex = fake / "codex"
    codex.write_text("""#!/bin/sh
if [ ! -e "$TH_WORKER_OUTPUT_DIR/attempt" ]; then
  touch "$TH_WORKER_OUTPUT_DIR/attempt"
  sleep 1
  echo incomplete > "$TH_WORKER_OUTPUT_DIR/FAILED"
  exit 7
fi
echo done > "$TH_WORKER_OUTPUT_DIR/DONE"
exit 0
""")
    codex.chmod(0o755)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("TH_") and k != "PYTHONPATH"
    }
    env.update(
        HOME=str(home),
        PATH=f"{fake}:{os.environ['PATH']}",
        TH_WATCH_DIR=str(watch),
        TH_NO_DAEMON="1",
        TH_NO_MAINTENANCE="1",
        TH_ONCE="1",
        TH_WORKSPACE=str(work),
        TH_WORKER_SUFFIX=str(tmp_path / "suffix"),
        TH_CODEX_5H_BUDGET="1000000",
        TH_CODEX_SESSIONS_DIR=str(tmp_path / "sessions"),
        TH_DIGEST_COMMAND="/bin/true",
        TH_AUTO_RECALL="0",
        TEAM_HARNESS_JEV="0",
        TH_BRIEF_OK="isolated measurement",
    )
    subprocess.run(
        [str(ROOT / "scripts/th-launch.sh"), str(task), "codex", str(work)],
        env=env,
        cwd=work,
        check=True,
        capture_output=True,
        timeout=20,
    )
    deadline = time.monotonic() + 10
    while not (task / "FAILED").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (task / "FAILED").exists()
    # Simulate the completed digest/verification stage, leaving the policy
    # decision and relaunch to the real one-shot daemon.
    subprocess.run(
        [str(ROOT / "scripts/th-watchd.sh")],
        env=env,
        cwd=work,
        check=True,
        capture_output=True,
        timeout=30,
    )
    (task / ".th_digest.failed").touch()
    (task / "VERIFY_NONE").touch()
    subprocess.run(
        [str(ROOT / "scripts/th-watchd.sh")],
        env=env,
        cwd=work,
        check=True,
        capture_output=True,
        timeout=30,
    )
    deadline = time.monotonic() + 10
    while not (task / "DONE").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (task / "DONE").exists()
    subprocess.run(
        [str(ROOT / "scripts/th-watchd.sh")],
        env=env,
        cwd=work,
        check=True,
        capture_output=True,
        timeout=20,
    )
    rows = [
        json.loads(line)
        for line in (watch / "exec_pipeline.jsonl").read_text().splitlines()
    ]
    rows = [row for row in rows if row["event"]["route"] == "th_launch"]
    ids = list(dict.fromkeys(row["event"]["event_id"] for row in rows))
    assert len(ids) == 2, rows
    for event_id in ids:
        event = [row for row in rows if row["event"]["event_id"] == event_id]
        pre = len({row["event"]["event_id"] for row in event if row["phase"] == "pre"})
        post = sum(row["phase"] == "post" for row in event)
        assert (pre, post) == (1, 1), event
        assert event[-1]["event"]["exit_code"] is None
    print(
        "\nPASS watchd/auto_continue route=th_launch attempt1=pre1/post1 attempt2=pre1/post1 exit_code=unknown"
    )
