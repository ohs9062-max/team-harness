from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys


def test_git_hook_ledger_without_notice_and_other_route_notice(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    home = tmp_path / "home"
    home.mkdir()
    repo = home / "repo"
    repo.mkdir()
    (repo / ".claude").mkdir()
    task = home / "control-task"
    task.mkdir()
    env = dict(os.environ, HOME=str(home), TH_WATCH_DIR=str(home / "watch"))
    env.update(TH_NO_DAEMON="1", TH_NO_MAINTENANCE="1", PYTHONPATH=str(root / "src"))
    for key in ("TH_EXEC_ID", "TH_EXEC_EVENT_ID", "TH_OBSERVED_VERIFY"):
        env.pop(key, None)
    subprocess.run(["git", "init", "-q", str(repo)], env=env, check=True)

    def launch(*args: str) -> None:
        subprocess.run(
            [sys.executable, "-m", "team_harness.launch_pipeline", *args],
            cwd=repo,
            env=env,
            check=True,
        )

    launch("git", "post", "merge")
    journal = repo / ".claude"
    assert not (journal / "inbox.md").exists()
    assert not (journal / "inbox.routes").exists()
    assert not (home / "watch" / "inbox_unread").exists()
    records = [
        json.loads(line)
        for line in (home / "watch" / "exec_pipeline.jsonl").read_text().splitlines()
    ]
    assert {r["phase"] for r in records if r["event"]["route"] == "git_hook"} == {
        "pre",
        "post",
    }

    # A shim-observed process exits through state_index and observation_events.
    code = (
        "from team_harness import state_index; import sys; "
        "row=dict(pid=987654321, start='one', task=sys.argv[1], "
        "session_id=None, claude_pid=None, workspace=sys.argv[2], kind='job', "
        "origin='coordinator', worker_task=None, cmd='codex', route_key='shim-session'); "
        "state_index.update([row], maintenance=True); state_index.update([], maintenance=True)"
    )
    env["TH_OBSERVE"] = "1"
    subprocess.run(
        [sys.executable, "-c", code, str(task), str(repo)],
        cwd=repo,
        env=env,
        check=True,
    )
    lines = (journal / "inbox.md").read_text().splitlines()
    assert len(lines) == 1 and "관찰 종료" in lines[0] and "판독 불가" in lines[0]
    assert len((journal / "inbox.routes").read_text().splitlines()) == 1
    assert (
        sum(
            len(p.read_text().splitlines())
            for p in (home / "watch" / "inbox_unread").glob("*.tsv")
        )
        == 1
    )
