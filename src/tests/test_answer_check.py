import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from team_harness.answer_check import check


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
    ],
)
def test_check(answer: str, blocked: bool) -> None:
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
