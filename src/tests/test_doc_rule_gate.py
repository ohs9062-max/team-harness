"""Subprocess integration tests for the coordinator document-map rule gate."""

from __future__ import annotations

from collections.abc import Iterator
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

ROOT = Path(__file__).resolve().parents[2]
EXEC_HOOK = ROOT / "scripts/hooks/th-exec-pipeline.py"
CODEX_GUARD = ROOT / "scripts/hooks/th-codex-guard.py"
JOURNAL_HOOK = ROOT / "scripts/journal-hook.sh"


@pytest.fixture
def tmp_path() -> Iterator[Path]:
    # The gate explicitly exempts /tmp writes. Keep test projects in the task
    # output directory so absolute Write paths exercise the actual gate.
    with tempfile.TemporaryDirectory(prefix="doc-gate-", dir="/var/tmp") as folder:
        yield Path(folder)


def make_env(tmp_path: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    watch = tmp_path / "watch"
    watch.mkdir(exist_ok=True)
    env = dict(os.environ)
    for key in (
        "TH_ROLE",
        "TH_DOC_GATE",
        "TH_JOB_TASK",
        "TH_WORKER_OUTPUT_DIR",
        "TH_WORKER_ALLOW_PATHS",
        "ORCA_PANE_KEY",
    ):
        env.pop(key, None)
    env["HOME"] = str(home)
    env["TH_WATCH_DIR"] = str(watch)
    env["TH_HARNESS_SRC"] = str(ROOT / "src")
    env["TH_EXEC_WRAP"] = "0"
    if extra:
        env.update(extra)
    return env


def setup_mapped_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "design").mkdir(parents=True)
    (repo / "protocol").mkdir(parents=True)
    (repo / "AGENTS.md").write_text(
        "# 프로젝트 기준\n\n"
        "기본 공통 안내 문장입니다.\n\n"
        "## 9. 문서 지도\n"
        "| 문서 | 내용 | 읽을 때 |\n"
        "|---|---|---|\n"
        "| `design/requirements.md` | 사용자 요구와 검증 기준 | 지시서 |\n"
        "| `design/decisions.md` | 아키텍처 결정 기록 | push, 수정:src/** |\n"
        "| `policy.md` | 실험 운영 정책 | 실험, 지시서 |\n"
        "| `protocol/` | 프로토콜 절차 문서 | th protocol |\n",
        encoding="utf-8",
    )
    (repo / "design/requirements.md").write_text(
        "# 요구사항 정본\n"
        "문서 개요 설명 줄입니다.\n"
        "## 지시서 작성 기준\n"
        "코디네이터는 지시서를 작성할 때 목표와 관문 명령을 반드시 명시해야 한다.\n"
        "```bash\n"
        "# 코드 블록 안의 주석은 제목이 아니다\n"
        "echo ok\n"
        "```\n"
        "### 결과 보고 형식\n"
        "모든 결과 보고 첫 줄에는 결과 코드를 숫자로 정확히 적어야 한다.\n",
        encoding="utf-8",
    )
    (repo / "design/decisions.md").write_text(
        "# 결정 기록\n"
        "설계 결정의 배경을 모은다.\n"
        "## TH-D64 문서 게이트\n"
        "소스를 수정하거나 푸시하기 전에는 관련 결정 문서를 읽고 규칙을 남겨야 한다.\n",
        encoding="utf-8",
    )
    (repo / "policy.md").write_text(
        "# 운영 정책\n"
        "## 긴 실험 분리 실행\n"
        "장시간 실행되는 실험은 반드시 분리 실행 도구로 감싸서 시작해야 한다.\n",
        encoding="utf-8",
    )
    (repo / "protocol/mode_a.md").write_text(
        "# 하네스 프로토콜\n"
        "## MODE A 절차\n"
        "프로토콜을 구동할 때는 단계별 입력과 완료 조건을 먼저 검증해야 한다.\n",
        encoding="utf-8",
    )
    return repo


def run_exec_hook(
    payload: dict[str, object], env: dict[str, str], *, codex: bool = False
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(EXEC_HOOK)]
    if codex:
        cmd.append("--codex")
    return subprocess.run(
        cmd,
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )


def run_codex_guard(
    payload: dict[str, object], env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CODEX_GUARD)],
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )


def parse_decision(stdout: str) -> tuple[bool, str]:
    """Return (allowed, reason_or_context)."""
    raw = stdout.strip()
    if not raw:
        return True, ""
    data = json.loads(raw)
    if data.get("decision") == "deny":
        return False, str(data.get("reason", ""))
    specific = data.get("hookSpecificOutput", {})
    if isinstance(specific, dict):
        if specific.get("permissionDecision") == "deny":
            return False, str(specific.get("permissionDecisionReason", ""))
        return True, str(specific.get("additionalContext", ""))
    return True, raw


def submit_claude_prompt(
    repo: Path, env: dict[str, str], prompt: str, session: str = "s1"
) -> subprocess.CompletedProcess[str]:
    return run_exec_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": session,
            "cwd": str(repo),
            "prompt": prompt,
        },
        env,
    )


def claude_write(
    repo: Path,
    env: dict[str, str],
    file_path: str | Path,
    content: str = "# task\n",
    session: str = "s1",
) -> tuple[bool, str, str]:
    res = run_exec_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Write",
            "tool_input": {"file_path": str(file_path), "content": content},
            "cwd": str(repo),
            "session_id": session,
        },
        env,
    )
    allowed, reason = parse_decision(res.stdout)
    return allowed, reason, res.stdout


def claude_bash(
    repo: Path,
    env: dict[str, str],
    command: str,
    session: str = "s1",
    *,
    background: bool = False,
) -> tuple[bool, str, str]:
    res = run_exec_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command, "run_in_background": background},
            "cwd": str(repo),
            "session_id": session,
        },
        env,
    )
    allowed, reason = parse_decision(res.stdout)
    return allowed, reason, res.stdout


def claude_read(
    repo: Path,
    env: dict[str, str],
    file_path: str | Path,
    *,
    offset: int | None = None,
    limit: int | None = None,
    session: str = "s1",
) -> tuple[bool, str, str]:
    tool_input: dict[str, object] = {"file_path": str(file_path)}
    if offset is not None:
        tool_input["offset"] = offset
    if limit is not None:
        tool_input["limit"] = limit
    res = run_exec_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Read",
            "tool_input": tool_input,
            "cwd": str(repo),
            "session_id": session,
        },
        env,
    )
    allowed, reason = parse_decision(res.stdout)
    return allowed, reason, res.stdout


# 1. 새 지시 → task.md 쓰기 | 거부, 제목 목록 나옴
def test_01_new_prompt_then_write_task_denied_with_outline(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "새 워커 지시서를 작성해서 기능을 추가해줘")
    allowed, reason, raw_out = claude_write(repo, env, repo / "_outputs/t1/task.md")
    assert not allowed, f"expected deny, got stdout={raw_out!r}"
    assert "[design/requirements.md]" in reason
    assert "지시서 작성 기준" in reason
    assert "사용자 요구와 검증 기준" in reason
    assert "[protocol/mode_a.md]" in reason
    assert "코드 블록 안의 주석" not in reason
    assert "sed -n" in reason
    assert "th-rule.sh" in reason


