import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from team_harness.doc_triggers import events
from team_harness.doc_triggers import gate
from team_harness.doc_triggers import long_job
from team_harness.doc_triggers import note_reads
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


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("th-job-start.sh out -- bash jobs/run_a.sh", True),
        ("bash /opt/th/scripts/th-job-start.sh out -- bash runner.sh", True),
        ("cd x && nohup python3 server.py > log 2>&1 &", True),
        ("setsid bash anything.sh &", True),
        ("bash -c 'th-job-start.sh out -- bash a.sh'", True),
        ("bash resume.sh", True),
        ("bash resume.sh status", False),
        ("venv/bin/python experiments/plot.py | cut -c1-600", False),
        ("(xdg-open a.jpg >/dev/null 2>&1 &)", False),
        ("grep -n th-job-start.sh AGENTS.md", False),
        ("cat > a.sh <<'E'\nth-job-start.sh out -- bash a.sh\nE", False),
        ("make test 2>&1 | tail -n 3", False),
    ],
)
def test_long_job(tmp_path: Path, command: str, expected: bool) -> None:
    (tmp_path / "resume.sh").write_text("th-job-start.sh out -- bash work.sh\n")
    assert long_job(command, tmp_path) is expected


def test_background_tool_call(tmp_path: Path) -> None:
    assert long_job("python3 work.py", tmp_path, background=True)
    assert not long_job("th-inbox-wait.sh", tmp_path, background=True)
    assert not long_job(
        "until [ -e DONE ]; do sleep 3; done", tmp_path, background=True
    )


def new_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.delenv("TH_ROLE", raising=False)
    monkeypatch.delenv("TH_DOC_GATE", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    root = tmp_path / "new"
    (root / ".claude").mkdir(parents=True)
    (root / ".claude/current_status.md").write_text("goal")
    (root / "AGENTS.md").write_text("rules without a map")
    return root


JOB = "th-job-start.sh out -- bash run_a.sh"


def test_project_without_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = new_project(tmp_path, monkeypatch)
    notices = reminders(root, "실험", "s")
    assert "문서 지도" in notices[0]
    assert [n.split(": ")[1].split(" ")[0] for n in notices[1:]] == [
        ".claude/current_status.md",
        "AGENTS.md",
    ]
    (root / "sub").mkdir()
    refusal = gate(root / "sub", JOB, "s", agent="agy")
    assert refusal and "current_status.md" in refusal and "AGENTS.md" in refusal
    codex = gate(root, JOB, "s", agent="codex")
    assert codex and "AGENTS.md  (" not in codex
    note_reads(root, "cat .claude/current_status.md", "s")
    assert gate(root, JOB, "s", agent="codex") is None
    assert gate(root, JOB, "other", agent="codex")
    session_start(str(root), {"source": "compact", "session_id": "s"})
    assert gate(root, JOB, "s", agent="codex")
    monkeypatch.setenv("TH_ROLE", "worker")
    assert gate(root, JOB, "s") is None


def test_no_documents_never_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = new_project(tmp_path, monkeypatch)
    (root / "AGENTS.md").unlink()
    (root / ".claude/current_status.md").unlink()
    assert gate(root, JOB, "s") is None
    assert not reminders(root, "실험", "s")
    (root / ".git").mkdir()
    assert "문서 지도" in reminders(root, "실험", "s")[0]


@pytest.mark.parametrize("agent", ["claude", "codex", "agy"])
def test_hook_refuses_until_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str
) -> None:
    root = new_project(tmp_path, monkeypatch)
    env = dict(os.environ, TH_HARNESS_SRC=str(ROOT / "src"))

    def hook(command: str) -> str:
        payload = (
            {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "run_command",
                    "id": "t",
                    "args": {"CommandLine": command},
                },
                "conversationId": "s",
                "cwd": str(root),
            }
            if agent == "agy"
            else {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": command},
                "cwd": str(root),
                "session_id": "s",
            }
        )
        return subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/hooks/th-exec-pipeline.py"),
                *([] if agent == "claude" else [f"--{agent}"]),
            ],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        ).stdout

    output = json.loads(hook(JOB))
    decision = output.get("decision") or output["hookSpecificOutput"].get(
        "permissionDecision"
    )
    assert decision == "deny"
    hook("cat .claude/current_status.md AGENTS.md")
    again = hook(JOB)
    assert "deny" not in again and "먼저 읽을 문서" not in again


@pytest.mark.parametrize(
    ("agent", "claude_md", "agents_md", "refused"),
    [
        ("claude", None, "rules", False),
        ("claude", "rules", "rules", False),
        ("claude", "other", "rules", True),
        ("claude", "other\n@AGENTS.md\n", "rules", False),
        ("claude", "read `AGENTS.md` first", "rules", True),
        ("codex", "other", "rules", False),
        ("codex", None, "x" * 32769, True),
        ("agy", None, "rules", True),
    ],
)
def test_only_rules_the_cli_loaded_count_as_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    claude_md: str | None,
    agents_md: str,
    refused: bool,
) -> None:
    root = new_project(tmp_path, monkeypatch)
    (root / "AGENTS.md").write_text(agents_md)
    if claude_md is not None:
        (root / "CLAUDE.md").write_text(claude_md)
    note_reads(root, "cat .claude/current_status.md", "s")
    assert bool(gate(root, JOB, "s", agent=agent)) is refused
    note_reads(root, "cat AGENTS.md", "s")
    assert gate(root, JOB, "s", agent=agent) is None


def test_codex_limit_follows_its_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = new_project(tmp_path, monkeypatch)
    (root / "AGENTS.md").write_text("x" * 40000)
    note_reads(root, "cat .claude/current_status.md", "s")
    assert gate(root, JOB, "s", agent="codex")
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").write_text("project_doc_max_bytes = 131072\n")
    assert gate(root, JOB, "s", agent="codex") is None
