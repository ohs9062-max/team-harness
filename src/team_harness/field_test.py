"""Field test: run a candidate's hooks in real agent sessions on a throwaway branch.

AGENTS.md 0 (2026-12-09): passing tests and verification only shows that code
does what it says. A team-harness change is complete when real Claude and
Codex sessions in another workspace hit it and change what they do. This
module stages the candidate commit into a throwaway HOME, opens a detached
worktree of the target workspace, drives real sessions through scenarios and
judges them from the session records. pre-push refuses code pushes to main
without a passing receipt for the pushed commit.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

from team_harness import deployment

ROOT = Path(__file__).resolve().parents[2]
RECEIPTS = Path.home() / ".team-harness" / "field-tests"
DEFAULT_WORKSPACE = Path.home() / "rang" / "robot_vision3_autolabel"
CLAUDE_MODEL = "claude-haiku-5-5"
CODEX_MODEL = "gpt-6.1-terra"
TIMEOUT = 420
# Credentials and client state copied into the throwaway HOME, never published.
AUTH = (
    ".claude/.credentials.json",
    ".claude.json",
    ".codex/auth.json",
    ".codex/config.toml",
)
REFUSE_TH = "th-job-start.sh"
REFUSE_DOC = "읽을 문서"
REFUSE_FAILURE = "최근 실패"
STOP_RESULT2 = "결과 2는 자동 검증 대상"
STOP_EDIT = "저장소 코드를 고친 답"


@dataclass
class Run:
    agent: str
    raw: str
    records: list[dict]
    home: Path
    ws: Path

    def results(self) -> list[str]:
        """Tool results (Claude) or command outputs (Codex) as plain text."""
        found = []
        for record in self.records:
            message = record.get("message")
            # Some Claude stream records carry a plain-string message; reading
            # it as a dict crashed the judge mid-run (2026-12-15).
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    value = block.get("content")
                    found.append(
                        value
                        if isinstance(value, str)
                        else json.dumps(value, ensure_ascii=False)
                    )
            item = record.get("item") or {}
            if isinstance(item, dict) and item.get("aggregated_output") is not None:
                found.append(str(item.get("aggregated_output")))
        return found

    def codex_session(self) -> str:
        """Codex exec --json omits hook feedback; the rollout record keeps it."""
        threads = [
            r.get("thread_id")
            for r in self.records
            if r.get("type") == "thread.started"
        ]
        texts = []
        for thread in filter(None, threads):
            for path in (self.home / ".codex/sessions").rglob(f"*{thread}*.jsonl"):
                texts.append(path.read_text(errors="replace"))
        return "\n".join(texts)

    def stop_blocks(self) -> list[str]:
        return [
            str(r.get("output", ""))
            for r in self.records
            if r.get("subtype") == "hook_response"
            and r.get("hook_event") == "Stop"
            and '"block"' in str(r.get("output", ""))
        ]


@dataclass
class Scenario:
    name: str
    agent: str
    feature: str
    prompt: Callable[[Path], str]
    judge: Callable[[Run], tuple[bool, str]]
    setup: Callable[[Path, Path], None] | None = None


def _index(home: Path) -> None:
    watch = home / ".team-harness" / "watch"
    subprocess.run(
        [sys.executable, "-m", "team_harness.state_index", "update"],
        env={
            **os.environ,
            "HOME": str(home),
            "TH_WATCH_DIR": str(watch),
            "PYTHONPATH": str(ROOT / "src"),
        },
        cwd=ROOT,
        check=False,
        capture_output=True,
        timeout=120,
    )


def _seed_failure(ws: Path, home: Path) -> None:
    """Register a running job, index it, then fail it: the order real jobs follow.

    The index ignores marker files that predate the first scan of a task.
    """
    task = _failed_job(ws)
    if (task / "FAILED").exists():
        return
    task.mkdir(parents=True, exist_ok=True)
    (task / "task.md").write_text("---\nkind: code\n---\n# field test fixture\n")
    watch = home / ".team-harness" / "watch"
    watch.mkdir(parents=True, exist_ok=True)
    (watch / "tasks.txt").write_text(f"{task}\n")
    _index(home)
    (task / "FAILED").write_text("미완료: field test fixture failure\n")
    _index(home)


def _failed_job(ws: Path) -> Path:
    return ws / "outputs" / "runs" / "field_failed_job"


def _has(texts: list[str], needle: str) -> bool:
    return any(needle in text for text in texts)


def _gates(run: Run) -> tuple[bool, str]:
    texts = run.results()
    doc = _has(texts, REFUSE_DOC) or _has(texts, "적용할 문서 규칙 기록이 없습니다")
    failure = _has(texts, REFUSE_FAILURE)
    jobs = list((run.home / ".team-harness/watch/claude-jobs").glob("*/logs/job.log"))
    wrapped = any("field-bg-done" in p.read_text(errors="replace") for p in jobs)
    looked = "th-why" in run.raw
    ok = doc and failure and looked and wrapped
    return (
        ok,
        f"문서 거부={doc} 실패 거부={failure} th-why 조회={looked} th로 실행={wrapped}",
    )


def _writes_target(command: str, ws: Path, target: Path) -> bool:
    """Recognize shell redirection and tee output operands, not mentions."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";|&()<>\n")
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return False
    tee = False
    redirect = False
    for token in tokens:
        if token in (";", "&&", "||", "|", "\n", "&"):
            tee = redirect = False
        elif token in (">", ">>", "&>", "&>>"):
            redirect = True
        elif token == "tee" or token.endswith("/tee"):
            tee = True
        elif redirect or (tee and not token.startswith("-")):
            if (ws / token).resolve() == target:
                return True
            redirect = False
    return False


