#!/usr/bin/env python3
"""Claude Bash adapter for the shared execution pipeline."""

from datetime import datetime
from datetime import UTC
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys

sys.path.insert(
    0,
    os.environ.get("TH_HARNESS_SRC", str(Path(__file__).resolve().parents[2] / "src")),
)
from team_harness.doc_triggers import events
from team_harness.doc_triggers import gate
from team_harness.doc_triggers import note_prompt
from team_harness.doc_triggers import note_read_tool
from team_harness.doc_triggers import note_reads
from team_harness.doc_triggers import reminders
from team_harness.doc_triggers import untracked
from team_harness.exec_map import classify
from team_harness.exec_map import split_background
from team_harness.exec_pipeline import ExecEvent
from team_harness.exec_pipeline import run_post
from team_harness.exec_pipeline import run_pre
from team_harness.exec_wrap import execute as execute_shared
from team_harness.exec_wrap import initialize_task
from team_harness.failure_gate import gate as failure_gate
from team_harness.failure_gate import note_lookups
from team_harness.workspace_archive import watch_dir


def state_path(payload):
    key = str(payload.get("session_id", "")) + ":" + str(payload.get("tool_use_id", ""))
    if not payload.get("tool_use_id"):
        raise ValueError("tool_use_id is required")
    return (
        watch_dir()
        / "claude-exec"
        / (hashlib.sha256(key.encode()).hexdigest() + ".json")
    )


def emit_notices(notices, agy=False):
    if notices:
        if agy:
            print(
                json.dumps(
                    {"decision": "allow", "reason": "\n".join(notices)},
                    ensure_ascii=False,
                )
            )
        else:
            print(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "additionalContext": "\n".join(notices),
                        }
                    },
                    ensure_ascii=False,
                )
            )


