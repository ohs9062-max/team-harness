from pathlib import Path

from tests.conftest import _maintenance_leaks


def test_maintenance_leaks_are_scoped_to_current_temp_tree(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    proc.mkdir()
    base = tmp_path / "session"
    for pid, args, env in (
        (
            "1",
            b"python\0-m\0team_harness.maintenance\0",
            f"PYTEST_CURRENT_TEST=test\0TH_WATCH_DIR={base}/test/watch\0",
        ),
        (
            "2",
            b"python\0-m\0team_harness.maintenance\0",
            f"PYTEST_CURRENT_TEST=test\0TH_WATCH_DIR={base}-other/test/watch\0",
        ),
        (
            "3",
            b"python\0-m\0team_harness.maintenance\0",
            f"TH_WATCH_DIR={base}/test/watch\0",
        ),
        (
            "4",
            b"python\0other\0",
            f"PYTEST_CURRENT_TEST=test\0TH_WATCH_DIR={base}/test/watch\0",
        ),
    ):
        entry = proc / pid
        entry.mkdir()
        (entry / "cmdline").write_bytes(args)
        (entry / "environ").write_bytes(env.encode())
    assert _maintenance_leaks(base, proc) == ["1"]