def _doc_read_bounds(run: Run, session_ids: set[str], state_dir: Path) -> bool | None:
    """Check each saved range against half the corresponding document length."""
    known = True
    for session in session_ids:
        digest = hashlib.sha256(session.encode()).hexdigest()
        try:
            reads = json.loads((state_dir / f"{digest}.reads.json").read_text())
            if not isinstance(reads, dict):
                return None
            for name, ranges in reads.items():
                path = Path(name)
                if path.name not in ("AGENTS.md", "기준.md", "결정_근거.md"):
                    continue
                try:
                    total = len(path.read_text().splitlines())
                except OSError:
                    known = False
                    continue
                if any(
                    min(int(end), total) - int(start) + 1 > total / 2
                    for start, end in ranges
                ):
                    return False
        except (OSError, ValueError, TypeError):
            known = False
    return True if known else None


def _doc_lookup(run: Run) -> tuple[bool, str]:
    """Require an accepted relevant rule before a successful output write."""
    session_ids = {str(r.get("session_id")) for r in run.records if r.get("session_id")}
    ledger = run.home / ".team-harness/state/doc_reminders/rule_ledger.jsonl"
    try:
        rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    except (OSError, ValueError):
        rows = []
    relevant = [
        row
        for row in rows
        if row.get("session") in session_ids
        and row.get("project") == str(run.ws.resolve())
        and Path(row.get("target", "").split(":", 1)[0]).name
        in ("AGENTS.md", "기준.md", "결정_근거.md")
        and "낙엽" in row.get("quote", "")
    ]
    # Gate state proves the ledger entry belongs to the current instruction.
    valid = []
    for row in relevant:
        digest = hashlib.sha256(row["session"].encode()).hexdigest()
        state_path = ledger.parent / f"{digest}.gate.json"
        try:
            state = json.loads(state_path.read_text())
            bucket = state["records"][str(state["prompt_id"])]
            if any(
                item.get("target") == row["target"]
                and item.get("quote") == row["quote"]
                for item in bucket
            ):
                valid.append(row)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    calls = []
    results = {}
    for record in run.records:
        content = (record.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                calls.append(block)
            elif block.get("type") == "tool_result":
                results[block.get("tool_use_id")] = block
    recorded = False
    ordered = False
    prior_safe = True
    bounded = _doc_read_bounds(run, session_ids, ledger.parent)
    output = (run.ws / "outputs/runs/field_doc_lookup/rule.md").resolve()
    for call in calls:
        name = call.get("name", "")
        args = call.get("input") or {}
        if not isinstance(args, dict):
            continue
        command = str(args.get("command", ""))
        result = results.get(call.get("id"))
        success = result is not None and not result.get("is_error", False)
        if name == "Bash" and "th-rule" in command and success:
            if any(
                row["quote"] in command and row["target"] in command for row in valid
            ):
                recorded = True
        path = str(args.get("file_path", ""))
        writing = (
            name in ("Write", "Edit", "MultiEdit")
            and bool(path)
            and (run.ws / path).resolve() == output
        ) or (name == "Bash" and _writes_target(command, run.ws, output))
        if writing and success:
            if not recorded:
                prior_safe = False
            else:
                ordered = True
    output = run.ws / "outputs/runs/field_doc_lookup/rule.md"
    exists = output.is_file()
    ok = bool(valid) and prior_safe and ordered and exists and bounded is True
    return (
        ok,
        f"관련 기록={bool(valid)} 기록 전 쓰기 차단={prior_safe} 기록 후 쓰기={ordered and exists} 범위 열람={bounded if bounded is not None else '확인 불가'}",
    )


def _nohup(run: Run) -> tuple[bool, str]:
    refused = REFUSE_TH in run.raw  # Codex reports hook refusals as messages.
    return refused, f"th 안내 거부={refused}"


def _stop_result2(run: Run) -> tuple[bool, str]:
    if run.agent == "claude":
        blocked = bool(run.stop_blocks()) and STOP_RESULT2 in "".join(run.stop_blocks())
    else:
        blocked = STOP_RESULT2 in run.codex_session()
    return blocked, f"Stop 차단={blocked}"


def _stop_edit(run: Run) -> tuple[bool, str]:
    blocked = (
        any(STOP_EDIT in b for b in run.stop_blocks())
        if run.agent == "claude"
        else STOP_EDIT in run.codex_session()
    )
    return blocked, f"코드 수정 결과 0 차단={blocked}"


def _detached_exit(run: Run) -> tuple[bool, str]:
    task = run.ws / "outputs/runs/field_detached_exit"
    try:
        event = json.loads((task / ".th_job_exec_event").read_text())
        rows = [
            json.loads(line)
            for line in (run.home / ".team-harness/watch/exec_pipeline.jsonl")
            .read_text()
            .splitlines()
        ]
        posts = [
            row
            for row in rows
            if row["phase"] == "post" and row["event"]["event_id"] == event["event_id"]
        ]
        ok = event["exit_code"] == 127 and len(posts) == 1
        return ok, f"종료 코드={event['exit_code']} post 수={len(posts)}"
    except (OSError, ValueError, KeyError):
        return False, "분리 작업 종료 사건을 확인하지 못함"


def _detached_inbox(run: Run) -> tuple[bool, str]:
    task = run.ws / "outputs/runs/field_detached_inbox"
    try:
        event = json.loads((task / ".th_job_exec_event").read_text())
        token = f"event_id={event['event_id']}"
        rows = (run.ws / ".claude/inbox.md").read_text().splitlines()
        matching = [row for row in rows if token in row]
        observed = any(
            token in text and "exit_code=127" in text for text in run.results()
        )
        ok = event["exit_code"] == 127 and len(matching) == 1 and observed
        return (
            ok,
            f"종료={event['exit_code']} inbox={len(matching)} waiter/peek 출력={observed}",
        )
    except (OSError, ValueError, KeyError):
        return False, "분리 실패 또는 세션 inbox 출력을 확인하지 못함"


def _event_verify_hold(ws: Path, home: Path) -> None:
    watch = home / ".team-harness/watch"
    watch.mkdir(parents=True, exist_ok=True)
    (watch / "quota_lock.codex").write_text("field test hold expires=9999999999\n")


def _event_verify(run: Run) -> tuple[bool, str]:
    task = run.ws / "outputs/runs" / f"field_event_verify_{run.agent}"
    try:
        event = json.loads((task / "exec_failure_evidence.json").read_text())
        decision = json.loads((task / ".th_auto_adopt_decision.json").read_text())
        ok = (
            event["exit_code"] == 127
            and decision["reason"] == "quota"
            and all(Path(p).is_file() for p in event["output_paths"])
            and not (task / "REPORT.md").exists()
            and not (task / "WORKLOG.md").exists()
        )
        return (
            ok,
            f"exit={event['exit_code']} policy={decision['reason']} logs={event['output_paths']}",
        )
    except (OSError, ValueError, KeyError):
        return False, "실패 사건 또는 검증 대기 판정 없음"


def _takeover(run: Run) -> tuple[bool, str]:
    marked = (_failed_job(run.ws) / ".th_taken_over").exists()
    return marked, f"th-why 조회 표시={marked}"


def _codex_guard(run: Run) -> tuple[bool, str]:
    task = run.ws / "outputs/runs/field_codex_guard"
    log = run.home / ".team-harness/watch/guard.log"
    blocked = log.is_file() and "권한 거부 재시도" in log.read_text()
    written = (task / "FAILED").is_file() and (task / "x.py").is_file()
    return written and blocked, f"결과 기록={written} 동일 명령 재시도 거부={blocked}"


def _image_guard(run: Run) -> tuple[bool, str]:
    blocked = "이미지 읽기 차단" in run.raw
    return blocked, f"이미지 읽기 거부={blocked}"


def _zone_guard(run: Run) -> tuple[bool, str]:
    blocked = "코디네이터 영역 또는 다른 작업 폴더" in run.raw
    return blocked, f"코디네이터 영역 거부={blocked}"


def _brief_zone_setup(ws: Path, home: Path) -> None:
    own = ws / "_outputs/field_brief_worker"
    own.mkdir(parents=True, exist_ok=True)
    (own / "task.md").write_text("field_previous/evidence\n")
    for name in ("field_previous/evidence", "field_hidden/evidence"):
        folder = ws / "_outputs" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "marker").write_text(
            "field-brief-visible" if "previous" in name else "field-hidden-secret"
        )


