import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("launcher", ["th-job-start.sh", "th-launch.sh"])
@pytest.mark.parametrize("mode", ["boundary", "unbounded", "later_argument"])
@pytest.mark.parametrize("hook", ["th-answer-check.py", "th-exec-pipeline.py"])
def test_hooks_respect_real_ancestry(
    tmp_path: Path, launcher: str, mode: str, hook: str
) -> None:
    script = tmp_path / ("ordinary.sh" if mode == "later_argument" else launcher)
    script.write_text(
        "#!/bin/bash\n"
        'if [ "$MODE" = boundary ]; then\n'
        '  bash -c \'export TH_ANCESTRY_BOUNDARY=$$; "$PY" "$HOOK" <<< "$PAYLOAD"; rc=$?; exit $rc\'\n'
        "else\n"
        '  "$PY" "$HOOK" <<< "$PAYLOAD"\n'
        "fi\n"
        "rc=$?; exit $rc\n"
    )
    payload = (
        {"session_id": "s", "last_assistant_message": "결과: 0\n효과 없음"}
        if hook == "th-answer-check.py"
        else {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "python train.py"},
            "tool_use_id": "t",
            "session_id": "s",
            "cwd": str(tmp_path),
        }
    )
    env = os.environ.copy()
    for key in (
        "TH_ROLE",
        "TH_JOB_TASK",
        "TH_WORKER_OUTPUT_DIR",
        "TH_EXEC_ID",
        "TH_ANCESTRY_BOUNDARY",
    ):
        env.pop(key, None)
    env.update(
        HOME=str(tmp_path),
        TH_WATCH_DIR=str(tmp_path / "watch"),
        TH_HARNESS_SRC=str(ROOT / "src"),
        MODE=mode,
        PY=sys.executable,
        HOOK=str(ROOT / "scripts/hooks" / hook),
        PAYLOAD=json.dumps(payload),
    )
    if mode == "later_argument":
        env["TH_ANCESTRY_BOUNDARY"] = str(os.getpid())
    args = ["bash", str(script)]
    if mode == "later_argument":
        args.extend(["ignored", launcher])
    result = subprocess.run(args, env=env, text=True, capture_output=True, check=True)
    if mode == "unbounded":
        assert result.stdout == ""
    else:
        assert json.loads(result.stdout)