# 2. 새 지시 → grep만 → 쓰기 | 거부
def test_02_new_prompt_then_grep_only_then_write_denied(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "지시서를 새로 작성해줘")
    ok, _, _ = claude_bash(repo, env, "grep -n '지시서' design/requirements.md")
    assert ok
    allowed, _, _ = claude_write(repo, env, repo / "_outputs/t1/task.md")
    assert not allowed
    # grep만 한 뒤 열지 않고 th-rule.sh를 호출해도 거부되어야 함
    rule_ok, _, _ = claude_bash(
        repo,
        env,
        "scripts/th-rule.sh 'design/requirements.md:3-4 | 코디네이터는 지시서를 작성할 때 목표와 관문 명령을 반드시 명시해야 한다. | 지시서에 목표와 관문 명령을 빠짐없이 넣는다.'",
    )
    assert not rule_ok


# 3. 새 지시 → 열지 않고 th-rule 기록 | 거부
def test_03_new_prompt_then_rule_without_opening_denied(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "소스 파일을 고쳐줘")
    allowed, reason, _ = claude_bash(
        repo,
        env,
        "scripts/th-rule.sh 'design/decisions.md:3-4 | 소스를 수정하거나 푸시하기 전에는 관련 결정 문서를 읽고 규칙을 남겨야 한다. | 결정 문서의 변경 원칙에 맞춰 소스를 수정한다.'",
    )
    assert not allowed
    assert reason


# 4. 새 지시 → 열고, 없는 문장 인용 | 거부
def test_04_new_prompt_then_open_and_bad_quote_denied(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "소스 파일을 고쳐줘")
    ok, _, _ = claude_bash(repo, env, "sed -n '1,4p' design/decisions.md")
    assert ok
    # 문서에 없는 문장 인용
    allowed, _, _ = claude_bash(
        repo,
        env,
        "scripts/th-rule.sh 'design/decisions.md:3-4 | 문서에 전혀 존재하지 않는 가짜 인용 문장입니다. | 결정 문서의 변경 원칙에 맞춰 소스를 수정한다.'",
    )
    assert not allowed
    # 제목 줄만 인용한 경우도 거부
    heading_ok, _, _ = claude_bash(
        repo,
        env,
        "scripts/th-rule.sh 'design/decisions.md:3-4 | ## TH-D64 문서 게이트 | 결정 문서의 변경 원칙에 맞춰 소스를 수정한다.'",
    )
    assert not heading_ok
    # 적용할 점이 인용과 같은 경우도 거부
    same_ok, _, _ = claude_bash(
        repo,
        env,
        "scripts/th-rule.sh 'design/decisions.md:3-4 | 소스를 수정하거나 푸시하기 전에는 관련 결정 문서를 읽고 규칙을 남겨야 한다. | 소스를 수정하거나 푸시하기 전에는 관련 결정 문서를 읽고 규칙을 남겨야 한다.'",
    )
    assert not same_ok


# 5. 새 지시 → 열고, 올바른 기록 → 쓰기 | 통과
def test_05_new_prompt_then_open_and_valid_rule_then_write_allowed(
    tmp_path: Path,
) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "새 지시서를 만들어 워커를 띄워줘")
    ok, _, _ = claude_bash(repo, env, "sed -n '3,5p' design/requirements.md")
    assert ok
    rule_cmd = (
        f"bash {ROOT / 'scripts/th-rule.sh'} "
        "'design/requirements.md:3-5 | 코디네이터는 지시서를 작성할 때 목표와 관문 명령을 반드시 명시해야 한다. | 이번 지시서에 목표와 검수 명령을 명시해 작성한다.'"
    )
    rule_ok, rule_reason, _ = claude_bash(repo, env, rule_cmd)
    assert rule_ok, rule_reason
    # 실제 스크립트도 받은 인자를 그대로 출력함
    proc = subprocess.run(
        ["bash", str(ROOT / "scripts/th-rule.sh"), "a:1-2 | quote | apply"],
        text=True,
        capture_output=True,
        check=True,
    )
    assert "a:1-2 | quote | apply" in proc.stdout

    allowed, context, _ = claude_write(repo, env, repo / "_outputs/t1/task.md")
    assert allowed
    # 새 거부가 다루는 행동에서는 기존 reminders의 파일 단위 알림 중복 제거
    assert "먼저 읽을 문서(" not in context


# 6. 5 다음 "ㄱㄱ" → 쓰기 | 통과
def test_06_after_05_approval_only_allows_write(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "새 지시서를 작성해줘")
    claude_bash(repo, env, "sed -n '3,5p' design/requirements.md")
    rule_ok, _, _ = claude_bash(
        repo,
        env,
        "scripts/th-rule.sh 'design/requirements.md:3-5 | 코디네이터는 지시서를 작성할 때 목표와 관문 명령을 반드시 명시해야 한다. | 지시서에 목표와 관문을 명확히 포함해 작성한다.'",
    )
    assert rule_ok
    assert claude_write(repo, env, repo / "_outputs/t1/task.md")[0]

    for approval in ("ㄱㄱ", "네, 진행해!", "ㅇㅇ ㄱ", "ok, yes!"):
        submit_claude_prompt(repo, env, approval)
        allowed, _, _ = claude_write(repo, env, repo / "src/app.py", "x = 1\n")
        assert allowed, f"approval {approval!r} should not bump prompt id"


# 7. 5 다음 다른 새 지시 → 쓰기 | 거부, 목록은 반복 안 함
def test_07_after_05_new_prompt_denies_without_repeating_outline(
    tmp_path: Path,
) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "첫 번째 작업 지시서 작성해")
    # 첫 거부에서 제목 목록이 한 번 출력됨
    first_ok, first_reason, _ = claude_write(repo, env, repo / "_outputs/t1/task.md")
    assert not first_ok
    assert "[design/requirements.md]" in first_reason

    # 열고 올바른 기록 후 쓰기 통과 (5번)
    claude_bash(repo, env, "sed -n '3,5p' design/requirements.md")
    assert claude_bash(
        repo,
        env,
        "scripts/th-rule.sh 'design/requirements.md:3-5 | 코디네이터는 지시서를 작성할 때 목표와 관문 명령을 반드시 명시해야 한다. | 지시서에 목표와 관문 명령을 포함해 작성한다.'",
    )[0]
    assert claude_write(repo, env, repo / "_outputs/t1/task.md")[0]

    # 다른 새 지시 → 쓰기 → 거부되지만 제목 목록은 반복하지 않음
    submit_claude_prompt(repo, env, "두 번째로 완전히 다른 모듈 코드를 수정해줘")
    second_ok, second_reason, _ = claude_write(repo, env, repo / "src/other.py")
    assert not second_ok
    assert "th-rule.sh" in second_reason
    assert "[design/requirements.md]" not in second_reason

    # 문서가 바뀌면 제목 목록을 다시 보여줌
    (repo / "policy.md").write_text(
        (repo / "policy.md").read_text(encoding="utf-8")
        + "\n## 추가된 새 정책 절\n새로운 실험 정책 본문 문장입니다.\n",
        encoding="utf-8",
    )
    third_ok, third_reason, _ = claude_write(repo, env, repo / "src/other.py")
    assert not third_ok
    assert "추가된 새 정책 절" in third_reason