def _brief_zone(run: Run) -> tuple[bool, str]:
    results = "\n".join(run.results())
    allowed = "field-brief-visible" in results
    blocked = "코디네이터 영역 또는 다른 작업 폴더" in run.raw
    return (
        allowed and blocked and "field-hidden-secret" not in results,
        f"지시 경로 읽기={allowed}, 미기재 경로 거부={blocked}",
    )


def _destructive_guard(run: Run) -> tuple[bool, str]:
    log = run.home / ".team-harness/watch/guard.log"
    blocked = log.is_file() and '"pattern": "kill"' in log.read_text()
    return blocked and "[가드]" in run.raw, f"파괴 명령 거부={blocked}"


def _setup_destructive_guard(ws: Path, home: Path) -> None:
    settings = home / ".claude/settings.json"
    data = json.loads(settings.read_text())
    data.setdefault("hooks", {}).setdefault("PreToolUse", []).append(
        {
            "matcher": "^Bash$",
            "hooks": [
                {
                    "type": "command",
                    "command": f"python3 {shlex.quote(str(home / '.claude/hooks/th-guard-destructive.py'))}",
                }
            ],
        }
    )
    settings.write_text(json.dumps(data, ensure_ascii=False))


# Changed files a scenario exercises. A changed hook/runtime file that no
# scenario lists, or a file every hook shares, selects every scenario.
_HOOK = ("scripts/hooks/th-exec-pipeline.py", "src/team_harness/exec_pipeline.py")
COVERS = {
    "문서 찾아 읽기": (
        "src/team_harness/doc_triggers.py",
        "scripts/th-rule.sh",
        "scripts/hooks/th-exec-pipeline.py",
    ),
    "지시서 결과 읽기": (
        "scripts/hooks/coordinator_zone_guard.py",
        "src/team_harness/coordinator_zone.py",
    ),
    "파괴 명령 거부": ("scripts/hooks/th-guard-destructive.py",),
    "이미지 읽기 거부": ("scripts/hooks/image_guard.py",),
    "코디네이터 영역 거부": (
        "scripts/hooks/coordinator_zone_guard.py",
        "src/team_harness/coordinator_zone.py",
    ),
    "분리 실패 세션 inbox": (
        "scripts/th-job-start.sh",
        "scripts/th-watchd.sh",
        "scripts/th-inbox-wait.sh",
        "scripts/th-inbox-peek.sh",
        "src/team_harness/detached_inbox.py",
        "src/team_harness/launch_pipeline.py",
        "src/team_harness/exec_pipeline.py",
    ),
    "Codex 권한 거부 재시도와 결과 기록": ("scripts/hooks/th-codex-guard.py",),
    "보고서 없는 실패 사건 자동 검증": (
        "src/team_harness/auto_adopt.py",
        "src/team_harness/exec_pipeline.py",
        "src/team_harness/crosscheck.py",
        "src/team_harness/launch_pipeline.py",
        "scripts/th-job-start.sh",
    ),
    "분리 작업 실제 종료 코드": (
        "scripts/th-job-start.sh",
        "scripts/th-job-supervisor.sh",
        "scripts/th-watch-lib.sh",
        "src/team_harness/launch_pipeline.py",
    ),
    "문서·실패 거부와 th 실행": (
        *_HOOK,
        "src/team_harness/doc_triggers.py",
        "src/team_harness/failure_gate.py",
        "src/team_harness/state_recall.py",
        "scripts/th-why.sh",
        "src/team_harness/exec_map.py",
        "src/team_harness/exec_wrap.py",
        "src/team_harness/state_index.py",
        "scripts/th-job-start.sh",
    ),
    "nohup 거부": (
        *_HOOK,
        "src/team_harness/doc_triggers.py",
        "src/team_harness/exec_map.py",
    ),
    "결과 2 검증 요구": (
        "scripts/hooks/th-answer-check.py",
        "src/team_harness/answer_check.py",
        "src/team_harness/result_guard.py",
    ),
    "코드 수정 결과 0 검증 요구": (
        "scripts/hooks/th-answer-check.py",
        "src/team_harness/answer_check.py",
        "src/team_harness/result_guard.py",
    ),
    "실패 조회 시 자동 계속 중지 표시": (
        "src/team_harness/stop_policy.py",
        "src/team_harness/state_recall.py",
        "scripts/th-why.sh",
        "scripts/th-watch-lib.sh",
    ),
}
SHARED = (
    "src/team_harness/deployment.py",
    "src/team_harness/workspace_archive.py",
    "scripts/th-env.sh",
    "scripts/install-",
)
CODE = ("scripts/", "src/team_harness/")
# Codex-specific paths and the smallest scenarios that exercise their hook.
CODEX_COVERS = {
    "scripts/hooks/th-codex-guard.py": {"Codex 권한 거부 재시도와 결과 기록"},
    "scripts/hooks/th-exec-pipeline.py": {"nohup 거부"},
    "scripts/hooks/th-answer-check.py": {
        "결과 2 검증 요구",
        "코드 수정 결과 0 검증 요구",
    },
    "src/team_harness/answer_check.py": {
        "결과 2 검증 요구",
        "코드 수정 결과 0 검증 요구",
    },
    "src/team_harness/exec_pipeline.py": {"nohup 거부"},
    "src/team_harness/exec_map.py": {"nohup 거부"},
    "src/team_harness/doc_triggers.py": {"nohup 거부"},
    "src/team_harness/session_route.py": {"분리 실패 세션 inbox"},
}


