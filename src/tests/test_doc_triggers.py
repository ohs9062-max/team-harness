import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from team_harness.doc_triggers import events
from team_harness.doc_triggers import parse_map
from team_harness.doc_triggers import reminders
from team_harness.doc_triggers import session_start

ROOT = Path(__file__).resolve().parents[2]


def setup_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.delenv("TH_ROLE", raising=False)
    (tmp_path / "AGENTS.md").write_text(
        "## 9. 문서 지도\n| 문서 | 내용 | 읽을 때 |\n|---|---|---|\n| `design/requirements.md` | 요구 | 지시서 |\n| `design/decisions.md` | 결정 | push, 수정:src/** |\n| `policy.md` | 정책 | 실험, 지시서 |\n| `protocol/` | 절차 | th protocol |\n"
    )
    return tmp_path


def test_map_events_and_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = setup_map(tmp_path, monkeypatch)
    assert len(parse_map(root)) == 4
    assert events("git push") == ["push"]
    assert events("th protocol run") == ["th protocol"]
    assert "지시서" in events("th-launch.sh foo")
    assert reminders(root, "수정", "s", "src/foo.py")[0].startswith(
        "먼저 읽을 문서(수정): design/decisions.md"
    )
    assert not reminders(root, "push", "s")
    assert len(reminders(root, "지시서", "s")) == 2
    assert not reminders(root, "지시서", "s")
    assert len(reminders(root, "실험", "other")) == 1
    assert len(reminders(root, "th protocol", "other")) == 1
    monkeypatch.setenv("TH_ROLE", "worker")
    assert not reminders(root, "push", "worker")


def test_read_and_compact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = setup_map(tmp_path, monkeypatch)
    doc = root / "design/requirements.md"
    doc.parent.mkdir()
    doc.write_text("content")
    st = doc.stat()
    reads = root / ".claude/hooks/state/reads-s.json"
    reads.parent.mkdir(parents=True)
    reads.write_text(
        json.dumps(
            {json.dumps([str(doc), None, None, None]): [st.st_mtime_ns, st.st_size]}
        )
    )
    assert len(reminders(root, "지시서", "s")) == 1
    reads.unlink()
    session_start(str(root), {"source": "compact", "session_id": "s"})
    assert "design/requirements.md: 지시서" in capsys.readouterr().out
    assert len(reminders(root, "지시서", "s")) == 2


def test_hook_json_and_compact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = setup_map(tmp_path, monkeypatch)
    env = os.environ.copy()
    env["TH_HARNESS_SRC"] = str(ROOT / "src")
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Write",
        "tool_input": {"file_path": str(root / "_outputs/x/task.md")},
        "cwd": str(root),
        "session_id": "s",
    }

    def hook() -> str:
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/hooks/th-exec-pipeline.py")],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        ).stdout

    assert (
        "먼저 읽을 문서(지시서): design/requirements.md"
        in json.loads(hook())["hookSpecificOutput"]["additionalContext"]
    )
    assert hook() == ""
    subprocess.run(
        ["bash", str(ROOT / "scripts/journal-hook.sh")],
        input=json.dumps({"source": "compact", "session_id": "s"}),
        text=True,
        capture_output=True,
        env=dict(env, CLAUDE_PROJECT_DIR=str(root)),
        check=True,
    )
    assert "design/requirements.md" in hook()


def test_fallback_worker_and_experiment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = setup_map(tmp_path, monkeypatch)
    (root / "AGENTS.md").rename(root / "CLAUDE.md")
    assert len(parse_map(root)) == 4
    assert "실험" in events("python train.py")
    env = dict(os.environ, TH_ROLE="worker", TH_HARNESS_SRC=str(ROOT / "src"))
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Write",
        "tool_input": {
            "file_path": str(root / "task.md"),
            "content": "kind: experiment\n",
        },
        "cwd": str(root),
        "session_id": "s",
    }
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/hooks/th-exec-pipeline.py")],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    assert result.stdout == ""
    env.pop("TH_ROLE")
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/hooks/th-exec-pipeline.py")],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    assert "policy.md" in result.stdout