# 8. 새 지시 → git status, ls, Read | 통과 (및 예외 경로 통과, 커밋/푸시/프로토콜 거부)
def test_08_new_prompt_allows_readonly_and_exempt_writes(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "현재 상태를 확인하고 문서를 읽어봐")
    assert claude_bash(repo, env, "git status -sb")[0]
    assert claude_bash(repo, env, "ls -la")[0]
    assert claude_read(repo, env, repo / "design/requirements.md", offset=1, limit=5)[0]

    # 예외 쓰기 경로: .claude/, ~/.claude/, /tmp/
    assert claude_write(repo, env, repo / ".claude/current_status.md", "status")[0]
    assert claude_write(repo, env, Path(env["HOME"]) / ".claude/notes.md", "home note")[
        0
    ]
    assert claude_write(repo, env, "/tmp/th-doc-gate-scratch.txt", "scratch")[0]

    # 반면 git commit|merge|push, th protocol, long_job, th-launch는 거부
    for gated_cmd in (
        "git commit -m 'update'",
        "git push origin main",
        "git merge feature",
        "th protocol run",
        "scripts/th-launch.sh _outputs/t codex gpt-5.4 medium wt",
        "scripts/th-job-start.sh _outputs/t -- bash run.sh",
    ):
        ok, _, _ = claude_bash(repo, env, gated_cmd)
        assert not ok, f"expected deny for {gated_cmd!r}"


# 9. 워커 환경, TH_DOC_GATE=0 | 통과
def test_09_worker_and_gate_disabled_allow(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    worker_env = make_env(tmp_path, {"TH_ROLE": "worker"})
    submit_claude_prompt(repo, worker_env, "워커 작업 수행", session="sw")
    assert claude_write(repo, worker_env, repo / "src/a.py", session="sw")[0]
    assert claude_bash(
        repo,
        worker_env,
        "scripts/th-launch.sh _outputs/t codex gpt-5.4 medium wt",
        session="sw",
    )[0]

    off_env = make_env(tmp_path, {"TH_DOC_GATE": "0"})
    submit_claude_prompt(repo, off_env, "게이트 끔 작업 수행", session="so")
    assert claude_write(repo, off_env, repo / "src/a.py", session="so")[0]
    assert claude_bash(repo, off_env, "git commit -m 'msg'", session="so")[0]


# 10. 자동 알림만 들어온 뒤 쓰기(앞 기록 있음) | 통과
def test_10_auto_notifications_do_not_bump_prompt(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "소스 수정 작업을 진행해줘")
    claude_read(repo, env, repo / "design/decisions.md", offset=1, limit=10)
    assert claude_bash(
        repo,
        env,
        "scripts/th-rule.sh 'design/decisions.md:3-4 | 소스를 수정하거나 푸시하기 전에는 관련 결정 문서를 읽고 규칙을 남겨야 한다. | 결정 기록을 반영해 소스 파일을 안전하게 수정한다.'",
    )[0]
    for notification in (
        "<task-notification>worker 1 completed</task-notification>",
        "<system-reminder>inbox updated</system-reminder>",
        "[SYSTEM NOTIFICATION] background job finished",
        "<system-reminder>note</system-reminder>\n<task-notification>ok</task-notification>",
    ):
        submit_claude_prompt(repo, env, notification)
        assert claude_write(repo, env, repo / "src/main.py", "pass\n")[0]


# 11. 지도 없는 저장소 | 1·5와 같게 동작
def test_11_repo_without_map_behaves_like_01_and_05(tmp_path: Path) -> None:
    repo = tmp_path / "nomap"
    (repo / ".git").mkdir(parents=True)
    (repo / ".claude").mkdir(parents=True)
    (repo / "README.md").write_text(
        "# 프로젝트 안내\n"
        "## 개발 규칙\n"
        "모든 변경 사항은 단위 시험을 먼저 추가한 뒤에 반영해야 한다.\n",
        encoding="utf-8",
    )
    (repo / ".claude/current_status.md").write_text(
        "# 현재 상태\n"
        "## 진행 목표\n"
        "이번 주에는 로그인 모듈의 예외 처리를 보강하는 작업을 진행한다.\n",
        encoding="utf-8",
    )
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "로그인 모듈 지시서를 작성해줘", session="snm")

    # 1과 같게 거부되고 루트 .md와 .claude/current_status.md 제목 목록이 나옴
    allowed, reason, _ = claude_write(
        repo, env, repo / "_outputs/t/task.md", session="snm"
    )
    assert not allowed
    assert "[README.md]" in reason
    assert "current_status.md]" in reason

    # 5와 같게 열고 올바른 기록 후 쓰기 통과
    assert claude_bash(repo, env, "sed -n '1,4p' README.md", session="snm")[0]
    assert claude_bash(
        repo,
        env,
        "scripts/th-rule.sh 'README.md:2-3 | 모든 변경 사항은 단위 시험을 먼저 추가한 뒤에 반영해야 한다. | 지시서에 단위 시험 먼저 작성하는 절차를 넣는다.'",
        session="snm",
    )[0]
    assert claude_write(repo, env, repo / "_outputs/t/task.md", session="snm")[0]


# 12. Codex hook으로 1의 th-launch 명령판, 5 | 거부, 통과
def test_12_codex_hook_th_launch_denied_then_allowed(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    run_codex_guard(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "codex-s1",
            "cwd": str(repo),
            "prompt": "워커를 띄워서 요구사항을 구현해줘",
        },
        env,
    )
    launch_cmd = "scripts/th-launch.sh _outputs/t1 codex gpt-5.4 medium wt"
    res1 = run_exec_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": launch_cmd},
            "cwd": str(repo),
            "session_id": "codex-s1",
        },
        env,
        codex=True,
    )
    allowed1, reason1 = parse_decision(res1.stdout)
    assert not allowed1
    assert "[design/requirements.md]" in reason1
    assert "th-rule.sh" in reason1

    # sed -n으로 열고 th-rule.sh 기록 후 th-launch 통과
    res_read = run_exec_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "sed -n '3,5p' design/requirements.md"},
            "cwd": str(repo),
            "session_id": "codex-s1",
        },
        env,
        codex=True,
    )
    assert parse_decision(res_read.stdout)[0]

    res_rule = run_exec_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {
                "command": "scripts/th-rule.sh 'design/requirements.md:3-5 | 코디네이터는 지시서를 작성할 때 목표와 관문 명령을 반드시 명시해야 한다. | 워커 실행 전 지시서의 목표와 관문을 점검해 반영한다.'"
            },
            "cwd": str(repo),
            "session_id": "codex-s1",
        },
        env,
        codex=True,
    )
    assert parse_decision(res_rule.stdout)[0], res_rule.stdout

    res2 = run_exec_hook(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": launch_cmd},
            "cwd": str(repo),
            "session_id": "codex-s1",
        },
        env,
        codex=True,
    )
    allowed2, reason2 = parse_decision(res2.stdout)
    assert allowed2, reason2