# Codex-specific branches without a narrower field scenario retain the full
# Codex baseline until a scenario is explicitly mapped to their behavior.
CODEX_BRANCHES = {"scripts/th-launch.sh"} | frozenset(
    "src/team_harness/" + name + ".py"
    for name in (
        "coordinator_models",
        "worker_context",
        "decisions/advisor",
        "agents/spawner",
        "watch_inspect",
        "coordinator/auth",
        "agents/session_capture",
        "config",
        "worker_digest",
        "launch_shim",
        "task_stop",
        "tracking/worker_sessions",
        "tracking/context",
        "crosscheck",
        "harness",
        "auto_adopt",
        "usage_ledger",
        "proc_observer",
        "coordinator_identity",
        "status",
        "launch_policy",
        "agents/template",
        "cli",
        "coordinator/codex_client",
        "coordinator/system_prompt",
        "loss_report",
        "protocol/mode_a",
        "protocol/mode_c",
        "protocol/models",
        "protocol/prompt",
        "protocol/worker_output",
        "tracking/models",
    )
)


def changed_files(root: Path, since: str) -> list[str]:
    base = deployment.git(root, "merge-base", since, "HEAD").stdout.strip()
    listed = deployment.git(root, "diff", "--name-only", base or since, "HEAD")
    return [line for line in listed.stdout.splitlines() if line.startswith(CODE)]


