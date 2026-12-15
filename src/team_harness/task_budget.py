"""Task-level token budget, read handoff and re-read detection for workers.

The session cap (TH-D32) bounds one worker's current context.  It does not
bound a logical task: every rollover starts a fresh session that re-reads the
same code, so a task can burn many sessions (2026-12-15: about 20M input
tokens over six sessions of one task, the fresh sessions each re-reading the
same 2,000-line module).  This module reads the Codex rollout a worker already
writes and answers three questions deterministically, with no model call:

* how much input the whole task (and the task it was split from) has used;
* which file ranges the session read, so the next session is told where to
  look instead of exploring again;
* whether a fresh session spent its context re-reading what the previous one
  already read.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
import json
import os
from pathlib import Path
import re

DEFAULT_TASK_BUDGET = 6_000_000
"""Cumulative input tokens (cached included) one logical task may use."""

MAX_ADAPTIVE_CAP = 150_000
REREAD_RATIO = 0.5
BIG_OUTPUT_CHARS = 20_000

_SED = re.compile(r"sed\s+-n\s+['\"]?(\d+)\s*,\s*(\d+)\s*p['\"]?\s+([^\s;|&'\"<>()]+)")
_WHOLE = re.compile(
    r"(?:^|[\s;&|(])(?:cat|nl|less)(?:\s+-[A-Za-z]+)*((?:\s+[^\s;|&'\"<>()-][^\s;|&'\"<>()]*)+)"
)
_HEAD = re.compile(r"\bhead\s+-(?:n\s*)?(\d+)\s+([^\s;|&'\"<>()]+)")


@dataclass
class SessionActivity:
    total_input: int | None = None
    compactions: int = 0
    reads: dict[str, list[list[int]]] = field(default_factory=dict)
    big_outputs: list[tuple[int, str]] = field(default_factory=list)


def _command_text(payload: dict) -> str:
    raw = payload.get("input")
    if raw is None:
        raw = payload.get("arguments", "")
        try:
            value = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            value = raw
        if isinstance(value, dict):
            raw = value.get("cmd") or value.get("command") or ""
            if isinstance(raw, list):
                raw = " ".join(str(part) for part in raw)
    text = str(raw or "")
    return text.replace("\\n", "\n").replace('\\"', '"').replace("\\'", "'")


def _add(reads: dict[str, list[list[int]]], name: str, start: int, end: int) -> None:
    if not name or name.startswith("-") or end < start:
        return
    reads.setdefault(name, []).append([start, end])


def parse_reads(command: str) -> dict[str, list[list[int]]]:
    """File ranges a shell command prints; a whole file is 1..1_000_000."""
    reads: dict[str, list[list[int]]] = {}
    for match in _SED.finditer(command):
        _add(reads, match.group(3), int(match.group(1)), int(match.group(2)))
    for match in _HEAD.finditer(command):
        _add(reads, match.group(2), 1, int(match.group(1)))
    for match in _WHOLE.finditer(command):
        for name in match.group(1).split():
            if "." in Path(name).name and not name.startswith("$"):
                _add(reads, name, 1, 1_000_000)
    return reads


def _merge(ranges: list[list[int]]) -> list[list[int]]:
    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _output_text(payload: dict) -> str:
    output = payload.get("output", "")
    if isinstance(output, list):
        return "".join(
            str(part.get("text", "")) for part in output if isinstance(part, dict)
        )
    return str(output)


def session_activity(rollout: Path | str | None) -> SessionActivity:
    """Read a Codex rollout; missing or unreadable files give an empty result."""
    activity = SessionActivity()
    if not rollout:
        return activity
    commands: dict[str, str] = {}
    try:
        stream = Path(rollout).open(encoding="utf-8", errors="replace")
    except OSError:
        return activity
    with stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "compacted":
                activity.compactions += 1
            payload = event.get("payload") if isinstance(event, dict) else None
            if not isinstance(payload, dict):
                continue
            kind = payload.get("type")
            if kind == "token_count" and isinstance(payload.get("info"), dict):
                total = payload["info"].get("total_token_usage") or {}
                value = total.get("input_tokens")
                if isinstance(value, int) and not isinstance(value, bool):
                    activity.total_input = value
            elif kind in ("custom_tool_call", "function_call"):
                command = _command_text(payload)
                commands[str(payload.get("call_id"))] = command
                for name, ranges in parse_reads(command).items():
                    activity.reads.setdefault(name, []).extend(ranges)
            elif kind in ("custom_tool_call_output", "function_call_output"):
                size = len(_output_text(payload))
                if size >= BIG_OUTPUT_CHARS:
                    command = commands.get(str(payload.get("call_id")), "")
                    activity.big_outputs.append((size, " ".join(command.split())[:160]))
    activity.reads = {name: _merge(r) for name, r in activity.reads.items()}
    return activity


def _lines(ranges: list[list[int]]) -> int:
    return sum(min(end, start + 5000) - start + 1 for start, end in ranges)


def _ranged(reads: dict[str, list[list[int]]]) -> dict[str, list[list[int]]]:
    kept = {
        name: [r for r in ranges if r[1] < 1_000_000] for name, ranges in reads.items()
    }
    return {name: ranges for name, ranges in kept.items() if ranges}


def overlap_ratio(
    current: dict[str, list[list[int]]], previous: dict[str, list[list[int]]] | None
) -> float:
    """Share of the lines read now that the previous session had already read.

    Only explicit line ranges count: code is explored with `sed -n a,bp`, while
    whole-file reads are mostly small logs and would swamp the ratio.
    """
    current = _ranged(current)
    previous = _ranged(previous or {})
    if not current or not previous:
        return 0.0
    total = 0
    shared = 0
    for name, ranges in current.items():
        total += _lines(ranges)
        before = previous.get(name) or []
        for start, end in ranges:
            for prev_start, prev_end in before:
                low, high = max(start, prev_start), min(end, prev_end, start + 5000)
                if low <= high:
                    shared += high - low + 1
    return min(1.0, shared / total) if total else 0.0


def front_matter(task: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = (task / "task.md").read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    if not lines or lines[0].strip() != "---":
        return values
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, sep, value = line.partition(":")
        if sep:
            values[key.strip()] = value.strip().strip("\"'")
    return values


def task_budget(task: Path) -> int:
    """task.md `task_budget`, else TH_TASK_BUDGET_TOKENS, else the default."""
    for raw in (
        front_matter(task).get("task_budget"),
        os.environ.get("TH_TASK_BUDGET_TOKENS"),
    ):
        try:
            if raw and int(raw) > 0:
                return int(raw)
        except ValueError:
            continue
    return DEFAULT_TASK_BUDGET


def load_state(task: Path) -> dict:
    try:
        value = json.loads((task / "rollover_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def context_cap(state: dict, context_budget: int | None, soft_cap: int) -> int:
    """Use the same task cap for Codex compaction and the rollover watcher."""
    return int(state.get("cap") or context_budget or soft_cap)


def own_usage(state: dict) -> int:
    return int(state.get("spent") or 0) + int(state.get("session_total") or 0)


def inherited_usage(task: Path, depth: int = 0) -> int:
    """Usage of the task this one was split from (`parent_task`), recursively."""
    raw = front_matter(task).get("parent_task")
    if not raw or depth >= 5:
        return 0
    parent = Path(raw).expanduser()
    if not parent.is_absolute():
        parent = (task / raw).resolve()
    if parent.resolve() == task.resolve() or not parent.is_dir():
        return 0
    return own_usage(load_state(parent)) + inherited_usage(parent, depth + 1)


def handoff_note(activity: SessionActivity, ratio: float = 0.0) -> str:
    """Short note for the next session: where the last one looked."""
    lines = [
        "## 이전 세션이 읽은 위치 (자동 기록)",
        "같은 범위를 처음부터 다시 읽지 말고, WORKLOG와 아래 위치에서 지금 필요한 줄만 읽는다.",
    ]
    ranked = sorted(activity.reads.items(), key=lambda item: -_lines(item[1]))
    for name, ranges in ranked[:25]:
        spans = ", ".join(
            "전체" if end >= 1_000_000 else f"{start}-{end}"
            for start, end in ranges[:8]
        )
        lines.append(f"- {name}: {spans}")
    if activity.big_outputs:
        lines.append(
            "큰 출력은 직접 다시 읽지 말고 `th-log-summary.sh <파일>`이나 집계 스크립트로 요약해 본다:"
        )
        for size, command in sorted(activity.big_outputs, reverse=True)[:5]:
            lines.append(f"- {size // 1000}k자: {command}")
    if ratio:
        lines.append(f"(직전 세션이 이전 세션과 같은 줄을 {ratio:.0%} 다시 읽었다.)")
    return "\n".join(lines) + "\n"


def status_boundary(task: Path) -> tuple[float | None, bytes, bool]:
    """STATUS as a work boundary: (mtime if the last step ended, text, unsafe).

    Workers often write WORKLOG only at the end (2026-12-15: three survey
    workers grew to 176k-207k context with a 60k cap because WORKLOG changed
    once, at completion).  A finished `END step=` line is a boundary too, and
    a running step marked `replay=never` must not be interrupted.
    """
    path = task / "STATUS"
    try:
        text = path.read_bytes()
        mtime = path.stat().st_mtime
    except OSError:
        return None, b"", False
    lines = [
        line for line in text.decode("utf-8", "replace").splitlines() if line.strip()
    ]
    last = lines[-1] if lines else ""
    unsafe = " START " in f" {last} " and "replay=never" in last
    return (mtime if " END " in f" {last} " else None), text, unsafe