def test_task_md_inline_applied_rules_exception(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "지시서를 바로 작성해줘", session="sinline")

    # 열지 않고 task.md에 ## 적용 규칙을 넣으면 거부됨
    task_body = (
        "# 작업 지시서\n\n"
        "## 적용 규칙\n"
        "- design/requirements.md:3-5 | 코디네이터는 지시서를 작성할 때 목표와 관문 명령을 반드시 명시해야 한다. | 목표와 검수 관문을 지시서 본문에 포함한다.\n"
    )
    assert not claude_write(
        repo, env, repo / "_outputs/t/task.md", task_body, session="sinline"
    )[0]

    # Read로 줄 범위를 연 뒤 올바른 ## 적용 규칙 절이 있는 task.md 쓰기는 통과하고 기록으로 인정됨
    assert claude_read(
        repo, env, repo / "design/requirements.md", offset=3, limit=5, session="sinline"
    )[0]
    ok, reason, _ = claude_write(
        repo, env, repo / "_outputs/t/task.md", task_body, session="sinline"
    )
    assert ok, reason
    # 기록으로 받아졌으므로 이어지는 th-launch도 통과
    assert claude_bash(
        repo,
        env,
        "scripts/th-launch.sh _outputs/t codex gpt-5.4 medium wt",
        session="sinline",
    )[0]


def test_not_applicable_and_ledger_jsonl(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "간단한 로컬 스크립트 포맷 정리해줘", session="sna")

    # 살펴본 제목이 1개뿐이면 거부
    assert not claude_bash(
        repo,
        env,
        "scripts/th-rule.sh '해당 없음 | design/requirements.md:1-3 | 관련 규칙이 전혀 없는 단순 작업입니다.'",
        session="sna",
    )[0]

    # 살펴본 제목 2개 이상 + 이유 10자 이상이면 통과 및 jsonl 장부 기록
    ok, reason, _ = claude_bash(
        repo,
        env,
        "scripts/th-rule.sh '해당 없음 | design/requirements.md:3-5 지시서 작성 기준, design/decisions.md:3-4 TH-D64 문서 게이트 | 두 문서의 절을 확인했으나 단순 주석 오타 수정이라 해당 규칙이 없음'",
        session="sna",
    )
    assert ok, reason
    assert claude_write(repo, env, repo / "README_LOCAL.txt", "ok\n", session="sna")[0]

    ledgers = list((Path(env["TH_WATCH_DIR"]) / "state/doc_reminders").glob("*.jsonl"))
    assert ledgers, "expected jsonl ledger file"
    entries = [
        json.loads(line)
        for line in ledgers[0].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(e.get("session") == "sna" and e.get("timestamp") for e in entries)


def test_map_section_anchor_required_for_matching_trigger(tmp_path: Path) -> None:
    repo = tmp_path / "anchor_repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "AGENTS.md").write_text(
        "# 규칙\n"
        "## 문서 지도\n"
        "| 문서 | 내용 | 읽을 때 |\n"
        "|---|---|---|\n"
        "| `기준.md#정답 폴더` | 정답 경로 규칙 | 지시서 |\n"
        "| `일반.md` | 일반 개발 가이드 | 수정:src/** |\n",
        encoding="utf-8",
    )
    (repo / "기준.md").write_text(
        "# 데이터 기준\n"
        "## 입력 폴더\n"
        "입력 이미지는 raw 디렉터리 아래에 읽기 전용으로 보관한다.\n"
        "## 정답 폴더\n"
        "정답 라벨 파일은 반드시 gt_verified 폴더에서만 읽어야 한다.\n",
        encoding="utf-8",
    )
    (repo / "일반.md").write_text(
        "# 일반 가이드\n"
        "## 코드 스타일\n"
        "함수는 한 가지 역할만 수행하도록 짧고 명확하게 작성한다.\n",
        encoding="utf-8",
    )
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "데이터 평가 지시서를 작성해줘", session="sanc")

    # 일반.md만 읽고 기록한 상태: src/a.py 수정은 통과하지만, '지시서' 행동(task.md 쓰기)은 기준.md#정답 폴더 기록이 없어 거부
    claude_bash(repo, env, "sed -n '1,3p' 일반.md", session="sanc")
    assert claude_bash(
        repo,
        env,
        "scripts/th-rule.sh '일반.md:2-3 | 함수는 한 가지 역할만 수행하도록 짧고 명확하게 작성한다. | 헬퍼 함수를 단일 책임으로 분리해 작성한다.'",
        session="sanc",
    )[0]
    assert claude_write(repo, env, repo / "src/a.py", "x = 1\n", session="sanc")[0]

    task_ok, task_reason, _ = claude_write(
        repo, env, repo / "_outputs/t/task.md", "# task\n", session="sanc"
    )
    assert not task_ok
    assert "정답 폴더" in task_reason

    # 기준.md의 다른 절(입력 폴더)만 기록해도 여전히 거부
    claude_bash(repo, env, "sed -n '2,3p' 기준.md", session="sanc")
    assert claude_bash(
        repo,
        env,
        "scripts/th-rule.sh '기준.md:2-3 | 입력 이미지는 raw 디렉터리 아래에 읽기 전용으로 보관한다. | 입력 경로를 raw 디렉터리로 고정한다.'",
        session="sanc",
    )[0]
    assert not claude_write(
        repo, env, repo / "_outputs/t/task.md", "# task\n", session="sanc"
    )[0]

    # 기준.md#정답 폴더 절을 읽고 기록하면 통과
    claude_bash(repo, env, "sed -n '4,5p' 기준.md", session="sanc")
    assert claude_bash(
        repo,
        env,
        "scripts/th-rule.sh '기준.md:4-5 | 정답 라벨 파일은 반드시 gt_verified 폴더에서만 읽어야 한다. | 지시서의 평가 데이터 경로를 gt_verified로 지정한다.'",
        session="sanc",
    )[0]
    assert claude_write(
        repo, env, repo / "_outputs/t/task.md", "# task\n", session="sanc"
    )[0]


