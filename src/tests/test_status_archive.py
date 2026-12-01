from collections import Counter
from datetime import date
from datetime import datetime
from datetime import timedelta
from pathlib import Path

import pytest

from team_harness import status_archive as sa
from team_harness.workspace_archive import archive_daily
from team_harness.workspace_archive import archive_workspace

NOW = datetime(2026, 12, 1, 12).astimezone()


def fixture() -> bytes:
    return (
        "# Current status\n\n## Fixed principles\n- 2020-01-01 immutable\n"
        "## Active work\n- undated active\n"
        "## Recent decisions (latest 5)\n| Who | When | Why |\n|---|---|---|\n"
        + "".join(
            f"| user | 2026-10-{i:02} | record {i} " + "x" * 60 + " |\n"
            for i in range(1, 26)
        )
        + "- 2026-11-30 yesterday\n- 2026-12-01 today\n- undated keep\n"
        "## Unknown\n- 2020-01-01 keep unknown\n"
    ).encode()


def original_lines(data: bytes) -> list[bytes]:
    return [
        line
        for line in data.splitlines(keepends=True)
        if not sa.NOTICE.match(line.decode())
    ]


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TH_WATCH_DIR", str(tmp_path / "watch"))
    path = tmp_path / "owner" / ".claude"
    path.mkdir(parents=True)
    return path


def test_lossless_global_daily_and_idempotence(root: Path) -> None:
    from team_harness.workspace_archive import watch_dir

    data = fixture()
    path = root / "current_status.md"
    path.write_bytes(data)
    wd = watch_dir()
    wd.mkdir()
    import json

    (wd / "maintenance_owners.jsonl").write_text(json.dumps(str(root.parent)) + "\n")
    assert archive_daily(NOW)
    keep = path.read_bytes()
    old = (root / "history.md").read_bytes()
    assert len(keep) <= sa.MAX_BYTES
    assert len(keep.splitlines()) <= sa.MAX_LINES
    assert b"2020-01-01 immutable" in keep
    assert b"undated active" in keep
    assert b"2020-01-01 keep unknown" in keep
    assert b"yesterday" in keep and b"today" in keep and b"undated keep" in keep
    # Ignore only the newly introduced transaction marker and separator lines.
    added = old.split(b"-->\n", 1)[1][:-1]
    assert Counter(data.splitlines(keepends=True)) == Counter(
        original_lines(keep)
    ) + Counter(added.splitlines(keepends=True))
    assert next((root / "archive").glob("current_status_*.md")).read_bytes() == data
    assert not archive_daily(NOW + timedelta(hours=1))
    assert not archive_daily(NOW + timedelta(days=1))
    assert path.read_bytes() == keep
    assert (root / "history.md").read_bytes() == old


def test_unknown_unchanged(root: Path) -> None:
    path = root / "current_status.md"
    data = b"## Unknown\n" + b"- 2020-01-01 unknown\n" * 100
    path.write_bytes(data)
    assert not sa.archive_status(root, NOW)
    assert path.read_bytes() == data
    assert not (root / "history.md").exists()
    data = (
        b"## Unknown project deadline 2020-01-01\ncontent\n"
        + b"## 2026-12-01\nnew\n" * 6
    )
    keep, old, _ = sa.plan(data, NOW.date())
    assert keep == data and not old


def test_protected_overflow_warning_only(root: Path) -> None:
    from team_harness.workspace_archive import watch_dir

    path = root / "current_status.md"
    data = b"## Fixed principles\n" + b"- protected\n" * 200
    path.write_bytes(data)
    assert not sa.archive_status(root, NOW)
    assert path.read_bytes() == data
    assert not (root / "history.md").exists()
    assert len((watch_dir() / "events.log").read_text().splitlines()) == 1


