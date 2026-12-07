#!/usr/bin/env python3
"""Fail-open Stop adapter for Claude and Codex."""
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, os.environ.get("TH_HARNESS_SRC", str(Path(__file__).resolve().parents[2] / "src")))


def transcript_text(path):
    last = ""
    for line in Path(path).expanduser().read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
            message = entry.get("message", entry.get("payload", {}))
            if entry.get("type") == "user" or message.get("role") == "user":
                last = ""
            if entry.get("type") == "assistant" or message.get("role") == "assistant":
                content = message.get("content", "")
                if isinstance(content, str):
                    last = content
                elif isinstance(content, list):
                    parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") in ("text", "output_text")]
                    if parts:
                        last = "\n".join(parts)
        except (ValueError, AttributeError, TypeError):
            continue
    return last


def ancestor_is_th():
    pid = os.getppid()
    for _ in range(64):
        try:
            names = [Path(x.decode(errors="replace")).name for x in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:2]]
            if any(name in ("th-launch.sh", "th-job-start.sh") for name in names):
                return True
            pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
            if pid <= 1:
                break
        except (OSError, ValueError, IndexError):
            break
    return False


def main():
    from team_harness.answer_check import check

    if os.environ.get("TH_ROLE") == "worker" or any(os.environ.get(k) for k in ("TH_JOB_TASK", "TH_WORKER_OUTPUT_DIR")) or ancestor_is_th():
        return
    payload = json.load(sys.stdin)
    agy = "--agy" in sys.argv
    if payload.get("stop_hook_active") or payload.get("continuationActive"):
        return
    text = payload.get("last_assistant_message")
    if not isinstance(text, str):
        text = transcript_text(payload.get("transcriptPath") if agy else payload["transcript_path"])
    reason = check(text)
    session = payload.get("conversationId") if agy else payload.get("session_id") or payload.get("transcript_path")
    if not reason or not session:
        return
    watch = Path(os.environ.get("TH_WATCH_DIR", str(Path.home() / ".team-harness/watch")))
    state = watch / "answer-check"
    state.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256((str(session) + "\0" + text).encode()).hexdigest()
    try:
        fd = os.open(state / key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return
    os.close(fd)
    return {"decision": "continue" if agy else "block", "reason": reason}


if __name__ == "__main__":
    try:
        result = main()
        if result or "--agy" in sys.argv:
            print(json.dumps(result or {"decision": "allow"}, ensure_ascii=False))
    except Exception:
        if "--agy" in sys.argv:
            print(json.dumps({"decision": "allow"}))