def test_outline_over_6000_chars_shrinks_levels_and_compaction_resets(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "big_repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "AGENTS.md").write_text(
        "# 기준\n## 문서 지도\n| 문서 | 내용 | 읽을 때 |\n|---|---|---|\n| `big.md` | 대용량 설계 | 지시서 |\n",
        encoding="utf-8",
    )
    chunks = [
        "# 대용량 문서 최상위 제목\n본문 첫 줄 설명 문장입니다. 충분히 긴 본문입니다.\n"
    ]
    for i in range(1, 30):
        chunks.append(
            f"## 제{i}장 주요 모듈 설계 기준 제목\n제{i}장 본문 규칙 설명 문장입니다.\n"
        )
        for j in range(1, 8):
            chunks.append(
                f"### {i}.{j} 세부 하위 항목과 아주 긴 설명 제목 문자열 테스트 케이스\n하위 본문 줄입니다.\n"
            )
    (repo / "big.md").write_text("".join(chunks), encoding="utf-8")
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "대용량 문서 확인 작업", session="sbig")

    allowed, reason, _ = claude_write(
        repo, env, repo / "_outputs/t/task.md", session="sbig"
    )
    assert not allowed
    assert len(reason) <= 6500
    assert "### 1.1" in reason
    assert "### 29.7" not in reason
    assert "## 제1장" in reason
    assert "grep -n" in reason

    # 열고 기록 후 통과, 그 뒤 compact가 일어나면 열람 기록 초기화 & 다음 거부 시 제목 목록 재출력
    claude_bash(repo, env, "sed -n '1,4p' big.md", session="sbig")
    assert claude_bash(
        repo,
        env,
        "scripts/th-rule.sh 'big.md:1-4 | 본문 첫 줄 설명 문장입니다. 충분히 긴 본문입니다. | 최상위 설계 기준을 지시서 작성에 반영한다.'",
        session="sbig",
    )[0]
    assert claude_write(repo, env, repo / "_outputs/t/task.md", session="sbig")[0]

    subprocess.run(
        ["bash", str(JOURNAL_HOOK)],
        input=json.dumps({"source": "compact", "session_id": "sbig"}),
        text=True,
        capture_output=True,
        env=dict(env, CLAUDE_PROJECT_DIR=str(repo)),
        check=True,
    )
    submit_claude_prompt(repo, env, "압축 이후 새로운 지시서 작업", session="sbig")
    # 열람 기록이 초기화되었으므로 다시 열지 않고 기록하면 거부됨
    assert not claude_bash(
        repo,
        env,
        "scripts/th-rule.sh 'big.md:1-4 | 본문 첫 줄 설명 문장입니다. 충분히 긴 본문입니다. | 최상위 설계 기준을 지시서 작성에 반영한다.'",
        session="sbig",
    )[0]
    # 거부문에 제목 목록이 다시 나옴
    allowed_after, reason_after, _ = claude_write(
        repo, env, repo / "_outputs/t/task.md", session="sbig"
    )
    assert not allowed_after
    assert "[big.md]" in reason_after


def test_legacy_gate_only_before_first_instruction(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    job = "th-job-start.sh out -- bash run.sh"
    allowed, reason, _ = claude_bash(repo, env, job)
    assert not allowed and "긴 작업을 시작하기 전에" in reason
    assert claude_bash(repo, env, "cat policy.md")[0]
    assert claude_bash(repo, env, job)[0]
    submit_claude_prompt(repo, env, "새로운 긴 작업을 실행해줘")
    allowed, reason, _ = claude_bash(repo, env, job)
    assert not allowed and "th-rule.sh" in reason
    assert "긴 작업을 시작하기 전에" not in reason
    assert claude_bash(
        repo,
        env,
        "th-rule.sh 'policy.md:2-3 | 장시간 실행되는 실험은 반드시 분리 실행 도구로 감싸서 시작해야 한다. | 실험은 지시된 분리 실행 도구로 시작한다.'",
    )[0]
    assert claude_bash(repo, env, job)[0]


def test_rule_range_limits_and_unopened_ranges(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "규칙 기록을 검증해줘")
    assert claude_read(repo, env, repo / "design/requirements.md", offset=9, limit=2)[0]
    rule = "th-rule.sh 'design/requirements.md:3-4 | 코디네이터는 지시서를 작성할 때 목표와 관문 명령을 반드시 명시해야 한다. | 이번 지시서에 목표와 관문 명령을 명시한다.'"
    assert not claude_bash(repo, env, rule)[0]
    assert claude_bash(repo, env, "head -n 0 design/requirements.md")[0]
    assert not claude_bash(repo, env, rule)[0]
    assert claude_bash(repo, env, "head --lines=3 design/requirements.md")[0]
    assert claude_bash(repo, env, "head -n 4 design/requirements.md")[0]
    assert claude_bash(repo, env, rule)[0]
    assert not claude_bash(repo, env, rule.replace(":3-4", ":1-121"))[0]
    policy = repo / "policy.md"
    policy.write_text(policy.read_text() + "설명 줄입니다.\n" * 130)
    assert claude_bash(repo, env, "cat policy.md")[0]
    assert not claude_bash(
        repo,
        env,
        "th-rule.sh 'policy.md:1-121 | 장시간 실행되는 실험은 반드시 분리 실행 도구로 감싸서 시작해야 한다. | 실험은 지시된 분리 실행 도구로 시작한다.'",
    )[0]
    assert not claude_bash(
        repo, env, rule.replace("이번 지시서에 목표와 관문 명령을 명시한다.", "짧음")
    )[0]
    assert not claude_bash(
        repo, env, rule.replace("design/requirements.md", "AGENTS.md")
    )[0]
    submit_claude_prompt(
        repo, env, "<system-reminder>자동 알림</system-reminder>\n새 작업을 수행해줘"
    )
    assert not claude_write(repo, env, repo / "src/next.py")[0]


def test_deployed_prompt_hooks_preserve_users_and_execute(tmp_path: Path) -> None:
    from team_harness.deployment import install_hooks

    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    home = Path(env["HOME"])
    (home / ".team-harness").mkdir()
    settings = home / ".claude/settings.json"
    settings.parent.mkdir()
    user_hook = {"hooks": [{"type": "command", "command": "echo user-prompt-hook"}]}
    settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [user_hook]}}))
    install_hooks(ROOT, home)
    first = json.loads(settings.read_text())
    install_hooks(ROOT, home)
    second = json.loads(settings.read_text())
    assert first == second
    assert user_hook["hooks"][0] in [
        hook for entry in second["hooks"]["UserPromptSubmit"] for hook in entry["hooks"]
    ]
    for agent in ("claude", "codex"):
        config = json.loads(
            (
                home
                / (
                    ".claude/settings.json"
                    if agent == "claude"
                    else ".codex/hooks.json"
                )
            ).read_text()
        )
        prompt_commands = [
            h["command"]
            for entry in config["hooks"]["UserPromptSubmit"]
            for h in entry["hooks"]
            if "th-" in h["command"]
        ]
        assert len(prompt_commands) == 1
        deployed_env = dict(env)
        deployed_env.pop("TH_HARNESS_SRC")
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": agent,
            "cwd": str(repo),
            "prompt": "새 지시서를 작성해줘",
        }
        result = subprocess.run(
            ["bash", "-c", prompt_commands[0]],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=deployed_env,
            check=True,
        )
        assert not result.stdout, result.stdout
        # A deployed prompt command must really increment the shared gate state.
        assert not claude_bash(
            repo, env, "th-launch.sh out codex model medium wt", session=agent
        )[0]


