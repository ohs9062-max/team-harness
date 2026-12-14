"""Independent, conservative claim cross-checks using existing worker launches."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from datetime import timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

from team_harness.agent_models import AGY_DEFAULT_MODEL
from team_harness.observation_events import _append
from team_harness.observation_events import coordinator_workspace
from team_harness.session_route import th_session_key

if __package__:
    from .adoption_gate import record_receipt
    from .coordinator_zone import is_coordinator_zone
else:
    from adoption_gate import record_receipt  # pyright: ignore[reportMissingImports]
    import coordinator_zone as cz  # pyright: ignore[reportMissingImports]

    is_coordinator_zone = cz.is_coordinator_zone

ROOT = Path(__file__).resolve().parents[2]
NAMES = ("sol", "argon")
VALID = ("PASS", "FAIL", "INSUFFICIENT_EVIDENCE")


def now() -> datetime:
    return datetime.now(timezone.utc)


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def special_kind(mode: int) -> str:
    return next(
        (
            label
            for check, label in (
                (stat.S_ISFIFO, "fifo"),
                (stat.S_ISSOCK, "socket"),
                (stat.S_ISCHR, "character-device"),
                (stat.S_ISBLK, "block-device"),
            )
            if check(mode)
        ),
        "unknown",
    )


def adopt_digest(path: Path) -> str:
    """Hash the opened regular file, or describe the object observed instead."""
    try:
        fd = os.open(
            path,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError as exc:
        if exc.errno != errno.ELOOP:
            raise
        try:
            return "symlink:" + os.readlink(path)
        except OSError:
            return "special:changed"
    with os.fdopen(fd, "rb") as f:
        mode = os.fstat(f.fileno()).st_mode
        if not stat.S_ISREG(mode):
            return "special:" + special_kind(mode)
        h = hashlib.sha256()
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
        return h.hexdigest()


def files(path: Path) -> list[Path]:
    if path.is_symlink():
        raise ValueError(f"심볼릭 링크는 사용할 수 없습니다: {path}")
    if path.is_file():
        return [path]
    if not path.is_dir():
        raise ValueError(f"파일 또는 폴더가 없습니다: {path}")
    result = sorted(path.rglob("*"))
    if any(p.is_symlink() for p in result):
        raise ValueError(f"심볼릭 링크는 사용할 수 없습니다: {path}")
    return [p for p in result if p.is_file()]


def snapshot(path: Path) -> dict[str, str]:
    return {
        str(p.relative_to(path) if path.is_dir() else Path(".")): digest(p)
        for p in files(path)
    }


def git_state(repo: str) -> dict[str, str]:
    def run(*args: str) -> bytes:
        return subprocess.check_output(
            ["git", "-C", repo, *args], stderr=subprocess.PIPE
        )

    return {
        "head": run("rev-parse", "HEAD").decode().strip(),
        "status_sha256": hashlib.sha256(
            run("status", "--porcelain", "--untracked-files=no")
        ).hexdigest(),
    }


def manifest_path(folder: Path) -> Path:
    return folder / "crosscheck.json"


def load(folder: Path) -> dict:
    return json.loads(manifest_path(folder).read_text(encoding="utf-8"))


def copy_input(source: Path, destination: Path) -> None:
    if source.is_dir():
        shutil.copytree(source, destination)
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


def make_brief(folder: Path, data: dict, name: str) -> str:
    own = folder / name
    evidence = "\n".join(f"- evidence/{item['copy']}" for item in data["evidence"])
    sources = "\n".join(
        f"- {('source/' + item['copy']) if item['copy'] else item['path']}"
        for item in data["source"]
    )
    return f"""---
kind: research
task_key: crosscheck_{name}
follow_up: short
allow_paths:
  - {own / "VERDICT.md"}
  - {own / "STATUS"}
  - {own / "WORKLOG.md"}
  - {own / "DONE"}
  - {own / "FAILED"}
---
# 결론 반증 검토
너의 역할은 결론을 지지하는 것이 아니라 틀렸을 가능성을 찾는 것이다. 코드를 고치지 않는다. 작업 트리 전체와 이 작업 폴더 쓰기 허용은 기본 범위이나 이 지시서는 VERDICT.md와 작업 기록만 쓰도록 제한한다.

## 읽을 문서
- 아래 증거 전부와 필요시 명시된 원본. 다른 작업 폴더는 읽지 않는다.
{evidence}

## 검토할 결론
{data["claim"]}

## 성공 기준
{data["criteria"]}

## 원본 위치
{sources}

## 검토 방법
원본에서 직접 반례, 논리 오류, 누락 조건과 인과관계를 조사하고 증거 선별 누락 여부를 살펴라. 수치는 직접 계산하라. 반례가 없다는 이유만으로 PASS하지 않는다.

결론·원문·REPORT에 재현 또는 테스트 명령이 있으면 직접 실행한다. 실행 방법·격리 방식은 대상 저장소의 AGENTS.md/CLAUDE.md 규칙을 따른다(예: team-harness는 `bash scripts/th-test.sh`, 맨 `uv run pytest` 금지). 실제 사용자 상태(HOME·inbox·DB)를 바꾸는 명령은 격리 환경에서만 실행한다. VERDICT.md에 `$ 명령` 줄과 통과 수·rc 등 출력 핵심만 인용하고, 실행하지 못하면 이유를 적고 PASS 대신 INSUFFICIENT_EVIDENCE로 판정한다.