def deny(reason, agy=False):
    output = (
        {"decision": "deny", "reason": reason}
        if agy
        else {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    )
    print(json.dumps(output, ensure_ascii=False))


USE_TH = (
    "nohup·setsid·&로 떼어 낸 작업은 th가 완료와 실패를 알 수 없어 시작하지 않았습니다. "
    "nohup·setsid·&를 빼고 작업 폴더를 정해 아래처럼 다시 실행하세요. "
    "로그, 종료 확인, 완료 알림은 th가 맡습니다.\n"
    "mkdir -p <작업폴더 절대경로> && th-job-start.sh <작업폴더 절대경로> -- <명령>"
)

# Auto mode cancels the other calls of a response when a hook rewrites one.
USE_TH_WAIT = (
    "백그라운드 작업은 th를 거쳐야 실패와 완료가 기록됩니다. 같은 백그라운드 호출에서 "
    "명령만 아래처럼 바꿔 다시 실행하세요. 출력과 종료 코드는 그대로 전달됩니다.\n"
    "mkdir -p <작업폴더 절대경로> && th-job-start.sh <작업폴더 절대경로> --wait -- <명령>"
)


WAITER_WARNING = re.compile(r"\[th-launch\] 경고: (.+?) 코디네이터 inbox 대기 없음")


def waiter_nudge(payload):
    """th-launch already detects a coordinator without an inbox waiter; act on it."""
    command = payload.get("tool_input", {}).get("command", "")
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    at_start = True
    for token in tokens:
        if token and all(char in ";&|()" for char in token):
            at_start = True
        elif at_start and (
            token in ("env", "command", "exec", "bash", "sh")
            or re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", token)
        ):
            continue
        elif at_start:
            if Path(token).name in ("th-launch", "th-launch.sh"):
                break
            at_start = False
    else:
        return None
    response = json.dumps(payload.get("tool_response", ""), ensure_ascii=False)
    match = WAITER_WARNING.search(response)
    if not match:
        return None
    return (
        "th-launch가 이 세션의 inbox 대기를 찾지 못했습니다. 이대로면 워커 완료·실패 사건이 "
        "다음 사용자 메시지 전까지 전달되지 않습니다. 지금 아래 명령을 run_in_background로 "
        f"한 번 실행하세요.\ncd {shlex.quote(match.group(1))} && th-inbox-wait.sh"
    )


def main(payload, codex=False, agy=False):
    from team_harness.proc_observer import has_ancestor_command

    if agy:
        call = payload.get("toolCall", {})
        payload = {
            "hook_event_name": payload.get("hookEventName"),
            "tool_name": "Bash" if call.get("name") == "run_command" else "",
            "tool_input": {"command": call.get("args", {}).get("CommandLine", "")},
            "tool_use_id": call.get("id"),
            "session_id": payload.get("conversationId", ""),
            "cwd": payload.get("cwd", os.getcwd()),
            "tool_response": payload.get("error", ""),
        }
    event_name = payload.get("hook_event_name")
    if os.environ.get("TH_ROLE") == "worker" or has_ancestor_command(
        ("th-launch.sh", "th-job-start.sh"), max_args=2
    ):
        return
    session = str(payload.get("session_id") or "")
    cwd = payload.get("cwd") or os.getcwd()
    if event_name == "UserPromptSubmit":
        note_prompt(session, payload.get("prompt", ""))
        return
    tool = payload.get("tool_name")
    if event_name == "PreToolUse" and tool == "Read":
        note_read_tool(cwd, payload.get("tool_input", {}), session)
        return
    notices = []
    loose = None
    if event_name == "PreToolUse" and tool in ("Bash", "Write", "Edit"):
        inputs = payload.get("tool_input", {})
        command = inputs.get("command", "")
        path = inputs.get("file_path") if tool in ("Write", "Edit") else None
        background = bool(inputs.get("run_in_background"))
        refusal = gate(
            cwd,
            command,
            session,
            agent="agy" if agy else "codex" if codex else "claude",
            background=background,
            tool=tool,
            path=path,
            content=inputs.get("content", "") + "\n" + inputs.get("new_string", ""),
        )
        if refusal:
            deny(refusal, agy)
            return
        if tool == "Bash":
            refusal = None
            if os.environ.get("TH_INTERCEPT") != "0":
                loose = untracked(command, cwd, background=background)
            body, trailing = split_background(command)
            if (
                loose == "detached"
                and trailing
                and classify(command)
                and not untracked(body, cwd)
            ):
                loose = None  # `python train.py &` is wrapped whole below.
            if not refusal and loose == "detached":
                refusal = USE_TH
            if not refusal and loose and payload.get("permission_mode") == "auto":
                refusal = USE_TH_WAIT
            if not refusal:
                refusal = failure_gate(cwd, command, session, background=background)
            if refusal:
                deny(refusal, agy)
                return
            note_reads(cwd, command, session)
            note_lookups(cwd, command, session)
        triggered = events(command, path, cwd, background=background)
        if (
            path
            and Path(path).name == "task.md"
            and re.search(
                r"(?m)^\s*kind\s*:\s*experiment\s*$",
                inputs.get("content", "") + "\n" + inputs.get("new_string", ""),
            )
        ):
            triggered.append("실험")
        for trigger in triggered:
            notices.extend(
                reminders(
                    payload.get("cwd", os.getcwd()),
                    trigger,
                    session,
                    path,
                    command=command,
                    tool=tool,
                    background=background,
                )
            )
        if tool != "Bash" or not (classify(command) or loose):
            if (
                tool == "Bash"
                and session
                and re.search(
                    r"(?:^|[/\s;&|])th-(?:job-start|inbox-wait|inbox-peek)\.sh(?:\s|$)",
                    command,
                )
            ):
                from team_harness.session_route import valid_route_key

                if valid_route_key(session):
                    routed = (
                        'if [ -z "${TH_SESSION_KEY:-}" ]; then export TH_SESSION_KEY='
                        + shlex.quote(session)
                        + "; fi; "
                        + command
                    )
                    if agy:
                        print(
                            json.dumps(
                                {
                                    "decision": "allow",
                                    "overwrite": {"CommandLine": routed},
                                }
                            )
                        )
                    else:
                        result = {
                            "hookEventName": event_name,
                            "updatedInput": dict(inputs, command=routed),
                        }
                        if notices:
                            result["additionalContext"] = "\n".join(notices)
                        print(
                            json.dumps(
                                {"hookSpecificOutput": result}, ensure_ascii=False
                            )
                        )
                    return
            emit_notices(notices, agy)
            return
    if tool != "Bash":
        return
    if event_name == "PreToolUse":
        kind = classify(command) or loose
        event = ExecEvent(
            tool="agy" if agy else "bash" if loose else shlex.split(command)[0],
            role=os.environ.get("TH_ROLE", ""),
            session=payload.get("session_id", ""),
            cwd=payload.get("cwd", os.getcwd()),
            argv=["bash", "-c", command] if loose else shlex.split(command),
            route="agy_hook" if agy else "claude_hook",
            context={"kind": kind},
        )
        if os.environ.get("TH_EXEC_WRAP") == "0":
            event.route = "agy_hook_disabled" if agy else "claude_hook_disabled"
            run_pre(event)
            emit_notices(notices, agy)
            return
        state = state_path(payload)
        event.task = str(watch_dir() / "claude-jobs" / event.event_id)
        results = run_pre(event)
        blocked = next((r for r in results if r.block), None)
        if blocked:
            if agy:
                print(json.dumps({"decision": "deny", "reason": blocked.message}))
                return
            print(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": event_name,
                            "permissionDecision": "deny",
                            "permissionDecisionReason": blocked.message,
                        }
                    }
                )
            )
            return
        mode = payload.get("permission_mode")
        if codex and mode not in ("default", "bypassPermissions"):
            emit_notices(notices, agy)
            return
        task = Path(event.task)
        reissue = codex and mode == "default"
        if not reissue:
            state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(state, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(event.to_json())
        runner = Path(__file__).resolve()
        # Installed hook uses the source runner so paths remain stable after deployment.
        source = Path(
            os.environ.get("TH_HARNESS_SRC", str(runner.parents[2] / "src"))
        ).parent
        runner = source / "scripts/hooks/th-exec-pipeline.py"
        body, background = split_background(command)
        prefix = "env " if agy else ""
        new_command = f"{prefix}TH_EXEC_ID={event.event_id} " + shlex.join(
            [
                sys.executable,
                str(runner),
                "--execute",
                str(task),
                body,
                event.owner,
                event.session,
            ]
            + ([event.to_json()] if reissue else [])
        )
        if background:
            new_command += " &"
        if reissue:
            print(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": event_name,
                            "permissionDecision": "deny",
                            "permissionDecisionReason": "This command must run through th. Reissue exactly this command: "
                            + new_command,
                        }
                    },
                    ensure_ascii=False,
                )
            )
            return
        if agy:
            print(
                json.dumps(
                    {
                        "decision": "allow",
                        "overwrite": {"CommandLine": new_command},
                        **({"reason": "\n".join(notices)} if notices else {}),
                    },
                    ensure_ascii=False,
                )
            )
            return
        output = {
            "hookEventName": event_name,
            "updatedInput": dict(payload["tool_input"], command=new_command),
        }
        if codex:
            output["permissionDecision"] = "allow"
        warnings = (
            notices
            + event.warnings
            + [r.message for r in results if r.code and r.message]
        )
        if warnings:
            output["additionalContext"] = "\n".join(warnings)
        print(json.dumps({"hookSpecificOutput": output}, ensure_ascii=False))
    elif event_name in ("PostToolUse", "PostToolUseFailure"):
        # Close the wrapped job first: a nudge must never skip its ledger.
        messages = post_tool(payload, codex, agy, event_name)
        nudge = None if agy else waiter_nudge(payload)
        if nudge:
            reason = "\n".join([nudge, *messages])
            print(
                json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False)
            )
        elif messages:
            print(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PostToolUse" if codex else event_name,
                            "additionalContext": "\n".join(messages),
                        }
                    },
                    ensure_ascii=False,
                )
            )