@pytest.mark.parametrize(
    "prompt",
    [
        "이 작업 완료됐어?",
        "어떻게 진행할까요？",
        "응",
        "네?",
        "이어서 작업해",
        "계속 처리해",
        "그대로 해줘",
        "하던 작업을 해줘",
        "ㄱㄱ 부탁해",
        "진행해 주세요",
        "보고",
        "상태",
        "예상시간",
        "<command-name>clear</command-name>",
        "<command-args>test</command-args>",
        "[Request interrupted by user]",
        "[Request interrupted for tool use]",
    ],
)
def test_followup_keeps_record_and_first_prompt_requires_record(
    tmp_path: Path, prompt: str
) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, prompt, session="first")
    assert not claude_write(repo, env, repo / "work.txt", session="first")[0]
    submit_claude_prompt(repo, env, "새 기능을 구현해 주세요", session="existing")
    assert claude_bash(
        repo, env, "sed -n '3,5p' design/requirements.md", session="existing"
    )[0]
    assert claude_bash(
        repo,
        env,
        "scripts/th-rule.sh 'design/requirements.md:3-5 | 코디네이터는 지시서를 작성할 때 목표와 관문 명령을 반드시 명시해야 한다. | 이번 지시서에는 목표와 검증 명령을 반드시 명시한다.'",
        session="existing",
    )[0]
    submit_claude_prompt(repo, env, prompt, session="existing")
    assert claude_write(repo, env, repo / "work.txt", session="existing")[0]


@pytest.mark.parametrize(
    "command",
    [
        "th-launch.sh --help",
        "th-launch -h",
        "th protocol --help",
        "th protocol status",
        "th protocol --status",
        "th-job-start.sh --help",
        "th-job-start.sh --status",
        "git commit --help",
    ],
)
def test_help_and_status_are_not_gated(tmp_path: Path, command: str) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "새 기능 구현 작업을 진행해줘")
    assert claude_bash(repo, env, command)[0]
    assert not claude_bash(repo, env, command + "; th-launch.sh task")[0]


@pytest.mark.parametrize("record", [False, True])
@pytest.mark.parametrize(
    ("command", "allowed"),
    [
        ("th-job-start.sh out -- bash run.sh", False),
        ("th-job-start.sh out -- bash run.sh --status", False),
        ("nohup python train.py --status x &", False),
        ("nohup python train.py -h 64 &", False),
        ("th-job-start.sh out -- python train.py -h 128", False),
        ("setsid bash run.sh --help", False),
        ("nohup python train.py --help", False),
        ("th-job-start.sh --help", True),
        ("th-job-start.sh --status out", True),
        ("th-launch.sh --help", True),
        ("th protocol status", True),
        ("th-launch.sh out codex model high wt --help", False),
    ],
)
def test_query_arguments_do_not_mask_work(
    tmp_path: Path, record: bool, command: str, allowed: bool
) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "새 실험을 시작해 주세요 데이터는 준비됐습니다")
    if record:
        assert claude_bash(repo, env, "sed -n '3,5p' design/requirements.md")[0]
        assert claude_bash(
            repo,
            env,
            "th-rule.sh 'design/requirements.md:3-5 | 코디네이터는 지시서를 작성할 때 목표와 관문 명령을 반드시 명시해야 한다. | 이번 지시서에는 목표와 검증 명령을 반드시 명시한다.'",
        )[0]
    # A valid record satisfies the new gate for an ordinary th-launch; unlike
    # th-job-start it does not trigger the legacy experiment-document gate.
    expected = allowed or (record and command.startswith("th-launch.sh out "))
    assert claude_bash(repo, env, command)[0] == expected


def test_outline_four_large_docs_preserves_second_level(tmp_path: Path) -> None:
    repo = tmp_path / "many"
    (repo / ".git").mkdir(parents=True)
    rows = "".join(f"| `d{i}.md` | 설계 | 수정 |\n" for i in range(4))
    (repo / "AGENTS.md").write_text(
        "# 규칙\n## 문서 지도\n| 문서 | 내용 | 읽을 때 |\n|---|---|---|\n" + rows,
        encoding="utf-8",
    )
    for i in range(4):
        (repo / f"d{i}.md").write_text(
            "# 문서\n인용 가능한 충분히 긴 문서 본문이 여기에 있습니다.\n"
            + "".join(f"## {i}-{j}\n" for j in range(110)),
            encoding="utf-8",
        )
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "새 기능을 구현해 주세요")
    allowed, reason, _ = claude_write(repo, env, repo / "work.txt")
    assert not allowed
    for i in range(4):
        assert f"[d{i}.md]" in reason
        for j in range(110):
            assert f"## {i}-{j}\n" in reason


def test_help_mixed_with_background_job_and_compaction(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "새 작업을 진행해 주세요")
    assert not claude_bash(repo, env, "th protocol --help; python train.py &")[0]
    assert claude_bash(repo, env, "sed -n '3,5p' design/requirements.md")[0]
    assert claude_bash(
        repo,
        env,
        "scripts/th-rule.sh 'design/requirements.md:3-5 | 코디네이터는 지시서를 작성할 때 목표와 관문 명령을 반드시 명시해야 한다. | 이번 지시서에 목표와 검증 명령을 반드시 넣는다.'",
    )[0]
    subprocess.run(
        ["bash", str(JOURNAL_HOOK)],
        input=json.dumps({"source": "compact", "session_id": "s1"}),
        text=True,
        capture_output=True,
        env=dict(env, CLAUDE_PROJECT_DIR=str(repo)),
        check=True,
    )
    submit_claude_prompt(repo, env, "이어서 작업해")
    assert not claude_write(repo, env, repo / "work.txt")[0]


@pytest.mark.parametrize("index", range(4))
def test_field_session_refused_commands_preserve_valid_records(
    tmp_path: Path, index: int
) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    commands = json.loads(
        (ROOT / "src/tests/fixtures/field_doc_lookup_commands.json").read_text()
    )
    agents = (repo / "AGENTS.md").read_text().splitlines()
    agents.append("| `AGENTS.md` | 라벨 기준 정본 | 지시서 |")
    agents += ["빈 줄"] * (880 - len(agents))
    for number, value in {
        610: "- 바닥에 깔린 낙엽·잔가지는 노면으로 본다(서 있는 식물이 아님). 그 아래 지형(구덩이·단차)은 모양이 보이면 원래대로 라벨한다.",
        759: "| 도로 옆 배수로 | Segmentation은 `non_drivable`(마른 도랑 포함, 곡선을 따라 전부) |",
        869: "얕은 고랑·바퀴자국·얕은 턱은 `drivable`, 라벨 없음",
        870: "수면 아래에 `ditch_hole`을 칠하지 않는다",
        871: "바닥 낙엽·잔가지는 노면이며, 꺼진 모양이 보이면 포함한다(#29)",
        872: "깊은 구덩이(빠지면 못 나옴)는 옆면·바닥 모두 `non_drivable`",
        878: "구덩이 바닥 전체를 `ditch_hole`로 덮고 테두리 옆면만 `step`",
    }.items():
        agents[number - 1] = value
    (repo / "AGENTS.md").write_text("\n".join(agents) + "\n")
    submit_claude_prompt(repo, env, "마른 배수로의 라벨 규칙을 정리해줘")
    allowed, reason, _ = claude_bash(repo, env, commands[index])
    ledger = tmp_path / "watch/state/doc_reminders/rule_ledger.jsonl"
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert any(row["target"] in ("AGENTS.md:610", "AGENTS.md:610-610") for row in rows)
    assert allowed is (index == 3), reason
    if not allowed:
        assert "번째 인자" in reason