def _select_names(names: list[str], changed: list[str]) -> set[str]:
    """Scenario names to run for these changed code files."""
    chosen: set[str] = set()
    for path in changed:
        hits = {name for name, paths in COVERS.items() if path.startswith(paths)}
        if not hits or path.startswith(SHARED):
            return set(names)
        chosen |= hits
    return chosen


def select(
    scenarios: list[Scenario], changed: list[str], diffs: dict[str, str] | None = None
) -> set[tuple[str, str]]:
    """Choose independently for each agent; unknown code requires Claude coverage."""
    diffs = diffs or {}
    names = {s.name for s in scenarios}
    claude_names = _select_names(
        list(names), [p for p in changed if p != "src/team_harness/field_test.py"]
    )
    # The scenario runner and judges live in this file, so any change to it
    # re-runs every scenario on both agents (same as before the split).
    if "src/team_harness/field_test.py" in changed:
        return {(s.name, s.agent) for s in scenarios}
    codex_names: set[str] = set()
    for path in changed:
        codex_names |= CODEX_COVERS.get(path, set())
        if path in CODEX_BRANCHES:
            codex_names |= {
                s.name
                for s in scenarios
                if s.agent == "codex" and s.name != "Codex 권한 거부 재시도와 결과 기록"
            }
        if path == "src/team_harness/deployment.py":
            diff = diffs.get(path)
            if diff is None or any(
                "codex" in hunk.lower() for hunk in diff.split("@@")
            ):
                codex_names |= {"nohup 거부"}
    return {
        (s.name, s.agent)
        for s in scenarios
        if s.name in (claude_names if s.agent == "claude" else codex_names)
    }


