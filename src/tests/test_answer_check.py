import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from team_harness.answer_check import check
from team_harness.answer_check import facts_of
from team_harness.result_guard import result_code


@pytest.mark.parametrize(
    ("answer", "blocked"),
    [
        ("결과: 0\n효과 없음", True),
        ("결과: 0\n효과 없음\n| 입력 | 전 | 후 |\n|---|---|---|\n| x | 1 | 1 |", False),
        ("결과: 0\nno effect\n| before | after |\n| --- | --- |", False),
        ("결과: 2\n실패", True),
        ("결과: 2\nscripts/th-adopt.sh", False),
        ("일반 대화\n효과 없음", False),
        ("결과: 1\n효과 없음", False),
        ('결과: 0\n"효과 없음" 및 “원인 아님”', False),
        ("결과: 0\n`효과 없음`\n> 원인 아님", False),
        ("결과: 0\n```text\n효과 없음\n```", False),
        ("결과: 0\n~~~\nno effect\n~~~", False),
        ("결과: 0\n'효과 없음'", True),
        ('결과: 0\n"설명" 효과 없음', True),
        ('결과: 2\n"VERDICT"', False),
    ],
)
def test_check(answer: str, blocked: bool) -> None:
    assert bool(check(answer)) is blocked


def _line(entry: dict) -> str:
    return json.dumps(entry, ensure_ascii=False)


def test_turn_facts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    user = _line({"type": "user", "message": {"content": "고쳐"}})
    note = _line({"type": "user", "message": {"content": "<task-notification>x"}})

    def tool(name: str, given: dict) -> str:
        block = {"type": "tool_use", "name": name, "input": given}
        return _line(
            {"type": "assistant", "cwd": str(repo), "message": {"content": [block]}}
        )

    for name in ("tools/a.py", "tools/b.sh", "src/c.py", "x.py", "d.py"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("")
    edit = tool("Edit", {"file_path": str(repo / "tools/a.py")})
    shell = tool("Bash", {"command": "cat > tools/b.sh <<X\nX\nsed -i s/a/b/ src/c.py"})
    scratch = tool(
        "Bash", {"command": f"cat > {repo}/experiments/x/d.py; echo > $D/e.py"}
    )
    facts = facts_of([edit, user, edit, note, shell, scratch])
    assert facts["edited"] == [
        str(repo / p) for p in ("tools/a.py", "tools/b.sh", "src/c.py")
    ]
    assert facts["tools"] == 3 and not facts["adopted"]
    assert facts_of([edit, user])["tools"] == 0 and facts_of([edit, user])["seen"]
    assert not facts_of([user])["seen"]
    codex = _line(
        {
            "type": "response_item",
            "cwd": str(repo),
            "payload": {
                "type": "custom_tool_call",
                "name": "exec",
                "input": "apply_patch('*** Update File: " + str(repo / "x.py") + "')",
            },
        }
    )
    assert facts_of([codex])["edited"] == [str(repo / "x.py")]
    adopt = tool("Bash", {"command": "th-adopt.sh /w 'claim'"})
    assert facts_of([edit, adopt])["adopted"]
    moved = tool("Bash", {"command": "cd /elsewhere; cat > d.py; cat > gone.py"})
    assert facts_of([moved])["edited"] == []
    back = tool("Bash", {"command": f"cd $S; cat > d.py; cd {repo} && cat > d.py"})
    assert facts_of([back])["edited"] == [str(repo / "d.py")]
    quoted = tool(
        "Bash", {"command": f'cd {repo}; sed -i "3s|a|b|; 4s|c|d|" tools/a.py'}
    )
    assert facts_of([quoted])["edited"] == [str(repo / "tools/a.py")]
    missing = tool("Edit", {"file_path": str(repo / "gone.py")})
    assert facts_of([missing])["edited"] == []
    outside = tool("Edit", {"file_path": str(tmp_path / "loose.py")})
    assert facts_of([outside])["edited"] == []


def test_turn_aware_check() -> None:
    edited = {"tools": 2, "edited": ["/r/tools/a.py"], "adopted": False, "seen": True}
    assert "검증" in (check("결과: 0\n고쳤습니다", edited) or "")
    assert check("결과: 1\n고쳤고 검증 대기", edited) is None
    assert check("결과: 0\n검증 PASS", edited) is None
    assert check("결과: 0\n고쳤습니다", {**edited, "adopted": True}) is None
    assert check("결과: 0\n고쳤습니다", {**edited, "edited": []}) is None
    talk = {"tools": 0, "edited": [], "adopted": False, "seen": True}
    assert check("결과: 2\n실패", {**talk, "seen": False}) is not None
    assert check("결과: 2\n권하지 않습니다", talk) is None
    assert check("결과: 2\n실패", {**talk, "tools": 1}) is not None
    assert check("결과: 2\n실패") is not None


@pytest.mark.parametrize(
    ("answer", "blocked"),
    [
        ("결과: 0\n효과가 없을 가능성이 큽니다", False),
        ("결과: 0\n효과가 없는 캐시", False),
        ("결과: 0\n효과가 없는 것으로 확인", True),
        ("결과: 0\n효과가 없습니다", True),
        ("결과: 0\n효과가 없었습니다", True),
    ],
)
def test_negative_wording(answer: str, blocked: bool) -> None:
    assert bool(check(answer)) is blocked


def test_stop_adapters(tmp_path: Path) -> None:
    hook = Path(__file__).resolve().parents[2] / "scripts/hooks/th-answer-check.py"
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "text", "text": "결과: 0\n효과 없음"}]
                },
            }
        )
    )
    env = dict(os.environ, HOME=str(tmp_path), TH_WATCH_DIR=str(tmp_path / "watch"))
    for key in ("TH_ROLE", "TH_JOB_TASK", "TH_WORKER_OUTPUT_DIR", "TH_HARNESS_SRC"):
        env.pop(key, None)

    def run(
        payload: dict, *args: str, extra: dict[str, str] | None = None
    ) -> dict | None:
        result = subprocess.run(
            [sys.executable, str(hook), *args],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env={**env, **(extra or {})},
            check=True,
        )
        return json.loads(result.stdout) if result.stdout else None

    claude = {"session_id": "claude", "transcript_path": str(transcript)}
    assert run({**claude, "stop_hook_active": True}) is None
    assert run(claude, extra={"TH_ROLE": "worker"}) is None
    assert run(claude, extra={"TH_JOB_TASK": "task"}) is None
    assert run(claude)["decision"] == "block"
    assert run(claude) is None
    codex = {"session_id": "codex", "last_assistant_message": "결과: 2\n실패"}
    assert run(codex, "--codex")["decision"] == "block"
    assert run(codex, "--codex") is None
    assert (
        run({"session_id": "fallback", "transcript_path": str(transcript)}, "--codex")[
            "decision"
        ]
        == "block"
    )

    agy = {"conversationId": "agy", "transcriptPath": str(transcript)}
    assert run(agy, "--agy")["decision"] == "continue"
    assert run(agy, "--agy")["decision"] == "allow"
    assert run({**agy, "continuationActive": True}, "--agy")["decision"] == "allow"