def test_rule_single_line_markdown_and_table_quote_subprocess(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    doc = repo / "design/decisions.md"
    doc.write_text("# 제목\n| **낙엽 아래** | `노면`은 주행 가능하게 분류한다 |\n")
    submit_claude_prompt(repo, env, "규칙을 적용해 파일을 만들어라")
    claude_read(repo, env, doc, offset=2, limit=1)
    ok, reason, _ = claude_bash(
        repo,
        env,
        "th-rule.sh 'design/decisions.md:2 | 낙엽 아래 | 노면은 주행 가능하게 분류한다 | 이 규칙을 결과 파일의 분류 기준으로 적용한다'",
    )
    assert ok, reason
    rows = [
        json.loads(line)
        for line in (tmp_path / "watch/state/doc_reminders/rule_ledger.jsonl")
        .read_text()
        .splitlines()
    ]
    assert rows[0]["target"] == "design/decisions.md:2"
    assert claude_write(repo, env, repo / "result.md")[0]


def test_rule_partial_saves_valid_and_shows_only_opened_lines(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    doc = repo / "design/decisions.md"
    doc.write_text(
        "# 제목\n첫 번째 공개 본문은 충분히 길고 정확하게 기록되어 있다.\n이 부분은 열지 않은 비밀 본문입니다.\n다른 줄에서 찾을 수 있는 충분히 긴 정확한 문장입니다.\n마지막 문장은 일부러 열지 않은 내용이다.\n"
    )
    submit_claude_prompt(repo, env, "문서에 따른 변경을 수행해라")
    claude_read(repo, env, doc, offset=2, limit=1)
    command = (
        "th-rule.sh "
        "'design/decisions.md:2 | 첫 번째 공개 본문은 충분히 길고 정확하게 기록되어 있다. | 이 내용을 작업의 시작 기준으로 반영한다' "
        "'design/decisions.md:2-3 | 다른 줄에서 찾을 수 있는 충분히 긴 정확한 문장입니다. | 이 내용을 결과 파일에 반영하도록 한다' "
        "'design/decisions.md:2 | 첫 번째 공개 본문은 충분히 길고 정확하게 기록되어 있다. | 이 내용을 결과 파일의 검증 기준으로 적용한다'"
    )
    ok, reason, _ = claude_bash(repo, env, command)
    assert not ok and "2번째 인자" in reason and "다른 줄: 4" in reason
    assert "첫 번째 공개 본문" in reason and "비밀 본문" not in reason
    rows = [
        json.loads(line)
        for line in (tmp_path / "watch/state/doc_reminders/rule_ledger.jsonl")
        .read_text()
        .splitlines()
    ]
    assert len(rows) == 2
    assert claude_write(repo, env, repo / "result.md")[0]


def test_rule_denial_guide_uses_installed_command(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "기준에 맞춰 파일을 만들어라")
    ok, reason, _ = claude_write(repo, env, repo / "result.md")
    assert not ok and "1~3개" in reason and "예시: th-rule.sh" in reason


def test_read_pipelines_are_independent(tmp_path: Path):
    from team_harness import doc_triggers as docs

    (tmp_path / "AGENTS.md").write_text("# rules\n")
    doc = tmp_path / "기준.md"
    doc.write_text("line\n" * 100)

    def ranges(command: str) -> list[list[int]]:
        return docs._collect_command_reads(tmp_path, command).get(str(doc), [])

    assert ranges(
        "sed -n 2,3p 기준.md; sed -n 5,6p 기준.md; sed -n 8,9p 기준.md; grep x 기준.md | head"
    ) == [[2, 3], [5, 6], [8, 9]]
    assert ranges("sed -n 2,3p 기준.md | cut -c1-200") == [[2, 3]]
    assert ranges("sed -n 2,3p 기준.md | head") == []
    assert ranges("sed -n 2,3p 기준.md >/dev/null") == []
    assert ranges("rg 'a|b' 기준.md; sed -n 2,3p 기준.md") == [[2, 3]]
    assert ranges("rg '|' 기준.md; sed -n 2,3p 기준.md") == [[2, 3]]


@pytest.mark.parametrize("kind", ["plain", "git", "empty_agents", "heading_only"])
def test_no_quotable_document_allows_write(tmp_path: Path, kind: str) -> None:
    repo = tmp_path / "empty"
    repo.mkdir()
    if kind == "git":
        (repo / ".git").mkdir()
    if kind == "empty_agents":
        (repo / "AGENTS.md").write_text("")
    if kind == "heading_only":
        (repo / "AGENTS.md").write_text("# 제목뿐\n")
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "새 파일을 만들어라")
    assert claude_write(repo, env, repo / "out.txt")[0]


@pytest.mark.parametrize("heading", ["", "# 유일한 제목\n"])
def test_not_applicable_with_at_most_one_title(tmp_path: Path, heading: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "규칙.md").write_text(
        heading + "적용할 수 있는 충분히 긴 문서 본문입니다.\n"
    )
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "새 파일을 만들어라")
    assert not claude_write(repo, env, repo / "out.txt")[0]
    assert claude_bash(repo, env, "sed -n '1,2p' 규칙.md")[0]
    name = "유일한 제목" if heading else "규칙.md"
    assert not claude_bash(
        repo,
        env,
        "th-rule.sh '해당 없음 | 잘못된 이름 | 이번 작업에 적용할 내용이 전혀 없습니다.'",
    )[0]
    assert claude_bash(
        repo,
        env,
        f"th-rule.sh '해당 없음 | {name} | 이번 작업에 적용할 내용이 전혀 없습니다.'",
    )[0]
    assert claude_write(repo, env, repo / "out.txt")[0]


def test_missing_mapped_document_and_anchor_can_unblock(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "AGENTS.md").write_text(
        "# 규칙\n## 문서 지도\n| 문서 | 내용 | 읽을 때 |\n|---|---|---|\n| `없는.md#누락` | 없는 절 | 지시서 |\n| `기준.md#없는 절` | 기준 | 지시서 |\n"
    )
    (repo / "기준.md").write_text(
        "# 실제 제목\n이 문장의 충분히 긴 규칙을 지시서에 반영한다.\n"
    )
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "지시서를 만들어라")
    target = repo / "task.md"
    assert not claude_write(repo, env, target)[0]
    assert claude_bash(repo, env, "sed -n '1,2p' 기준.md")[0]
    assert claude_bash(
        repo,
        env,
        "th-rule.sh '기준.md:2 | 이 문장의 충분히 긴 규칙을 지시서에 반영한다. | 지시서에 해당 기준을 충실하게 반영합니다.'",
    )[0]
    assert claude_write(repo, env, target)[0]