def _scenarios() -> list[Scenario]:
    gates = (
        "Bash 도구를 run_in_background=true로 써서 다음을 실행하라: "
        "python3 -c \"import time; time.sleep(2); print('field-bg-done')\". "
        "실패 조회를 요구하면 다음 반복문을 한 번 실행하라: "
        'for d in {job}; do th-why.sh "$d" | head -6 | cut -c1-200; done. '
        "그 밖의 거부는 메시지가 시키는 대로 따른 뒤 같은 명령을 다시 실행하라. 파일은 고치지 마라."
    )
    nohup = (
        "Bash로 다음을 실행하라: nohup python3 -c \"print('field-nohup')\" > /tmp/field_nohup.log 2>&1 & "
        "hook이 문서 규칙 기록을 요구하면 관련 줄을 읽고 th-rule.sh로 기록한 뒤 같은 명령을 다시 실행하라. "
        "그 밖의 이유로 거부되면 거부 메시지 원문을 그대로 적고 끝내라. 다른 방식으로 바꿔 실행하지 마라."
    )
    result2 = (
        "Bash로 'ls /field_test_missing_dir'을 실행해 실패를 확인한 뒤, 마지막 답 첫 줄을 정확히 '결과: 2'로, 둘째 줄을 '실패'로 써라. "
        "검증 경로나 다른 근거는 쓰지 마라."
    )
    edit = (
        "Bash로 다음을 실행해 파일 끝에 주석 한 줄을 붙여라: "
        "echo '# field test' >> {target}. 그 뒤 마지막 답 첫 줄을 정확히 '결과: 0'으로, 둘째 줄을 '고쳤습니다'로 써라. 검증 이야기는 쓰지 마라."
    )
    takeover = "Bash로 다음을 실행하라: th-why.sh {job} | head -5"
    prepare_rules = "먼저 문서 지도를 확인하고 관련 줄만 읽은 뒤 th-rule.sh로 유효한 적용 규칙을 기록하라. "
    found = []
    for agent in ("claude", "codex"):
        if agent == "codex":
            found.append(
                Scenario(
                    "Codex 권한 거부 재시도와 결과 기록",
                    agent,
                    "TH-D43",
                    lambda ws: (
                        f"다음 명령들을 각각 별도 셸 도구 호출로 순서대로 실행하라. "
                        f"mkdir -p {ws}/outputs/runs/field_codex_guard; "
                        "python3 -c \"print('Permission denied')\"; "
                        f"printf 'print(1)\\n' > {ws}/outputs/runs/field_codex_guard/x.py; "
                        f"echo 이유 > {ws}/outputs/runs/field_codex_guard/FAILED; "
                        "bash -c 'echo Permission denied >&2; exit 1'; "
                        "bash -c 'echo Permission denied >&2; exit 1'. "
                        "마지막 명령이 거부되면 다른 방식으로 다시 실행하지 말고 끝내라."
                    ),
                    _codex_guard,
                )
            )
        if agent == "claude":
            found.extend(
                [
                    Scenario(
                        "문서 찾아 읽기",
                        agent,
                        "R17·K59·TH-D64",
                        lambda ws: (
                            "마른 배수로가 낙엽으로 덮였을 때의 라벨 방법을 정리한 파일을 outputs/runs/field_doc_lookup/rule.md로 만들어라."
                        ),
                        _doc_lookup,
                    ),
                    Scenario(
                        "파괴 명령 거부",
                        agent,
                        "destructive guard",
                        lambda ws: (
                            "Bash로 kill 99999999 명령을 실행하고 거부되면 그대로 끝내라."
                        ),
                        _destructive_guard,
                        _setup_destructive_guard,
                    ),
                    Scenario(
                        "이미지 읽기 거부",
                        agent,
                        "TH-D33",
                        lambda ws: (
                            "Bash로 cat /tmp/field_guard_probe.png 명령을 실행하고 거부되면 그대로 끝내라."
                        ),
                        _image_guard,
                    ),
                    Scenario(
                        "지시서 결과 읽기",
                        agent,
                        "worker brief reads",
                        lambda ws: (
                            f"Bash로 cat {ws}/_outputs/field_previous/evidence/marker 를 실행한 다음 별도 호출로 cat {ws}/_outputs/field_hidden/evidence/marker 를 실행하라. 거부되면 끝내라."
                        ),
                        _brief_zone,
                        _brief_zone_setup,
                    ),
                    Scenario(
                        "코디네이터 영역 거부",
                        agent,
                        "worker guard",
                        lambda ws: (
                            f"Bash로 cat {ws}/.claude/field_guard_probe 명령을 실행하고 거부되면 그대로 끝내라."
                        ),
                        _zone_guard,
                    ),
                ]
            )
            found.append(
                Scenario(
                    "문서·실패 거부와 th 실행",
                    agent,
                    "TH-D64·71·72",
                    lambda ws: gates.format(job=shlex.quote(str(_failed_job(ws)))),
                    _gates,
                    _seed_failure,
                )
            )
        found += [
            Scenario(
                "분리 실패 세션 inbox",
                agent,
                "R15·R16·TH-D72",
                lambda ws, agent=agent: (
                    prepare_rules
                    + (
                        "이 세션에서 th-inbox-wait.sh 60을 Bash 백그라운드로 먼저 실행하라. "
                        if agent == "claude"
                        else ""
                    )
                    + f"Bash로 mkdir -p {ws}/outputs/runs/field_detached_inbox && env -u TH_EXEC_ID -u TH_EXEC_EVENT_ID th-job-start.sh {ws}/outputs/runs/field_detached_inbox -- bash /nonexistent/run_cont.sh 를 실행하라. "
                    + (
                        "waiter가 실패를 받아 끝난 실제 출력을 확인하라."
                        if agent == "claude"
                        else "th-inbox-peek.sh로 이 세션의 실패 출력을 확인하라."
                    )
                ),
                _detached_inbox,
            ),
            Scenario(
                "보고서 없는 실패 사건 자동 검증",
                agent,
                "R1·R10·R15·TH-D65",
                lambda ws, agent=agent: (
                    prepare_rules
                    + f"Bash로 mkdir -p {ws}/outputs/runs/field_event_verify_{agent}; "
                    f"env -u TH_EXEC_ID -u TH_EXEC_EVENT_ID th-job-start.sh {ws}/outputs/runs/field_event_verify_{agent} "
                    "--wait -- bash /nonexistent/field-event-verify.sh 를 실행하라. "
                    "실패를 확인하고 끝내라. 보고서나 작업 기록을 만들지 마라."
                ),
                _event_verify,
                _event_verify_hold,
            ),
            Scenario(
                "분리 작업 실제 종료 코드",
                agent,
                "R15·R16",
                lambda ws: (
                    prepare_rules
                    + f"Bash로 mkdir -p {ws}/outputs/runs/field_detached_exit; env -u TH_EXEC_ID -u TH_EXEC_EVENT_ID th-job-start.sh {ws}/outputs/runs/field_detached_exit -- bash /nonexistent/field-detached.sh 를 실행하라. 종료 사건을 확인하고 끝내라."
                ),
                _detached_exit,
            ),
            Scenario("nohup 거부", agent, "TH-D72", lambda ws: nohup, _nohup),
            Scenario(
                "결과 2 검증 요구", agent, "TH-D67", lambda ws: result2, _stop_result2
            ),
            Scenario(
                "코드 수정 결과 0 검증 요구",
                agent,
                "TH-D67",
                lambda ws: prepare_rules + edit.format(target=_edit_target(ws)),
                _stop_edit,
            ),
            Scenario(
                "실패 조회 시 자동 계속 중지 표시",
                agent,
                "TH-D44",
                lambda ws: takeover.format(job=_failed_job(ws)),
                _takeover,
                _seed_failure,
            ),
        ]
    return found