## 기대 산출물
- `VERDICT.md`: 근거로 뒷받침되는 사실, 근거가 부족한 주장, 실제로 발견한 반례, 추가 확인이 필요한 항목, 증거 선별 누락 여부 순으로 작성한다. 마지막 비어 있지 않은 줄은 정확히 VERDICT: PASS, VERDICT: FAIL, VERDICT: INSUFFICIENT_EVIDENCE 중 하나다.

## 검수
```bash
test -s VERDICT.md
```
"""


def _valid_record_json(path: Path) -> bool:
    try:
        if path.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
            return False
        json.loads(path.read_text())
        return True
    except (OSError, UnicodeError, ValueError):
        return False


def _record_event_id(path: Path) -> str | None:
    """Read an event identifier only from a regular, non-symlink file."""
    try:
        if path.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
            return None
        data = json.loads(path.read_text())
        event_id = data.get("event_id") if isinstance(data, dict) else None
        return event_id if isinstance(event_id, str) and event_id else None
    except (OSError, UnicodeError, ValueError):
        return None


def adopt_snapshot(path: Path, task: Path) -> dict[str, str]:
    """Freeze input files while excluding the verifier and harness bookkeeping."""
    ignored = {
        ".git",
        ".venv",
        ".claude",
        ".th_adopt",
        "__pycache__",
        ".team-harness",
        ".th_docs",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "node_modules",
        ".next",
    }
    volatile = {
        "STATUS",
        "WORKLOG.md",
        "DONE",
        "FAILED",
        "VERIFIED",
        "VERIFY_NONE",
        "VERIFY_FAILED",
        "digest.md",
        "verify_result.json",
        "verify_result.txt",
        ".auto_continue.lock",
    }
    if path.is_file():
        return {".": adopt_digest(path)}
    if not path.is_dir():
        raise ValueError(f"파일 또는 폴더가 없습니다: {path}")
    result: dict[str, str] = {}
    worktrees = {p for p in (path, *path.parents) if (p / ".git").exists()}
    for root, dirs, names in os.walk(path, followlinks=False):
        base = Path(root)
        if (base / ".git").exists():
            worktrees.add(base)
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in ignored
            and not (base == task and re.fullmatch(r"\.th_adopt\.prev-[1-9][0-9]*", d))
            and (d != "_outputs" or base.is_relative_to(task))
        )
        for name in list(dirs):
            p = base / name
            if p.is_symlink():
                result[str(p.relative_to(path))] = "symlink:" + os.readlink(p)
                dirs.remove(name)
        event_ids = {
            event_id
            for marker in (".th_exec_event", ".th_job_exec_event")
            if (event_id := _record_event_id(base / marker)) is not None
        }
        for name in sorted(names):
            p = base / name
            if name in volatile and any(base.is_relative_to(w) for w in worktrees):
                continue
            if p.is_symlink():
                result[str(p.relative_to(path))] = "symlink:" + os.readlink(p)
                continue
            if p.parent == task and (
                name in volatile
                or name.startswith(".th_")
                or name.endswith(".pid")
                or name.endswith(".log")
            ):
                continue
            mode = os.lstat(p).st_mode
            # Only names actually written by the harness are bookkeeping. In
            # particular, arbitrary .th_* names and logs remain evidence.
            harness_record = name in {
                "exec_failure_evidence.json",
                ".th_job_completed",
                ".th_daemon.done",
                ".th_daemon.failed",
                ".th_daemon.dead",
                ".th_daemon.stall",
                ".th_daemon.settled",
                ".th_daemon.verify_notice",
                ".th_daemon.user_stopped",
                ".th_daemon.auto_continue",
                ".th_daemon.done_wait",
                ".th_daemon.kill_deferred",
                ".th_daemon.long_wait",
                ".th_daemon.quota",
                ".th_daemon.worker_terminated",
                ".th_auto_adopt",
                ".th_auto_adopt_quota",
                ".th_auto_adopt_decision.json",
                ".th_context.json",
                ".th_coordinator.json",
                ".th_distinct_job_seen",
                ".th_done_terminated",
                ".th_done_terminate.lock",
                ".th_exec_event",
                ".th_exec_event.json",
                ".th_job_detached",
                ".th_job_exec_event",
                ".th_job_only",
                ".th_job_supervisor",
                ".th_launch_env",
                ".th_launch.lock",
                ".th_long_wait_status",
                ".th_owner",
                ".th_rollover_failure",
                ".th_session",
                ".th_session_agent",
                ".th_sig",
                ".th_taken_over",
                ".th_verify.lock",
                ".th_verify_output.txt",
                ".th_verify_script.json",
                ".th_wait_tracker.json",
                ".th_watch.stall",
                ".th_workers_file",
                ".th_worktree",
                ".th_digest.done",
                ".th_digest.failed",
                ".th_notified.dead",
                ".th_notified.done",
                ".th_notified.failed",
                "worker.pid",
                "job.pid",
            } or bool(
                re.fullmatch(
                    r"\.th_(?:daemon|notified)\.handoff_(?:wait|stall)\.(?:[0-9]+|unknown)",
                    name,
                )
                or re.fullmatch(
                    r"\.th_(?:job_exec_event|inbox_delivered)\.[a-f0-9-]{32,36}", name
                )
                or re.fullmatch(r"\.th_failure_[a-f0-9]{64}", name)
            )
            if stat.S_ISREG(mode) and harness_record and base.is_relative_to(task):
                if base == task and name == "exec_failure_evidence.json":
                    continue
                if base != task and event_ids:
                    if name in {
                        ".th_exec_event",
                        ".th_job_exec_event",
                        "exec_failure_evidence.json",
                    }:
                        if _record_event_id(p) in event_ids:
                            continue
                    elif name.endswith(".json") or name.startswith(
                        ".th_job_exec_event."
                    ):
                        if _valid_record_json(p):
                            continue
                    else:
                        continue
            if not stat.S_ISREG(mode):
                result[str(p.relative_to(path))] = "special:" + special_kind(mode)
            else:
                result[str(p.relative_to(path))] = adopt_digest(p)
    return result


def adopt_worker_key(target: Path, name: str) -> str:
    """Identify a verifier by its role and canonical target folder."""
    path_hash = hashlib.sha256(os.fsencode(target.resolve())).hexdigest()[:8]
    return f"adopt_{name}_{path_hash}"


def adopt_brief(folder: Path, data: dict, name: str) -> str:
    own = folder / name
    sources = "\n".join(
        f"- {own / 'source' / item['copy'] if item['copy'] else item['path']}"
        for item in data["source"]
    )
    omitted = [
        f"- {item['copy']}/{path}: {value.removeprefix('symlink:')}"
        for item in data["source"]
        if item["copy"]
        for path, value in item["hashes"].items()
        if value.startswith("symlink:")
    ]
    omitted_text = "\n".join(omitted[:20])
    if len(omitted) > 20:
        omitted_text += f"\n- 그 외 {len(omitted) - 20}개"
    if omitted_text:
        omitted_text = (
            f"\n## 사본에서 제외된 심볼릭 링크 (경로: 대상)\n{omitted_text}\n"
        )
    return f"""---