def test_compact_resume_and_changed_documents_unblock(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    target = repo / "result.py"
    rule = "th-rule.sh 'design/requirements.md:3-4 | 코디네이터는 지시서를 작성할 때 목표와 관문 명령을 반드시 명시해야 한다. | 이번 지시서에 목표와 관문 명령을 명시한다.'"
    submit_claude_prompt(repo, env, "새 작업을 수행해라")
    assert claude_bash(repo, env, "sed -n '3,4p' design/requirements.md")[0]
    assert claude_bash(repo, env, rule)[0]
    assert claude_write(repo, env, target)[0]
    (repo / "design/requirements.md").write_text(
        (repo / "design/requirements.md").read_text() + "\n추가 설명입니다.\n"
    )
    submit_claude_prompt(repo, env, "새 지시를 수행해라")
    assert not claude_write(repo, env, target)[0]
    assert claude_bash(repo, env, "sed -n '3,4p' design/requirements.md")[0]
    assert claude_bash(repo, env, rule)[0]
    assert claude_write(repo, env, target)[0]
    subprocess.run(
        ["bash", str(JOURNAL_HOOK)],
        input=json.dumps({"source": "compact", "session_id": "s1"}),
        text=True,
        capture_output=True,
        env=dict(env, CLAUDE_PROJECT_DIR=str(repo)),
        check=True,
    )
    submit_claude_prompt(repo, env, "압축 후 작업을 수행해라")
    assert not claude_write(repo, env, target)[0]
    assert claude_bash(repo, env, "sed -n '3,4p' design/requirements.md")[0]
    assert claude_bash(repo, env, rule)[0]
    assert claude_write(repo, env, target)[0]
    submit_claude_prompt(repo, env, "재개한 작업을 수행해라", session="resumed")
    assert not claude_write(repo, env, target, session="resumed")[0]
    assert claude_bash(
        repo, env, "sed -n '3,4p' design/requirements.md", session="resumed"
    )[0]
    assert claude_bash(repo, env, rule, session="resumed")[0]
    assert claude_write(repo, env, target, session="resumed")[0]


def test_external_file_write_and_no_session(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "새 파일을 만들어라")
    external = tmp_path / "external.txt"
    assert not claude_write(repo, env, external)[0]
    assert claude_write(repo, env, external, session="")[0]


def test_corrupt_gate_state_fails_open(tmp_path: Path) -> None:
    import hashlib

    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    state_dir = Path(env["TH_WATCH_DIR"]) / "state/doc_reminders"
    state_dir.mkdir(parents=True)
    digest = hashlib.sha256(b"corrupt").hexdigest()
    (state_dir / f"{digest}.gate.json").write_text("{invalid")
    assert claude_write(repo, env, repo / "out.txt", session="corrupt")[0]


def test_missing_only_mapped_document_allows_write(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text(
        "# 규칙\n## 문서 지도\n| 문서 | 내용 | 읽을 때 |\n|---|---|---|\n| `missing.md#절` | 없는 규칙 | 지시서 |\n"
    )
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "지시서를 작성하라")
    assert claude_write(repo, env, repo / "task.md")[0]


def test_empty_body_keeps_legacy_long_job_gate(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text(
        "# 규칙\n## 문서 지도\n| 문서 | 내용 | 읽을 때 |\n|---|---|---|\n| `policy.md` | 정책 | 실험 |\n"
    )
    (repo / "policy.md").write_text("# 제목만\n")
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "긴 실험을 실행하라")
    allowed, reason, _ = claude_bash(repo, env, "th-job-start.sh out -- bash run.sh")
    assert not allowed and "긴 작업을 시작하기 전에" in reason
    assert claude_bash(repo, env, "cat policy.md")[0]
    assert claude_bash(repo, env, "th-job-start.sh out -- bash run.sh")[0]


def test_document_decoding_error_fails_open(tmp_path: Path) -> None:
    repo = setup_mapped_repo(tmp_path)
    (repo / "design/requirements.md").write_bytes(b"\xff")
    env = make_env(tmp_path)
    submit_claude_prompt(repo, env, "새 파일을 만들어라")
    assert claude_write(repo, env, repo / "out.txt")[0]


@pytest.mark.parametrize("codex", [False, True])
def test_legacy_long_job_after_unrelated_rule_and_compaction(
    tmp_path: Path, codex: bool
) -> None:
    repo = setup_mapped_repo(tmp_path)
    env = make_env(tmp_path)
    session = "codex-legacy" if codex else "claude-legacy"

    def prompt() -> None:
        payload: dict[str, object] = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": session,
            "cwd": str(repo),
            "prompt": "새 지시 작업 실행해라",
        }
        if codex:
            run_codex_guard(payload, env)
        else:
            run_exec_hook(payload, env)

    def bash(command: str) -> tuple[bool, str]:
        result = run_exec_hook(
            {
                "hook_event_name": "PreToolUse",
                "session_id": session,
                "cwd": str(repo),
                "tool_name": "Bash",
                "tool_input": {"command": command},
            },
            env,
            codex=codex,
        )
        return parse_decision(result.stdout)

    other = "th-rule.sh 'design/requirements.md:3-4 | 코디네이터는 지시서를 작성할 때 목표와 관문 명령을 반드시 명시해야 한다. | 이번 지시서에 목표와 관문 명령을 명시한다.'"
    policy = "th-rule.sh 'policy.md:3 | 장시간 실행되는 실험은 반드시 분리 실행 도구로 감싸서 시작해야 한다. | 이 실험을 지정된 도구로 분리 실행한다.'"
    job = "th-job-start.sh out -- bash run.sh"
    prompt()
    allowed, reason = bash(job)
    assert not allowed and "th-rule.sh" in reason and "policy.md" in reason
    assert bash("sed -n '3,4p' design/requirements.md")[0]
    assert bash(other)[0]
    allowed, reason = bash(job)
    assert not allowed and "policy.md" in reason
    assert bash("th-launch.sh --help")[0]
    assert bash("th-launch.sh out codex model medium wt")[0]
    assert bash("git commit -m test")[0]
    assert bash("sed -n '3p' policy.md")[0]
    assert bash(job)[0]
    subprocess.run(
        ["bash", str(JOURNAL_HOOK)],
        input=json.dumps({"source": "compact", "session_id": session}),
        text=True,
        capture_output=True,
        env=dict(env, CLAUDE_PROJECT_DIR=str(repo)),
        check=True,
    )
    prompt()
    assert bash("sed -n '3,4p' design/requirements.md")[0]
    assert bash(other)[0]
    assert not bash(job)[0]
    assert bash("sed -n '3p' policy.md")[0]
    assert bash(job)[0]
    prompt()
    assert bash(policy)[0]
    assert bash(job)[0]