def test_concurrent_edit_skips_and_retry_no_duplicate(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = root / "current_status.md"
    data = fixture()
    path.write_bytes(data)
    original = sa._signature
    calls = 0

    def signature(p: Path) -> tuple[int, int, int, int]:
        nonlocal calls
        calls += 1
        if calls == 4:
            path.write_bytes(data + b"concurrent edit\n")
        return original(p)

    with monkeypatch.context() as patch:
        patch.setattr(sa, "_signature", signature)
        assert not sa.archive_status(root, NOW)
    assert path.read_bytes() == data + b"concurrent edit\n"
    # Concurrent additions to retained text must not duplicate archived records.
    assert sa.archive_status(root, NOW)
    history = (root / "history.md").read_bytes()
    assert history.count(b"status-archive:") == 1
    assert not sa.archive_status(root, NOW)
    assert (root / "history.md").read_bytes() == history


def test_dated_sections_and_multiline() -> None:
    data = "".join(f"## 2026-10-{i:02}\nentry {i}\n" for i in range(1, 20)).encode()
    keep, old, _ = sa.plan(data, NOW.date())
    assert b"entry 1\n" in old and b"entry 19\n" in old
    assert b"entry" not in keep
    assert Counter(data.splitlines()) == Counter(
        line.rstrip(b"\r\n") for line in original_lines(keep)
    ) + Counter(old.splitlines())
    keep, old, _ = sa.plan(
        b"## Recent mistakes and lessons\n"
        + b"- 2020-01-01 old\n  continuation\n"
        + b"- 2026-12-01 new\n" * 5,
        NOW.date(),
    )
    assert b"  continuation\n" in old and b"continuation" not in keep


def test_dry_run_and_worker_excluded(root: Path) -> None:
    path = root / "current_status.md"
    path.write_bytes(fixture())
    assert sa.archive_status(root, NOW, dry_run=True)
    assert not (root / "history.md").exists()
    (root.parent / ".th_owner").write_text("worker")
    assert not archive_workspace(root.parent, NOW)
    assert path.read_bytes() == fixture()


def test_nested_protected_and_unknown_sections() -> None:
    data = (
        b"## Active work\n### 2020-01-01\n- preserve nested\n"
        b"## Recent decisions\n### Unknown\n" + b"- 2020-01-01 unknown nested\n" * 10
    )
    keep, old, _ = sa.plan(data, NOW.date())
    assert keep == data and not old
    data = (
        b"## 2020-01-01\n### Active work\n- keep protected\n"
        + b"## 2026-12-01\nnew\n" * 6
    )
    keep, old, _ = sa.plan(data, NOW.date())
    assert keep == data and not old


def test_worker_start_does_not_register_owner(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from team_harness import maintenance
    from team_harness.workspace_archive import watch_dir

    monkeypatch.delenv("TH_NO_MAINTENANCE", raising=False)
    monkeypatch.delenv("TH_ONCE", raising=False)
    monkeypatch.setenv("TH_ROLE", "worker")
    monkeypatch.setattr(maintenance.subprocess, "Popen", lambda *a, **kw: None)
    maintenance.start(root.parent)
    assert not (watch_dir() / "maintenance_owners.jsonl").exists()
    monkeypatch.setenv("TH_ROLE", "coordinator")
    maintenance.start(root.parent)
    assert maintenance.registered_owners() == {root.parent}


def real_format_fixture(kind: str) -> bytes:
    """Invented content; only heading/list structure follows workspace formats."""
    if kind == "model":
        return (
            "# 현재 채택 모델 (배포 중) — 고정 안내\n- 선택: alpha\n"
            "## 최근 실험·결정 기록 (입력 안내)\n"
            + "".join(
                f"- **11-{day:02} 09:07 결정: 합성 기록 {day}**\n  합성 상세\n"
                for day in range(10, 20)
            )
            + "- **12-01 15:21 결정: 당일**\n- **11-30 08:00 결정: 전일**\n"
            "- 날짜 없는 기록\n"
            "## 진행 중 (11-12)\n- **11-25 09:07 실행 중: 오래된 작업**\n"
            "  오래된 작업 상세\n- **11-28 09:00 사흘 전**\n"
            "- **11-29 09:00 이틀 전**\n- 날짜 없는 작업\n"
            "## 사용자 결정 대기 — 소유자 응답\n- 11-01 선택 질문\n"
            "## 사용자 의도·선호 (요약)\n- 11-01 합성 선호\n"
        ).encode()
    return (
        "# 합성 프로젝트 현황 (11-11 압축 안내)\n"
        "## 채택·후보\n- 11-01 선택: beta\n"
        "## 11-11 결론\n- **11-11 10:10 합성 결론**\n설명\n\n"
        "## 다음 후보\n- 날짜 없는 후보\n"
        "## 사용자 의도·선호 (요약)\n- 합성 선호\n"
        "## 운영 주의 — 보존 안내\n- 2020-01-01 합성 주의\n"
    ).encode()


@pytest.mark.parametrize("kind", ["model", "candidate"])
def test_real_format_lossless_and_idempotent(root: Path, kind: str) -> None:
    data = real_format_fixture(kind)
    status = root / "current_status.md"
    status.write_bytes(data)
    (root / "history.md").write_bytes(b"existing history\n")
    assert sa.archive_status(root, NOW)
    keep = status.read_bytes()
    history = (root / "history.md").read_bytes()
    archived = history.split(b"-->\n", 1)[1][:-1]
    assert Counter(data.splitlines(keepends=True)) == Counter(
        original_lines(keep)
    ) + Counter(archived.splitlines(keepends=True))
    assert next((root / "archive").glob("current_status_*.md")).read_bytes() == data
    assert keep.count("자동 이관".encode()) == (2 if kind == "model" else 1)
    if kind == "model":
        assert "오래된 작업".encode() in archived
        assert "사흘 전".encode() in archived
        for retained in (
            "선택: alpha",
            "당일",
            "전일",
            "이틀 전",
            "날짜 없는 작업",
            "선택 질문",
            "합성 선호",
        ):
            assert retained.encode() in keep
        assert "합성 기록 16".encode() in archived
        assert "합성 기록 17".encode() in keep
    else:
        assert "## 11-11 결론".encode() in archived
        assert "## 11-11 결론".encode() not in keep
        assert "합성 주의".encode() in keep
        assert "날짜 없는 후보".encode() in keep
    assert not sa.archive_status(root, NOW)
    assert keep == status.read_bytes()
    assert history == (root / "history.md").read_bytes()


@pytest.mark.parametrize(
    ("value", "today", "expected"),
    [
        ("- **12-01 15:21 决定**", date(2026, 12, 1), date(2026, 12, 1)),
        ("| 12-31 |", date(2026, 1, 1), date(2025, 12, 31)),
        ("- 01-05", date(2026, 12, 1), date(2026, 1, 5)),
        ("- 12-02", date(2026, 12, 1), date(2025, 12, 2)),
        ("- 2026-12-02", date(2026, 12, 1), date(2026, 12, 2)),
        ("- 02-29", date(2026, 12, 1), date(2024, 2, 29)),
        ("- 2026-02-29", date(2026, 12, 1), None),
        ("- 13-01", date(2026, 12, 1), None),
        ("no date", date(2026, 12, 1), None),
    ],
)
def test_date_formats(value: str, today: date, expected: date | None) -> None:
    assert sa._date(value, today) == expected


def test_recent_times_tables_and_section_limits() -> None:
    data = (
        "## Recent decisions/mistakes — notes\n"
        + "".join(
            f"| **11-10 {hour:02}:00** | synthetic {hour} |\n" for hour in range(9)
        )
        + "## Recent mistakes and lessons (latest 5)\n"
        + "".join(f"- **11-{day:02} mistake {day}**\n" for day in range(10, 17))
    ).encode()
    keep, archived, _ = sa.plan(data, NOW.date())
    assert b"synthetic 3" in archived and b"synthetic 4" in keep
    assert b"mistake 11" in archived and b"mistake 12" in keep
    assert keep.count("자동 이관".encode()) == 2


def test_overflow_still_archives_and_updates_notice(root: Path) -> None:
    from team_harness.workspace_archive import watch_dir

    data = (
        b"## Fixed principles\n" + b"- protected\n" * 200 + real_format_fixture("model")
    )
    status = root / "current_status.md"
    status.write_bytes(data)
    assert sa.archive_status(root, NOW)
    keep = status.read_bytes()
    assert len(keep) > sa.MAX_BYTES
    assert keep.count(b"- protected\n") == 200
    assert "오래된 작업".encode() not in keep
    assert (watch_dir() / "events.log").is_file()
    # On a later day, the active two-day-old row becomes eligible. One notice
    # is updated cumulatively; old synthetic notices never enter history.
    assert sa.archive_status(root, NOW + timedelta(days=1))
    final = status.read_bytes()
    active = final.split("## 진행 중".encode(), 1)[1].split(b"## ", 1)[0]
    assert active.count("자동 이관".encode()) == 1
    assert "4줄 → history.md".encode() in active
    assert "자동 이관".encode() not in (root / "history.md").read_bytes()
    assert not sa.archive_status(root, NOW + timedelta(days=1))
