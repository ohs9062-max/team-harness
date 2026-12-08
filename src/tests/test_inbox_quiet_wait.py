"""Quiet inbox waits preserve delivery and session routing."""

import os
from pathlib import Path
import subprocess
import time

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
INFO = "2026-12-08 10:00 | repo | 차단기(관찰) | 최근 1시간 토큰 12 | -"
LOSS = "2026-12-08 10:00 | repo | 손실 리포트 | 손실 | -"
DONE = "2026-12-08 10:00 | repo | 완료 | done | -"


def setup_owner(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / ".claude"
    root.mkdir()
    (root / "inbox.md").touch()
    env = {k: v for k, v in os.environ.items() if not k.startswith("CODEX_")}
    for key in ("TH_SESSION_KEY", "CLAUDE_CODE_SESSION_ID", "TH_INBOX_WAKE_ALL"):
        env.pop(key, None)
    env.update(
        TH_INBOX_OWNER=str(tmp_path), TH_POLL_SEC="1", CLAUDECODE="1", ORCA_PANE_KEY="a"
    )
    return root, env


def reader(
    tmp_path: Path, env: dict[str, str], mode: str, ack: str = "1"
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["python3", str(SCRIPTS / "th-inbox-read.py"), str(tmp_path), ack, mode],
        env=env,
        capture_output=True,
        text=True,
    )


def test_buffer_routing_and_peek(tmp_path: Path) -> None:
    root, env = setup_owner(tmp_path)
    assert reader(tmp_path, env, "init").returncode == 0
    inbox = root / "inbox.md"
    other = "other session event\n"
    inbox.write_text(INFO + "\n" + other + LOSS + "\n")
    (root / "inbox.routes").write_text(f"{len((INFO + chr(10)).encode())}\tb\n")
    cursor = root / ".inbox_cursor.d/a"
    assert reader(tmp_path, env, "wait").returncode == 1
    assert cursor.read_text().strip() == "0"
    peek = reader(tmp_path, env, "peek", "0")
    assert peek.stdout == INFO + "\n" + LOSS + "\n"
    with inbox.open("a") as f:
        f.write(DONE + "\n")
    result = reader(tmp_path, env, "wait")
    assert result.stdout.splitlines()[1:] == [INFO, LOSS, DONE]
    assert int(cursor.read_text()) == inbox.stat().st_size
    assert reader(tmp_path, env, "wait").returncode == 1


@pytest.mark.parametrize(
    "line",
    [
        "2026-12-08 10:00 | repo | 차단기(관찰) | 같은 원인 반복 실패 | -",
        "2026-12-08 10:00 | repo | unknown | x | -",
        "broken | 손실 리포트 | x",
        "2026-12-08 10:00 | repo | 실패 | x | -",
    ],
)
def test_waking_records(tmp_path: Path, line: str) -> None:
    root, env = setup_owner(tmp_path)
    reader(tmp_path, env, "init")
    (root / "inbox.md").write_text(line + "\n")
    assert line in reader(tmp_path, env, "wait").stdout


def test_timeout_and_override(tmp_path: Path) -> None:
    root, env = setup_owner(tmp_path)
    reader(tmp_path, env, "init")
    (root / "inbox.md").write_text(INFO + "\n")
    result = subprocess.run(
        [str(SCRIPTS / "th-inbox-wait.sh"), "0"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "대기 시간 만료" in result.stdout and INFO in result.stdout
    (root / "inbox.md").write_text(INFO + "\n" + LOSS + "\n")
    env["TH_INBOX_WAKE_ALL"] = "1"
    assert LOSS in reader(tmp_path, env, "wait").stdout


def test_wait_process_remains_until_completion(tmp_path: Path) -> None:
    root, env = setup_owner(tmp_path)
    proc = subprocess.Popen(
        [str(SCRIPTS / "th-inbox-wait.sh"), "10"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        time.sleep(0.5)
        (root / "inbox.md").write_text(INFO + "\n" + LOSS + "\n")
        time.sleep(1.5)
        assert proc.poll() is None
        assert (root / ".inbox_cursor.d/a").read_text().strip() == "0"
        with (root / "inbox.md").open("a") as f:
            f.write(DONE + "\n")
        out, _ = proc.communicate(timeout=4)
        assert out.splitlines()[1:] == [INFO, LOSS, DONE]
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=3)
