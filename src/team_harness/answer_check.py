"""Check evidence accompanying coordinator result codes."""

import re

_RESULT = re.compile(
    r"^(?:#{1,6}\s+)?(?:\*\*)?결과:\s*(?:\*\*)?\s*([012])(?:\*\*)?"
    r"(?=$|\s|[,(—–-]|\.(?!\d))"
)
_NEGATIVE = re.compile(
    r"효과\s*(?:가\s*)?없|원인\s*(?:이\s*)?아님|효과가\s*없|no\s+effect|not\s+(?:the\s+)?cause",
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


def check(text: str) -> str | None:
    """Return a reason to block, or None for an acceptable answer."""
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    match = _RESULT.match(first)
    code = int(match.group(1)) if match else 1
    if (
        code == 0
        and _NEGATIVE.search(_EXCLUDED.sub(" ", text))
        and not _comparison_table(text)
    ):
        return "부정 결론에 같은 입력의 수정 전후 비교표가 없습니다. 비교표를 붙이거나 결과 1(판정 보류)로 바꾸세요 (AGENTS.md 3장)"
    if code == 2 and not _EVIDENCE.search(text):
        return "결과 2는 자동 검증 대상입니다. scripts/th-adopt.sh로 독립 검증을 시작하거나 기존 검증 경로를 답에 적으세요 (AGENTS.md 3장)"
    return None
