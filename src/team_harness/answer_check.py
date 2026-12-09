"""Check evidence accompanying coordinator result codes."""

import json
from pathlib import Path
import re

_RESULT = re.compile(
    r"^(?:#{1,6}\s+)?(?:\*\*)?결과:\s*(?:\*\*)?\s*([012])(?:\*\*)?"
    r"(?=$|\s|[,(—–-]|\.(?!\d))"
)
# "효과가 없을 가능성", "효과가 없는 것" describe, they do not conclude.
_NEGATIVE = re.compile(
    r"효과\s*(?:가\s*)?없(?!을|는(?!\s*것으로))|원인\s*(?:이\s*)?아님"
    r"|no\s+effect|not\s+(?:the\s+)?cause",
    re.I,
)
_EVIDENCE = re.compile(r"th-adopt|\.th_adopt|\bVERDICT\b|검증\s*(?:PASS|FAIL)", re.I)
_EXCLUDED = re.compile(
    r"(?ms)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[^\n]*(?:\n|$)"
    r"|^[ \t]*>[^\n]*"
    r"|(`+)[^\n]*?\2"
    r'|"[^"\n]*"|“[^”\n]*”'
)


def _comparison_table(text: str) -> bool:
    lines = text.splitlines()
    for header, separator in zip(lines, lines[1:], strict=False):
        if "|" not in header or not re.fullmatch(
            r"\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)+\|?\s*", separator
        ):
            continue
        cells = header.lower().split("|")
        if any(re.search(r"전|before", cell) for cell in cells) and any(
            re.search(r"후|after", cell) for cell in cells
        ):
            return True
    return False


_SOURCE = re.compile(r"\.(?:py|sh|js|ts|tsx|mjs|go|rs|c|cc|cpp|h|java|kt|rb|toml)$")
# Throwaway places: one-off experiment code is judged by its own job checks.
_SCRATCH = re.compile(
    r"(?:^|/)(?:experiments|outputs|_outputs|scratchpad|생성물|dataset\w*)/"
)
_JS_COMMAND = re.compile(r'\b(?:cmd|command)\s*:\s*"((?:[^"\\]|\\.)*)"')
_SHELL_WRITE = re.compile(
    r"(?:>\s*|\btee\s+(?:-a\s+)?|sed\s+-i\S*\s+(?:'[^']*'|\"[^\"]*\"|\S+)\s+"
    r"|open\(\s*['\"])([~/.\w][^\s'\";|&)<>]*)"
)
_PATCH = re.compile(r"\*\*\* (?:Add|Update) File: ([^\s\\\"'`]+)")


def _code(path: str, cwd: str) -> str | None:
    if "$" in path or not _SOURCE.search(path):
        return None
    full = Path(cwd, path).expanduser() if cwd else Path(path).expanduser()
    # A missing file was written elsewhere after a `cd` (or deleted again).
    if not full.is_absolute() or _SCRATCH.search(str(full)) or not full.is_file():
        return None
    for parent in full.parents:
        if (parent / ".git").exists():
            return str(full)
    return None


def _user_turn(entry: dict) -> bool:
    if entry.get("isMeta") or entry.get("isSidechain"):
        return False
    payload = entry.get("payload")
    if isinstance(payload, dict) and payload.get("type") == "user_message":
        return True
    if entry.get("type") != "user":
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return False
        content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
    text = str(content).lstrip()
    return not text.startswith(("<task-notification>", "Stop hook feedback"))


def turn_facts(path: str | None) -> dict | None:
    """What the agent did since the last user message, or None if unknown."""
    if not path:
        return None
    try:
        lines = Path(path).expanduser().read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    return facts_of(lines)


