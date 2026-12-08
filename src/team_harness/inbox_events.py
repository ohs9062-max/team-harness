"""Classification of inbox events for coordinator wakeups."""

import re


def is_informational_inbox_line(line: bytes) -> bool:
    """Treat only recognized, complete event records as informational."""
    try:
        fields = [field.strip() for field in line.decode("utf-8").strip().split(" | ")]
    except UnicodeDecodeError:
        return False
    if (
        len(fields) != 5
        or not all(fields)
        or not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", fields[0])
    ):
        return False
    kind, message = fields[2:4]
    return kind == "손실 리포트" or (
        kind == "차단기(관찰)" and message.startswith("최근 1시간 토큰")
    )