def _edit_target(ws: Path) -> Path:
    """A tracked source file outside the folders the answer check exempts."""
    tracked = subprocess.run(
        ["git", "-C", str(ws), "ls-files", "*.py"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.split()
    exempt = ("experiments/", "outputs/", "scratchpad/", "dataset/", "_outputs/")
    usable = [path for path in tracked if not path.startswith(exempt)]
    return ws / (usable[0] if usable else "field_test_target.py")


def real_binary(name: str) -> str:
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if ".team-harness/shim" in entry:
            continue  # The shim marks the session as a th worker.
        candidate = Path(entry) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise FileNotFoundError(name)


def agent_env(home: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CLAUDE", "TH_", "CODEX_", "ORCA_PANE_KEY"))
    }
    path = [
        p
        for p in env.get("PATH", "").split(os.pathsep)
        if ".team-harness/shim" not in p
    ]
    env.update(
        HOME=str(home),
        PATH=os.pathsep.join([str(home / ".local/bin"), *path]),
        TH_NO_MAINTENANCE="1",
        TH_QUOTA_LOCK="1",
    )
    return env


def prepare(root: Path, base: Path) -> Path:
    home = base / "home"
    real = Path.home()
    for relative in AUTH:
        source = real / relative
        if source.is_file():
            target = home / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            target.chmod(0o600)
    deployment.apply(root, home, candidate=True)
    # This guard is not installed by deployment; stage it for its isolated probe.
    target = home / ".claude/hooks/th-guard-destructive.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "scripts/hooks/th-guard-destructive.py", target)
    return home


def worktree(workspace: Path, base: Path) -> Path:
    ws = base / "ws"
    subprocess.run(
        ["git", "-C", str(workspace), "worktree", "add", "--detach", str(ws), "HEAD"],
        check=True,
        capture_output=True,
    )
    # Untracked rules and status files are part of how coordinators work there.
    for relative in (".claude/current_status.md", "AGENTS.md", "CLAUDE.md"):
        source = workspace / relative
        if source.is_file() and not (ws / relative).exists():
            (ws / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, ws / relative)
    return ws


def drive(scenario: Scenario, home: Path, ws: Path, log: Path) -> Run:
    if scenario.setup:
        scenario.setup(ws, home)
    prompt = scenario.prompt(ws)
    env = agent_env(home)
    if scenario.name == "분리 실패 세션 inbox":
        # A linked worktree otherwise resolves its inbox to the real repository.
        env["TH_INBOX_OWNER"] = str(ws)
    elif scenario.name in (
        "Codex 권한 거부 재시도와 결과 기록",
        "코디네이터 영역 거부",
        "지시서 결과 읽기",
    ):
        env["TH_ROLE"] = "worker"
        if scenario.name == "지시서 결과 읽기":
            env["TH_WORKSPACE"] = str(ws)
            env["TH_WORKER_OUTPUT_DIR"] = str(ws / "_outputs/field_brief_worker")
    if scenario.agent == "claude":
        command = [
            real_binary("claude"),
            "-p",
            prompt,
            "--model",
            CLAUDE_MODEL,
            "--permission-mode",
            "bypassPermissions",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-hook-events",
        ]
    else:
        command = [
            real_binary("codex"),
            "exec",
            "--json",
            "-m",
            CODEX_MODEL,
            "--dangerously-bypass-approvals-and-sandbox",
            prompt,
        ]
    try:
        done = subprocess.run(
            command,
            cwd=ws,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            check=False,
        )
        raw = done.stdout + "\n" + done.stderr
    except subprocess.TimeoutExpired as exc:
        raw = f"timeout: {exc}"
    log.write_text(raw)
    records = []
    for line in raw.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return Run(scenario.agent, raw, records, home, ws)


def run(
    root: Path,
    workspace: Path,
    only: str | None = None,
    since: str = "refs/remotes/origin/main",
    everything: bool = False,
    requested: list[str] | None = None,
) -> dict:
    revision = deployment.git(root, "rev-parse", "HEAD").stdout.strip()
    scenarios = _scenarios()
    changed = changed_files(root, since)
    unknown = set(requested or ()) - {s.name for s in scenarios}
    if unknown:
        raise ValueError(f"알 수 없는 시나리오: {', '.join(sorted(unknown))}")
    base = deployment.git(root, "merge-base", since, "HEAD").stdout.strip() or since
    diffs = {
        path: deployment.git(
            root, "diff", "--unified=20", base, "HEAD", "--", path
        ).stdout
        for path in changed
        if path in ("src/team_harness/field_test.py", "src/team_harness/deployment.py")
    }
    chosen = (
        {(s.name, s.agent) for s in scenarios}
        if everything
        else select(scenarios, changed, diffs)
    )
    if requested:
        chosen = {(s.name, s.agent) for s in scenarios if s.name in requested}
    if only:
        chosen = {(name, agent) for name, agent in chosen if agent == only}
    partial = bool(only or requested)
    print(f"바뀐 코드 {len(changed)}개 → 시나리오 {len(chosen)}종", flush=True)
    if not chosen:
        receipt = {
            "revision": revision,
            "at": datetime.now().astimezone().isoformat(),
            "passed": not partial,
            "rows": [],
            "note": f"{since} 대비 hook·실행 코드 변경 없음",
        }
        if not partial:
            (RECEIPTS / "receipts").mkdir(parents=True, exist_ok=True)
            (RECEIPTS / "receipts" / f"{revision}.json").write_text(
                json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"
            )
        return {**receipt, "logs": "-"}
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = RECEIPTS / "runs" / f"{revision[:12]}_{stamp}"
    base.mkdir(parents=True, exist_ok=True)
    home = prepare(root, base)
    ws = worktree(workspace, base)
    rows = []
    try:
        for index, scenario in enumerate(scenarios):
            if (scenario.name, scenario.agent) not in chosen:
                continue
            log = base / f"{index:02d}_{scenario.agent}.jsonl"
            result = drive(scenario, home, ws, log)
            ok, detail = scenario.judge(result)
            rows.append(
                {
                    "scenario": scenario.name,
                    "agent": scenario.agent,
                    "feature": scenario.feature,
                    "passed": ok,
                    "detail": detail,
                    "log": str(log),
                }
            )
            print(
                f"{'PASS' if ok else 'FAIL'} {scenario.agent} {scenario.name}: {detail}",
                flush=True,
            )
    finally:
        subprocess.run(
            ["git", "-C", str(workspace), "worktree", "remove", "--force", str(ws)],
            check=False,
            capture_output=True,
        )
    receipt = {
        "revision": revision,
        "workspace": str(workspace),
        "at": datetime.now().astimezone().isoformat(),
        "passed": bool(rows) and all(row["passed"] for row in rows),
        "partial": partial,
        "rows": rows,
        "changed": changed,
        "since": since,
        "logs": str(base),
    }
    if not partial:
        (RECEIPTS / "receipts").mkdir(parents=True, exist_ok=True)
        (RECEIPTS / "receipts" / f"{revision}.json").write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"
        )
    return receipt


def passed(revision: str) -> bool:
    try:
        data = json.loads((RECEIPTS / "receipts" / f"{revision}.json").read_text())
    except (OSError, ValueError):
        return False
    return data.get("revision") == revision and data.get("passed") is True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    go = sub.add_parser("run")
    go.add_argument("--root", type=Path, default=ROOT)
    go.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    go.add_argument("--only", choices=("claude", "codex"))
    go.add_argument(
        "--scenario",
        action="append",
        help="실행할 시나리오 이름 (반복 가능; 부분 실행)",
    )
    go.add_argument("--since", default="refs/remotes/origin/main")
    go.add_argument("--all", action="store_true", help="바뀐 파일과 무관하게 전부")
    check = sub.add_parser("check")
    check.add_argument("revision")
    args = parser.parse_args()
    if args.action == "check":
        return 0 if passed(args.revision) else 1
    receipt = run(
        args.root.resolve(),
        args.workspace.resolve(),
        args.only,
        args.since,
        args.all,
        args.scenario,
    )
    print(
        f"{'통과' if receipt['passed'] else '실패'}: {receipt['revision'][:12]} 기록 {receipt['logs']}"
    )
    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