def facts_of(lines: list[str]) -> dict:
    """turn_facts() for transcript lines already read."""
    facts: dict = {"tools": 0, "edited": [], "adopted": False}
    seen = False  # Some transcript formats record no tool calls at all.
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if _user_turn(entry):
            facts = {"tools": 0, "edited": [], "adopted": False, "seen": seen}
            continue
        cwd = str(entry.get("cwd") or "")
        payload = entry.get("payload")
        calls: list[tuple[str, dict | str]] = []
        content = (entry.get("message") or {}).get("content")
        if entry.get("type") == "assistant" and isinstance(content, list):
            calls = [
                (b.get("name", ""), b.get("input") or {})
                for b in content
                if isinstance(b, dict) and b.get("type") == "tool_use"
            ]
        elif isinstance(payload, dict) and str(payload.get("type", "")).endswith(
            "_call"
        ):
            calls = [
                (
                    payload.get("name", ""),
                    payload.get("input") or payload.get("arguments") or "",
                )
            ]
        for name, given in calls:
            seen = True
            facts["tools"] += 1
            body = given if isinstance(given, str) else json.dumps(given)
            facts["adopted"] |= "th-adopt" in body
            found = []
            if isinstance(given, dict) and name in ("Edit", "Write", "MultiEdit"):
                found.append(str(given.get("file_path", "")))
            command = given.get("command", body) if isinstance(given, dict) else body
            if isinstance(given, str):
                # Codex code mode wraps commands in JS string literals; decode
                # them so "\\n" separates commands instead of ending a path.
                literals = []
                for literal in _JS_COMMAND.findall(given):
                    try:
                        literals.append(json.loads(f'"{literal}"'))
                    except ValueError:
                        literals.append(literal)
                if literals:
                    command = "\n".join(literals)
            found += _PATCH.findall(body)
            # Follow `cd /abs`; after `cd $VAR` relative names are unknowable.
            text = str(command)
            moves = [
                (m.start(), m.group(1).strip("'\""))
                for m in re.finditer(
                    r"(?:^|[;&|(\n]\s*)(?:cd|pushd)\s+([^\s;&|)]+)", text
                )
            ]
            for write in _SHELL_WRITE.finditer(text):
                base = cwd
                for at, target in moves:
                    if at < write.start():
                        base = (
                            str(Path(base, target))
                            if "$" not in target and (base or target.startswith("/"))
                            else ""
                        )
                item = write.group(1)
                if base or item.startswith(("/", "~")):
                    found.append((base, item))
            for item in found:
                where, item = item if isinstance(item, tuple) else (cwd, item)
                code = _code(item, where)
                if code and code not in facts["edited"]:
                    facts["edited"].append(code)
    facts["seen"] = seen
    return facts


def check(text: str, turn: dict | None = None) -> str | None:
    """Return a reason to block, or None for an acceptable answer.

    `turn` is turn_facts() of the transcript; None keeps the text-only checks.
    """
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    match = _RESULT.match(first)
    code = int(match.group(1)) if match else 1
    if (
        code == 0
        and _NEGATIVE.search(_EXCLUDED.sub(" ", text))
        and not _comparison_table(text)
    ):
        return "부정 결론에 같은 입력의 수정 전후 비교표가 없습니다. 비교표를 붙이거나 결과 1(판정 보류)로 바꾸세요 (AGENTS.md 3장)"
    evidence = _EVIDENCE.search(text) or (turn and turn["adopted"])
    if code == 0 and turn and turn["edited"] and not evidence:
        shown = ", ".join(turn["edited"][:3])
        return (
            f"저장소 코드를 고친 답({shown})이 독립 검증 없이 결과 0입니다. "
            "scripts/th-adopt.sh로 검증을 시작하고 경로를 적거나, 결과 1(검증 대기)로 바꾸세요 (AGENTS.md 3장)"
        )
    # An opinion with no work behind it is not an experiment verdict.
    if (
        code == 2
        and not evidence
        and not (turn and turn["seen"] and turn["tools"] == 0)
    ):
        return "결과 2는 자동 검증 대상입니다. scripts/th-adopt.sh로 독립 검증을 시작하거나 기존 검증 경로를 답에 적으세요 (AGENTS.md 3장)"
    return None