kind: research
task_key: {adopt_worker_key(Path(data["task"]), name)}
follow_up: short
context_budget: 60000
allow_paths:
  - {data["task"]}
  - {own / "VERDICT.md"}
  - {own / "STATUS"}
  - {own / "WORKLOG.md"}
  - {own / "DONE"}
  - {own / "FAILED"}
---
# 독립 채택 검증
결론을 반증할 가능성을 조사한다. 원문과 원본을 보고 판정 기준을 스스로 세워 VERDICT.md 앞부분에 적는다. 필요한 파일과 구간만 읽고 15분 안에 마친다. 코드를 수정하지 않는다.

## 작업 요청 원문
원문 사본을 읽는다: {own / "source" / "original-task.md"}

## 결론
{data["claim"]}

## 산출물 작업 폴더
{data["task"]}

## 원본 위치
{sources}
{omitted_text}

결론·원문·REPORT에 재현 또는 테스트 명령이 있으면 직접 실행한다. 실행 방법·격리 방식은 대상 저장소의 AGENTS.md/CLAUDE.md 규칙을 따른다(예: team-harness는 `bash scripts/th-test.sh`, 맨 `uv run pytest` 금지). 실제 사용자 상태(HOME·inbox·DB)를 바꾸는 명령은 격리 환경에서만 실행한다. VERDICT.md에 `$ 명령` 줄과 통과 수·rc 등 출력 핵심만 인용하고, 실행하지 못하면 이유를 적고 PASS 대신 INSUFFICIENT_EVIDENCE로 판정한다.

## 기대 산출물
- VERDICT.md는 한국어로 쓴다. 끝의 두 줄은 한글 `반례: …`와 `VERDICT: …`이며 번역하지 않는다.
- VERDICT.md는 40줄 이내이며 마지막 두 줄을 다음 형식으로 쓴다. 마지막 줄은 PASS, FAIL, INSUFFICIENT_EVIDENCE 중 하나만 선택한다.
반례: <한 줄 또는 없음>
VERDICT: PASS|FAIL|INSUFFICIENT_EVIDENCE