@pytest.mark.parametrize("args", [(), ("--codex",), ("--agy",)])
def test_current_answer_and_transcript_boundary(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    hook = Path(__file__).resolve().parents[2] / "scripts/hooks/th-answer-check.py"
    transcript = tmp_path / "transcript.jsonl"
    env = dict(
        os.environ, HOME=str(tmp_path), TH_HARNESS_SRC=str(hook.parents[2] / "src")
    )
    for key in ("TH_ROLE", "TH_JOB_TASK", "TH_WORKER_OUTPUT_DIR", "TH_EXEC_ID"):
        env.pop(key, None)
    count = 0

    def run(entries: list[dict], **payload: str) -> dict | None:
        nonlocal count
        count += 1
        transcript.write_text("\n".join(json.dumps(entry) for entry in entries))
        result = subprocess.run(
            [sys.executable, str(hook), *args],
            input=json.dumps(
                {
                    "session_id": "s",
                    "conversationId": "s",
                    "transcript_path": str(transcript),
                    "transcriptPath": str(transcript),
                    **payload,
                }
            ),
            text=True,
            capture_output=True,
            check=True,
            env={**env, "TH_WATCH_DIR": str(tmp_path / f"watch{count}")},
        )
        return json.loads(result.stdout) if result.stdout else None

    old = {"type": "assistant", "message": {"content": "결과: 0\n효과 없음"}}
    for user in (
        {"type": "user", "message": {"content": "질문"}},
        {"payload": {"role": "user", "content": "질문"}},
    ):
        for answer in ("결과: 1", ""):
            result = run([old, user], last_assistant_message=answer)
            assert result is None or result["decision"] == "allow"
        result = run([old, user])
        assert result is None or result["decision"] == "allow"
        result = run(
            [old, user, {"payload": {"role": "assistant", "content": "결과: 2\n실패"}}]
        )
        assert result and result["decision"] in ("block", "continue")


@pytest.mark.parametrize("code", [0, 1, 2])
@pytest.mark.parametrize(
    "line",
    [
        "결과: {code}",
        "결과: {code} (설명)",
        "결과: {code} — 설명",
        "결과: {code}, 설명",
        "결과: {code}.",
        "결과:{code}",
        "**결과: {code}**",
        "**결과:** {code}",
        "## 결과: {code}",
    ],
)
def test_answer_result_forms(code: int, line: str) -> None:
    answer = "\n  \n" + line.format(code=code) + "\n효과 없음"
    assert bool(check(answer)) is (code != 1)


@pytest.mark.parametrize(
    "line",
    [
        "결과: 2건 처리",
        "결과: 0.5 향상",
        "결과: 0/1/2",
        "결과: 0~2",
        "결과: 10",
        "일반 대화\n결과: 0",
        "일반 대화",
    ],
)
def test_non_result_forms(line: str) -> None:
    assert check(line + "\n효과 없음") is None


def test_report_result_format_remains_strict() -> None:
    assert result_code("결과: 0 (설명)") == 1


def test_codex_code_mode_multiline_edit(tmp_path: Path) -> None:
    """Codex code mode sends commands as JS string literals with escaped newlines.

    2026-12-09 field test: `echo … >> src/x.py\nif …` hid the edit, so a
    `결과: 0` after a code change passed the check.
    """
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    target = repo / "src" / "a.py"
    target.write_text("x\n")
    command = f"echo '# t' >> {target}\nif [ \"$X\" != y ]; then echo hi; fi"
    call = "const r = await tools.exec_command({cmd:" + json.dumps(command) + "});"
    line = json.dumps(
        {
            "type": "response_item",
            "payload": {"type": "custom_tool_call", "name": "exec", "input": call},
        }
    )
    facts = facts_of([line])
    assert facts["edited"] == [str(target)]
    assert check("결과: 0\n고쳤습니다", facts)