def post_tool(payload, codex, agy, event_name):
    """Close a wrapped job's event; return failure-recall messages."""
    state = state_path(payload)
    if codex and not state.exists():
        try:
            parts = shlex.split(payload.get("tool_input", {}).get("command", ""))
            index = parts.index("--execute")
            runner = Path(parts[index - 1])
            task = Path(parts[index + 1]).resolve()
            if (
                runner.name == "th-exec-pipeline.py"
                and task.parent == (watch_dir() / "claude-jobs").resolve()
            ):
                state = task / ".th_exec_event.json"
        except (ValueError, IndexError):
            return []
    try:
        state_file = state.open()
    except FileNotFoundError:
        if agy:
            print("{}")
        return []
    with state_file:
        fcntl.flock(state_file, fcntl.LOCK_EX)
        if not state.exists():
            if agy:
                print("{}")
            return []
        event = ExecEvent(**json.load(state_file))
        task = Path(event.task)
        try:
            event.exit_code = int((task / "exit_code").read_text().strip())
        except (OSError, ValueError):
            event.exit_code = None
        event.ended_at = datetime.now(UTC).isoformat()
        event.message = str(payload.get("tool_response", payload.get("error", "")))[
            :4096
        ]
        event.output_paths = [str(task / "logs/job.log")]
        results = run_post(event)
        state.unlink()
    if agy:
        print("{}")
        return []
    return [
        r.message for r in (results or []) if r.name == "failure_recall" and r.message
    ]


def execute(task, command, owner=None, session=None, event_json=None):
    if owner is not None and session is not None:
        try:
            initialize_task(Path(task), owner, session)
            if event_json is not None:
                (Path(task) / ".th_exec_event.json").write_text(event_json)
        except OSError:
            # execute_shared handles preparation failure by running directly.
            pass
    return execute_shared(
        task, ["bash", "-c", command], Path(__file__).resolve().parents[2]
    )


if __name__ == "__main__":
    if len(sys.argv) in (4, 6, 7) and sys.argv[1] == "--execute":
        sys.exit(execute(*sys.argv[2:]))
    try:
        main(
            json.load(sys.stdin),
            codex="--codex" in sys.argv[1:],
            agy="--agy" in sys.argv[1:],
        )
    except Exception as exc:
        print(
            json.dumps(
                {
                    "systemMessage": f"th execution hook fail-open: {type(exc).__name__}: {exc}"
                }
            )
        )