## 검수
```bash
test -s VERDICT.md
```
"""


def launch_failure_reason(path: Path) -> str:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return next(
        (line.strip() for line in lines if "error:" in line.lower()),
        next(
            (
                line.strip()
                for line in lines
                if line.strip() and not line.startswith("rc=")
            ),
            "시작 실패",
        ),
    )


def report_launch_failures(folder: Path, names: Sequence[str]) -> int:
    failures = [
        folder / name / "LAUNCH_FAILED"
        for name in names
        if (folder / name / "LAUNCH_FAILED").is_file()
    ]
    for path in failures:
        print(
            f"검증 워커 시작 실패: {launch_failure_reason(path)} — {path}",
            file=sys.stderr,
        )
    return 1 if len(failures) == len(names) else 0


def _valid_workspace_candidate(raw: str) -> str | None:
    value = raw.strip()
    if not value:
        return None
    path = Path(value).expanduser()
    if path.is_dir():
        return str(path.resolve())
    if not path.exists():
        normalized = coordinator_workspace(str(path))
        if Path(normalized).is_dir():
            return str(Path(normalized).resolve())
        return str(path.resolve())
    normalized = coordinator_workspace(str(path.resolve()))
    if Path(normalized).is_dir():
        return str(Path(normalized).resolve())
    return None


def crosscheck_owner(task: Path) -> str:
    owner_file = task / ".th_owner"
    if owner_file.is_file():
        candidate = _valid_workspace_candidate(
            owner_file.read_text(encoding="utf-8", errors="replace")
        )
        if candidate:
            return candidate
    env_workspace = os.environ.get("TH_WORKSPACE", "")
    if env_workspace:
        candidate = _valid_workspace_candidate(env_workspace)
        if candidate:
            return candidate
    resolved = coordinator_workspace(str(task))
    path = Path(resolved)
    if path.exists() and not path.is_dir():
        return str(path.resolve().parent)
    return resolved


def adopt_history(task: Path) -> list[tuple[str, str]]:
    history = []
    folders = sorted(
        p
        for p in task.iterdir()
        if re.fullmatch(r"\.th_adopt\.prev-[1-9][0-9]*", p.name)
    )
    folders.append(task / ".th_adopt")
    for folder in folders:
        if not folder.is_dir():
            continue
        try:
            data = load(folder)
            verdicts = []
            for name in data.get("names", NAMES):
                own = folder / name
                if (own / "LAUNCH_FAILED").exists() or not (own / "DONE").is_file():
                    continue
                verdict = read_verdict(own, adopted=data.get("mode") == "adopt")
                if verdict:
                    verdicts.append(verdict[0])
            if verdicts:
                history.append((folder.name, "/".join(verdicts)))
        except (OSError, ValueError, KeyError, TypeError, UnicodeError, OverflowError):
            continue
    return history


def adopt(args: argparse.Namespace) -> int:
    task = Path(args.folder).expanduser().resolve()
    try:
        task_text = (task / "task.md").read_text(encoding="utf-8")
    except FileNotFoundError:
        if not getattr(args, "allow_missing_task", False):
            raise
        task_text = (
            "원본 task.md가 없습니다. 실행 사건과 원본 로그에서 조사를 시작하세요.\n"
        )
    claim = args.claim.strip()
    if not claim or "\n" in claim or "\r" in claim:
        raise ValueError("결론은 비어 있지 않은 한 줄이어야 합니다")
    if args.source:
        sources = [Path(p).expanduser().resolve() for p in args.source]
    else:
        root = subprocess.check_output(
            ["git", "-C", str(task), "rev-parse", "--show-toplevel"],
            text=True,
            stderr=subprocess.PIPE,
        ).strip()
        sources = [Path(root).resolve()]
    folder = task / ".th_adopt"
    history = adopt_history(task)
    approval = getattr(args, "user_approved", None)
    if approval is not None and not approval.strip():
        raise ValueError("--user-approved에는 사용자 승인 내용이 필요합니다")
    if len(history) >= 2 and not approval:
        detail = ", ".join(f"{name}: {verdict}" for name, verdict in history)
        _append(
            crosscheck_owner(task),
            th_session_key(os.environ) or "default",
            f"채택 판단 요청 — 사용자 | {task} | 판정 이력: {detail}",
        )
        print(
            f"같은 작업 독립 검증 2회 상한 — 사용자 판단 필요: {task}", file=sys.stderr
        )
        return 2
    if folder.exists():
        try:
            previous = load(folder)
            blocked = (folder / "adoption.json").exists() or previous.get("launching")
            if not blocked:
                blocked = any(
                    alive(folder / name / "worker.pid") for name in previous["names"]
                )
            if not blocked:
                _, blocked = evaluate(folder, previous)
        except (OSError, ValueError, KeyError, TypeError):
            blocked = True
        if blocked:
            raise ValueError(f"기존 채택 검증이 있습니다: {folder}")
    worker = getattr(args, "worker", "codex")
    if worker not in {"codex", "agy"} or (args.two and worker != "codex"):
        raise ValueError(
            "--worker supports codex|agy for a single verifier; --two uses the existing pair"
        )
    names = list(NAMES) if args.two else (["agy"] if worker == "agy" else ["terra"])
    if folder.exists():
        number = 1
        while (task / f".th_adopt.prev-{number}").exists():
            number += 1
        archive = task / f".th_adopt.prev-{number}"
        folder.rename(archive)
        print(f"이전 채택 검증을 보존: {archive}", file=sys.stderr)
    evidence = [{"path": str(task), "copy": "", "hashes": adopt_snapshot(task, task)}]
    source_data = [
        {
            "path": str(p),
            "copy": f"{i:03d}-{p.name}"
            if any(
                is_coordinator_zone(p, workspace=ROOT, output_dir=folder / name)
                for name in names
            )
            else "",
            "hashes": adopt_snapshot(p, task),
        }
        for i, p in enumerate(sources)
    ]
    copy_bytes = sum(
        (p if rel == "." else p / rel).stat().st_size
        for p, item in zip(sources, source_data, strict=True)
        if item["copy"]
        for rel, value in item["hashes"].items()
        if not value.startswith("symlink:")
    ) * len(names)
    limit = float(os.environ.get("TH_CROSSCHECK_MAX_MB", "50")) * 1024 * 1024
    if copy_bytes > limit:
        raise ValueError(f"복사 크기 초과: {copy_bytes} > {int(limit)} bytes")
    data = {
        "mode": "adopt",
        "task": str(task),
        "task_text": task_text,
        "claim": claim,
        "names": names,
        "evidence": evidence,
        "source": source_data,
        "started": now().isoformat(),
        "repo": str(sources[0]) if not args.source else None,
        "repo_state": None,
        "launching": True,
        "models": {
            "terra": os.environ.get("TH_ADOPT_MODEL", "gpt-6.1-terra"),
            "agy": os.environ.get("TH_ADOPT_MODEL", AGY_DEFAULT_MODEL),
            "sol": os.environ.get("TH_CROSSCHECK_SOL_MODEL", "gpt-6.1-sol"),
            "argon": os.environ.get(
                "TH_CROSSCHECK_ARGON_MODEL", "gemini-4-argon-medium"
            ),
        },
    }
    if approval is not None:
        data["user_approved"] = approval
    folder.mkdir()
    for name in names:
        own = folder / name
        own.mkdir()
        for source, item in zip(sources, source_data, strict=True):
            if not item["copy"]:
                continue
            target = own / "source" / item["copy"]
            if source.is_dir():
                target.mkdir(parents=True)
            for rel, value in item["hashes"].items():
                if value.startswith("symlink:"):
                    continue
                copy_input(
                    source if rel == "." else source / rel,
                    target if rel == "." else target / rel,
                )
        original = own / "source" / "original-task.md"
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_text(task_text, encoding="utf-8")
        (own / "task.md").write_text(adopt_brief(folder, data, name), encoding="utf-8")
    (folder / "evidence.sha256").write_text(
        json.dumps(evidence, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    data["evidence_manifest_hash"] = digest(folder / "evidence.sha256")
    if data["repo"]:
        data["repo_state"] = git_state(data["repo"])
    manifest_path(folder).write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    workspace = crosscheck_owner(task)
    try:
        from team_harness.state_recall import topic_recall

        recalled = topic_recall(
            workspace, f"{claim} {task.name}", str(task), report_failure=True
        )
        if recalled:
            print("\n".join(recalled), file=sys.stderr)
    except Exception:
        pass

    def launch(name: str) -> None:
        env = os.environ.copy()
        env["TH_WORKSPACE"] = workspace
        env.pop("TH_BRIEF_OK", None)
        env.pop("TH_IGNORE_BUDGET", None)
        env["TH_CODEX_REASON"] = env["TH_HIGH_REASON"] = "independent claim crosscheck"
        env["TH_ADOPT_TIMEOUT_SEC"] = "900"
        own = folder / name
        try:
            result = subprocess.run(
                [
                    str(ROOT / "scripts/th-launch.sh"),
                    str(own),
                    "agy" if name in {"argon", "agy"} else "codex",
                    data["models"][name],
                    "medium",
                    str(own),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode:
                output = f"rc={result.returncode}\n{result.stdout}{result.stderr}"
                (own / "LAUNCH_FAILED").write_text(output, encoding="utf-8")
                if (
                    getattr(args, "automatic", False)
                    and result.returncode == 4
                    and "동시 실행" in output
                    and "상한" in output
                ):
                    from team_harness.auto_adopt import mark_pending

                    mark_pending(task, folder, name, args.attempt_identity)
        except OSError as exc:
            (own / "LAUNCH_FAILED").write_text(str(exc), encoding="utf-8")

    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        list(pool.map(launch, names))
    data["launching"] = False
    temp = folder / "crosscheck.json.tmp"
    temp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temp.replace(manifest_path(folder))
    watch = Path(
        os.environ.get("TH_WATCH_DIR", str(Path.home() / ".team-harness/watch"))
    )
    watch.mkdir(parents=True, exist_ok=True)
    with (watch / "tasks.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        registry = watch / "tasks.txt"
        registered = (
            registry.read_text(encoding="utf-8").splitlines()
            if registry.exists()
            else []
        )
        with registry.open("a", encoding="utf-8") as out:
            for name in names:
                own = folder / name
                owner = own / ".th_owner"
                if not owner.exists():
                    owner.write_text(workspace + "\n", encoding="utf-8")
                if str(own) not in registered:
                    out.write(str(own) + "\n")
    if os.environ.get("TH_NO_DAEMON", "0") != "1":
        start_daemon = False
        with (watch / "watchd.lock").open("a") as daemon_lock:
            try:
                fcntl.flock(daemon_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                start_daemon = True
        if start_daemon:
            subprocess.Popen(
                [str(ROOT / "scripts/th-watchd.sh")],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    print(folder)
    return report_launch_failures(folder, names)


def start(args: argparse.Namespace) -> int:
    folder = Path(args.folder).expanduser().resolve()
    if folder.exists() and any(folder.iterdir()):
        raise ValueError(f"대상 폴더가 비어 있지 않습니다: {folder}")
    evidence = [Path(x).expanduser().resolve() for x in args.evidence]
    sources = [Path(x).expanduser().resolve() for x in args.source]
    claim = Path(args.claim).read_text(encoding="utf-8")
    criteria = Path(args.criteria).read_text(encoding="utf-8")
    ev = [
        {"path": str(p), "copy": f"{i:03d}-{p.name}", "hashes": snapshot(p)}
        for i, p in enumerate(evidence)
    ]
    source_data = []
    for i, p in enumerate(sources):
        hashes = snapshot(p)
        restricted = any(
            is_coordinator_zone(f, workspace=ROOT, output_dir=folder / name)
            for name in NAMES
            for f in files(p)
        )
        source_data.append(
            {
                "path": str(p),
                "copy": f"{i:03d}-{p.name}" if restricted else "",
                "hashes": hashes,
            }
        )
    total = 2 * sum(p.stat().st_size for p in evidence for p in files(p))
    total += 2 * sum(
        f.stat().st_size
        for p, item in zip(sources, source_data, strict=True)
        if item["copy"]
        for f in files(p)
    )
    limit = float(os.environ.get("TH_CROSSCHECK_MAX_MB", "50")) * 1024 * 1024
    if total > limit:
        raise ValueError(f"복사 크기 초과: {total} > {int(limit)} bytes")
    fingerprint = hashlib.sha256(
        json.dumps(
            [claim, [x["hashes"] for x in ev]], ensure_ascii=False, sort_keys=True
        ).encode()
    ).hexdigest()
    if not args.force and folder.parent.exists():
        for existing in folder.parent.iterdir():
            try:
                if (
                    existing != folder
                    and load(existing).get("fingerprint") == fingerprint
                ):
                    raise ValueError(f"동일 결론과 증거의 기존 검증: {existing}")
            except (OSError, json.JSONDecodeError, NotADirectoryError):
                continue
    folder.mkdir(parents=True, exist_ok=True)
    data = {
        "claim": claim,
        "criteria": criteria,
        "evidence": ev,
        "source": source_data,
        "fingerprint": fingerprint,
        "started": now().isoformat(),
        "repo": str(Path(args.repo).resolve()) if args.repo else None,
        "models": {
            "sol": os.environ.get("TH_CROSSCHECK_SOL_MODEL", "gpt-6.1-sol"),
            "argon": os.environ.get(
                "TH_CROSSCHECK_ARGON_MODEL", "gemini-4-argon-medium"
            ),
        },
    }
    for name in NAMES:
        own = folder / name
        own.mkdir()
        for p, item in zip(evidence, ev, strict=True):
            copy_input(p, own / "evidence" / item["copy"])
        for p, item in zip(sources, source_data, strict=True):
            if item["copy"]:
                copy_input(p, own / "source" / item["copy"])
        (own / "task.md").write_text(make_brief(folder, data, name), encoding="utf-8")
    lines = []
    for item in ev:
        for rel, sha in item["hashes"].items():
            lines.append(f"{sha}  {item['copy']}{'/' + rel if rel != '.' else ''}")
    (folder / "evidence.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")
    data["evidence_manifest_hash"] = digest(folder / "evidence.sha256")
    data["repo_state"] = git_state(data["repo"]) if data["repo"] else None
    manifest_path(folder).write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    workspace = crosscheck_owner(folder)

    def launch(name: str) -> None:
        env = os.environ.copy()
        env["TH_WORKSPACE"] = workspace
        env.pop("TH_BRIEF_OK", None)
        env.pop("TH_IGNORE_BUDGET", None)
        env["TH_CODEX_REASON"] = "independent claim crosscheck"
        env["TH_HIGH_REASON"] = "independent claim crosscheck"
        worker = "codex" if name == "sol" else "agy"
        effort = os.environ.get(f"TH_CROSSCHECK_{name.upper()}_EFFORT", "medium")
        own = folder / name
        try:
            result = subprocess.run(
                [
                    str(ROOT / "scripts/th-launch.sh"),
                    str(own),
                    worker,
                    data["models"][name],
                    effort,
                    str(own),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode:
                (own / "LAUNCH_FAILED").write_text(
                    f"rc={result.returncode}\n{result.stdout}{result.stderr}",
                    encoding="utf-8",
                )
        except OSError as exc:
            (own / "LAUNCH_FAILED").write_text(str(exc), encoding="utf-8")

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(launch, NAMES))
    return report_launch_failures(folder, NAMES)


def changed(path: Path, expected: dict[str, str]) -> bool:
    try:
        return snapshot(path) != expected
    except (OSError, ValueError):
        return True


def alive(path: Path) -> bool:
    try:
        pid = int(path.read_text().strip())
        if pid <= 0:
            return False
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat")
        return (
            not stat.exists()
            or stat.read_text().split(") ", 1)[1].startswith("Z") is False
        )
    except (OSError, ValueError, IndexError):
        return False


def read_verdict(own: Path, *, adopted: bool = True) -> tuple[str, str] | None:
    """Read the recorded judgment without granting it evidence validity."""
    try:
        lines = (own / "VERDICT.md").read_text(encoding="utf-8").splitlines()
        last = next(line for line in reversed(lines) if line.strip())
        match = re.fullmatch(r"VERDICT: (PASS|FAIL|INSUFFICIENT_EVIDENCE)", last)
        if adopted and (
            len(lines) > 40
            or len(lines) < 2
            or not re.fullmatch(r"반례: \S.*", lines[-2])
            or lines[-1] != last
        ):
            return None
        if match:
            counter = lines[-2].removeprefix("반례: ").strip() if adopted else ""
            return match.group(1), counter
    except (OSError, UnicodeError, StopIteration):
        pass
    return None


def evaluate(folder: Path, data: dict) -> tuple[dict[str, tuple[str, str]], bool]:
    common = []
    adopted = data.get("mode") == "adopt"
    try:
        if digest(folder / "evidence.sha256") != data["evidence_manifest_hash"]:
            common.append("증거 해시 목록 변경")
    except OSError:
        common.append("증거 해시 목록 없음")
    for item in data["evidence"]:
        if (
            adopt_changed(Path(item["path"]), data)
            if adopted
            else changed(Path(item["path"]), item["hashes"])
        ):
            common.append(f"원본 증거 변경: {item['path']}")
    for item in data["source"]:
        if (
            adopt_changed(Path(item["path"]), data)
            if adopted
            else changed(Path(item["path"]), item["hashes"])
        ):
            common.append(f"원본 변경: {item['path']}")
    if data["repo"]:
        try:
            if git_state(data["repo"]) != data["repo_state"]:
                common.append("저장소 HEAD 또는 작업 트리 상태 변경")
        except subprocess.CalledProcessError:
            common.append("저장소 상태 확인 실패")
    timeout = (
        15 if adopted else float(os.environ.get("TH_CROSSCHECK_TIMEOUT_MIN", "30"))
    ) * 60
    started = datetime.fromisoformat(data["started"]).timestamp()
    current = now().timestamp()
    results: dict[str, tuple[str, str]] = {}
    pending = False
    for name in data.get("names", NAMES):
        own = folder / name
        reasons = common.copy()
        if adopted and (folder / ".admission_pending").exists():
            results[name] = ("RUNNING", "동시 실행 상한 대기")
            pending = True
            continue
        for kind in ("evidence", "source"):
            for item in data[kind]:
                copy_changed = False
                if item["copy"]:
                    copy_path = own / kind / item["copy"]
                    if adopted:
                        try:
                            copy_changed = adopt_snapshot(
                                copy_path, Path(data["task"])
                            ) != {
                                rel: value
                                for rel, value in item["hashes"].items()
                                if not value.startswith("symlink:")
                            }
                        except (OSError, ValueError):
                            copy_changed = True
                    else:
                        copy_changed = changed(copy_path, item["hashes"])
                if copy_changed:
                    reasons.append(f"{kind} 복사본 변경: {item['copy']}")
        if (own / "LAUNCH_FAILED").exists():
            reasons.append("LAUNCH_FAILED")
        if (own / "FAILED").exists():
            reasons.append("FAILED")
        done_path = own / "DONE"
        done = done_path.is_file()
        finished = done_path.stat().st_mtime if done else current
        if done:
            try:
                finished = max(finished, (own / "VERDICT.md").stat().st_mtime)
            except OSError:
                pass  # The existing verdict validation handles missing files.
        if finished - started > timeout:
            reasons.append("시간 초과")
        if not done and not alive(own / "worker.pid"):
            reasons.append("DONE 없이 프로세스 종료")
        if reasons:
            results[name] = ("UNAVAILABLE", "; ".join(reasons))
        elif not done:
            results[name] = ("RUNNING", "실행 중")
            pending = True
        else:
            observed = read_verdict(own, adopted=adopted)
            results[name] = (
                (observed[0], "완료")
                if observed
                else ("UNAVAILABLE", "마지막 판정 줄이 유효하지 않음")
            )
    return results, pending


def adopt_changed(path: Path, data: dict) -> bool:
    try:
        expected = next(
            item["hashes"]
            for item in data["evidence"] + data["source"]
            if item["path"] == str(path)
        )
        return adopt_snapshot(path, Path(data["task"])) != expected
    except (OSError, ValueError, StopIteration):
        return True


def verdict(folder: Path) -> tuple[int, dict[str, tuple[str, str]], dict]:
    # Serialize observation with the report/receipt pair written by decide.
    with (folder / ".decision.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _verdict(folder)


def _verdict(
    folder: Path, *, write_report: bool = True
) -> tuple[int, dict[str, tuple[str, str]], dict]:
    data = load(folder)
    results, pending = evaluate(folder, data)
    names = data.get("names", NAMES)
    accepted = all(results[name][0] == "PASS" for name in names)
    rc = 3 if pending else (0 if accepted else 1)
    # A receipt freezes the report, including its timestamp and repository
    # state. Queries still return the current evaluation without changing the
    # evidence for a past decision. Only an explicit new decision replaces it.
    if write_report and not (folder / "adoption.json").exists():
        _write_report(folder, results, data, rc)
    return rc, results, data


def _write_report(
    folder: Path, results: dict[str, tuple[str, str]], data: dict, rc: int
) -> None:
    result_lines = "\n".join(
        f"- {name} ({data['models'][name]}): {results[name][0]} — {results[name][1]}; {folder / name / 'VERDICT.md'}"
        for name in data.get("names", NAMES)
    )
    report = f"# 독립 반증 검증\n\n대상: {data['claim'].strip()}\n\n시각: {now().isoformat()}\n\n증거 해시: {data['evidence_manifest_hash']}\n\n{result_lines}\n\n종합: {'실행 중' if rc == 3 else '채택 가능' if rc == 0 else '채택 보류'}\n\n코디네이터가 근거를 원본과 대조해야 함. 각 VERDICT.md의 반례와 미해결 항목을 확인한다.\n"
    output = folder / "CROSSCHECK.md"
    # Preserve decisions already appended across repeated checks.
    if output.exists():
        prior = output.read_text(encoding="utf-8")
        marker = "\n## 코디네이터 결정\n"
        if marker in prior:
            report += marker + prior.split(marker, 1)[1]
    output.write_text(report, encoding="utf-8")


def notification(folder: Path) -> int:
    data = load(folder)
    if (
        data.get("mode") != "adopt"
        or data.get("launching")
        or (folder / ".admission_pending").exists()
        or (folder / ".admission_cancelled").exists()
    ):
        return 3
    elapsed = (now() - datetime.fromisoformat(data["started"])).total_seconds()
    if elapsed <= 900 and any(
        not any(
            (folder / name / marker).exists()
            for marker in ("DONE", "FAILED", "LAUNCH_FAILED")
        )
        and alive(folder / name / "worker.pid")
        for name in data["names"]
    ):
        return 3
    rc, results, data = verdict(folder)
    if rc == 3:
        return 3
    observed = {name: read_verdict(folder / name) for name in results}
    label = (
        "PASS"
        if rc == 0
        else "FAIL"
        if any(v and v[0] == "FAIL" for v in observed.values())
        else "보류"
    )
    details = []
    counterexamples = []
    for name, (result, reason) in results.items():
        recorded = observed[name]
        if recorded is None:
            detail = f"{name}: 검증 실패(판정 없음): {reason}; VERDICT.md 없음 또는 형식 오류"
        else:
            judgment, counter = recorded
            detail = f"{name}: VERDICT: {judgment}; 반례: {counter[:300]}"
            if counter != "없음":
                counterexamples.append(counter)
        if result == "UNAVAILABLE":
            detail += f"; UNAVAILABLE — {reason}"
        failure = folder / name / "LAUNCH_FAILED"
        if failure.is_file():
            detail += f"; 검증 워커 시작 실패: {launch_failure_reason(failure)}"
        details.append(detail)
    # Absence of a readable verdict cannot establish absence of counterexamples.
    counter = " / ".join(counterexamples) or (
        "없음" if all(observed.values()) else "판정 없음"
    )
    print(
        f"채택 검증 {label} — {data['claim'][:40]} — 반례: {counter[:300]}"
        f" — {' / '.join(details)}"
    )
    return 0


def decide(args: argparse.Namespace) -> int:
    folder = Path(args.folder).resolve()
    with (folder / ".decision.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _decide(args, folder)


def _decide(args: argparse.Namespace, folder: Path) -> int:
    rc, results, data = _verdict(folder, write_report=False)
    if rc == 3:
        raise ValueError("검증 실행 중에는 결정할 수 없습니다")
    if args.adopt and rc != 0 and not (args.override_reason or "").strip():
        raise ValueError("채택 보류를 채택하려면 --override-reason이 필요합니다")
    if not args.reason.strip():
        raise ValueError("결정 이유가 필요합니다")
    details = []
    for name in data.get("names", NAMES):
        path = folder / name / "VERDICT.md"
        text = path.read_text(encoding="utf-8") if path.is_file() else "결과 없음"
        details.append(
            f"### {name}: {results[name][0]} ({data['models'][name]})\n경로: {path}\n\n{text}"
        )
    previous = {
        path: path.read_bytes() if path.exists() else None
        for path in (folder / "CROSSCHECK.md", folder / "adoption.json")
    }
    try:
        _write_report(folder, results, data, rc)
        with (folder / "CROSSCHECK.md").open("a", encoding="utf-8") as f:
            f.write(
                f"\n## 코디네이터 결정\n시각: {now().isoformat()}\n결정: {'채택' if args.adopt else '기각'}\n이유: {args.reason}\n"
            )
            if args.override_reason:
                f.write(f"보류 override 이유: {args.override_reason}\n")
            f.write(
                "\n반례와 미해결 항목 (검증자 보고 원문):\n\n"
                + "\n\n".join(details)
                + "\n"
            )
        record_receipt(folder, data, args.adopt, args.override_reason)
    except Exception:
        # The receipt uses an atomic replace, but the report and receipt cannot
        # be replaced together. Restore both after a handled write failure.
        # A crash or failed rollback leaves mismatched hashes rejected by the
        # adoption gate rather than silently accepting incomplete evidence.
        for path, content in previous.items():
            if content is None:
                path.unlink(missing_ok=True)
            elif not path.exists() or path.read_bytes() != content:
                temporary = path.with_name(f".{path.name}.rollback")
                temporary.write_bytes(content)
                temporary.replace(path)
        raise
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("start")
    p.add_argument("folder")
    p.add_argument("--claim", required=True)
    p.add_argument("--criteria", required=True)
    p.add_argument("--evidence", nargs="+", required=True)
    p.add_argument("--source", nargs="+", required=True)
    p.add_argument("--repo")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("adopt")
    p.add_argument("folder")
    p.add_argument("claim")
    p.add_argument("--source", nargs="+", action="extend", default=[])
    p.add_argument("--two", action="store_true")
    p.add_argument("--worker", choices=("codex", "agy"), default="codex")
    p.add_argument("--user-approved")
    p = sub.add_parser("verdict")
    p.add_argument("folder")
    p = sub.add_parser("notify")
    p.add_argument("folder")
    p = sub.add_parser("decide")
    p.add_argument("folder")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--adopt", action="store_true")
    group.add_argument("--reject", action="store_true")
    p.add_argument("--reason", required=True)
    p.add_argument("--override-reason")
    args = parser.parse_args()
    try:
        if args.action == "start":
            return start(args)
        if args.action == "adopt":
            return adopt(args)
        if args.action == "verdict":
            return verdict(Path(args.folder).resolve())[0]
        if args.action == "notify":
            return notification(Path(args.folder).resolve())
        return decide(args)
    except (
        ValueError,
        OSError,
        subprocess.CalledProcessError,
        json.JSONDecodeError,
    ) as exc:
        print(f"crosscheck: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
