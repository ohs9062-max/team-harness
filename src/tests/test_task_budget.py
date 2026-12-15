"""Task budget, read handoff and re-read detection (K91-K95)."""

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from team_harness import task_budget
from team_harness import watch_inspect
from team_harness.worker_context import ContextMeasurement


def rollout(
    path: Path, total: int, commands: list[str], big: int = 0, compactions: int = 0
) -> Path:
    rows: list[dict[str, Any]] = [
        {"type": "compacted", "payload": {}} for _ in range(compactions)
    ]
    for index, command in enumerate(commands):
        rows.append(
            {
                "payload": {
                    "type": "custom_tool_call",
                    "call_id": f"c{index}",
                    "input": f'text(await tools.exec_command({{cmd:"{command}"}}))',
                }
            }
        )
        rows.append(
            {
                "payload": {
                    "type": "custom_tool_call_output",
                    "call_id": f"c{index}",
                    "output": [
                        {
                            "type": "input_text",
                            "text": "x" * (big if index == 0 else 10),
                        }
                    ],
                }
            }
        )
    rows.append(
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {"input_tokens": total}},
            },
        }
    )
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    return path


def test_parse_reads_ranges_heads_and_whole_files():
    reads = task_budget.parse_reads(
        "sed -n '10,40p' src/a.py; sed -n '35,60p' src/a.py && head -20 b.md\ncat -n c.log d.txt"
    )
    assert reads["src/a.py"] == [[10, 40], [35, 60]]
    assert reads["b.md"] == [[1, 20]]
    assert reads["c.log"] == [[1, 1_000_000]] and "d.txt" in reads


def test_session_activity_and_overlap(tmp_path: Path):
    first = task_budget.session_activity(
        rollout(tmp_path / "a.jsonl", 500, ["sed -n '1,100p' src/m.py"], big=25_000)
    )
    second = task_budget.session_activity(
        rollout(
            tmp_path / "b.jsonl",
            900,
            ["sed -n '1,80p' src/m.py; sed -n '200,220p' src/m.py"],
        )
    )
    assert first.total_input == 500 and len(first.big_outputs) == 1
    assert first.reads == {"src/m.py": [[1, 100]]}
    assert task_budget.overlap_ratio(second.reads, first.reads) == pytest.approx(
        80 / 101
    )
    assert task_budget.overlap_ratio(second.reads, None) == 0.0
    note = task_budget.handoff_note(first, 0.6)
    assert "src/m.py: 1-100" in note and "th-log-summary.sh" in note and "60%" in note


def test_inherited_usage_follows_parent(tmp_path: Path):
    parent = tmp_path / "parent"
    child = tmp_path / "child"
    parent.mkdir()
    child.mkdir()
    (parent / "task.md").write_text("---\ntask_key: p\n---\n")
    (parent / "rollover_state.json").write_text(
        json.dumps({"spent": 4_000_000, "session_total": 500_000})
    )
    (child / "task.md").write_text(
        f"---\ntask_key: c\nparent_task: {parent}\ntask_budget: 5000000\n---\n"
    )
    assert task_budget.inherited_usage(child) == 4_500_000
    assert task_budget.task_budget(child) == 5_000_000


@pytest.fixture
def boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.md").write_text("---\ntask_key: test\ncontext_budget: 100\n---\n")
    (task / "worker.pid").write_text("12345")
    (task / ".th_context.json").write_text(
        json.dumps(
            {
                "workspace": str(tmp_path),
                "agent_type": "codex",
                "session_id": "s",
                "registry_path": str(tmp_path / "registry.json"),
            }
        )
    )
    (task / "WORKLOG.md").write_text("progress")
    source = {"path": tmp_path / "r.jsonl"}
    tokens = {"current": 151}
    monkeypatch.setenv("TH_WATCH_ROLLOVER", "1")
    monkeypatch.setattr(watch_inspect, "pid_alive", lambda pid: True)
    monkeypatch.setattr(
        watch_inspect,
        "measure_codex_rollout",
        lambda **kw: ContextMeasurement(
            tokens["current"], "measured", source=str(source["path"])
        ),
    )
    calls: list[Any] = []
    monkeypatch.setattr(watch_inspect, "launch_arguments", lambda *args: ["launch"])
    monkeypatch.setattr(watch_inspect, "preflight_relaunch", lambda *args: None)
    monkeypatch.setattr(
        watch_inspect,
        "terminate_worker_group",
        lambda pid, **kw: calls.append(("stop", pid)),
    )
    monkeypatch.setattr(
        watch_inspect, "relaunch_worker", lambda *args: calls.append(("launch",))
    )
    return task, calls, source, tokens


def state(task: Path, **values: Any) -> None:
    base = {"last_check": 0, "count": 0, "last_hash": None}
    base.update(values)
    (task / "rollover_state.json").write_text(json.dumps(base))


def test_task_budget_stops_even_under_context_cap(boundary: Any, capsys: Any):
    task, calls, source, tokens = boundary
    tokens["current"] = 50
    rollout(source["path"], 7_000_000, ["ls"])
    state(task, spent=0)
    watch_inspect.main(task)
    assert calls == [("stop", 12345)]
    assert "작업 예산" in (task / "FAILED").read_text()
    assert "작업 분할 필요" in capsys.readouterr().out


def test_split_child_inherits_parent_usage(boundary: Any, tmp_path: Path):
    task, calls, source, tokens = boundary
    parent = tmp_path / "parent"
    parent.mkdir()
    (parent / "task.md").write_text("---\ntask_key: p\n---\n")
    (parent / "rollover_state.json").write_text(json.dumps({"spent": 5_900_000}))
    (task / "task.md").write_text(
        f"---\ntask_key: test\ncontext_budget: 100\nparent_task: {parent}\n---\n"
    )
    tokens["current"] = 50
    rollout(source["path"], 200_000, ["ls"])
    state(task)
    watch_inspect.main(task)
    assert calls == [("stop", 12345)]


def test_rollover_records_usage_and_handoff(boundary: Any):
    task, calls, source, _ = boundary
    rollout(source["path"], 900_000, ["sed -n '1,300p' src/big.py"])
    state(task)
    watch_inspect.main(task)
    assert calls == [("stop", 12345), ("launch",)]
    saved = json.loads((task / "rollover_state.json").read_text())
    assert saved["spent"] == 900_000 and saved["prev_reads"] == {
        "src/big.py": [[1, 300]]
    }
    assert "src/big.py: 1-300" in (task / "HANDOFF_READS.md").read_text()


def test_reread_widens_cap_once_then_splits(boundary: Any):
    task, calls, source, _ = boundary
    rollout(source["path"], 300_000, ["sed -n '1,280p' src/big.py"])
    state(task, count=1, prev_reads={"src/big.py": [[1, 300]]})
    watch_inspect.main(task)
    assert calls == []
    saved = json.loads((task / "rollover_state.json").read_text())
    assert saved["cap"] == 150 and saved["cap_raised"] is True
    (task / "WORKLOG.md").write_text("more progress")
    watch_inspect.main(task)  # 151 tokens is under the widened rollover threshold
    assert calls == []
    saved = json.loads((task / "rollover_state.json").read_text())
    state(
        task,
        count=1,
        cap=100,
        cap_raised=True,
        prev_reads={"src/big.py": [[1, 300]]},
        last_hash=hashlib.sha256(b"x").hexdigest(),
    )
    watch_inspect.main(task)
    assert calls == [("stop", 12345)]
    assert "재탐색" in (task / "FAILED").read_text()


def test_new_session_keeps_earlier_usage(boundary: Any, tmp_path: Path):
    task, _, source, tokens = boundary
    tokens["current"] = 10
    rollout(source["path"], 1_000, ["ls"])
    state(task)
    watch_inspect.main(task)
    source["path"] = rollout(tmp_path / "second.jsonl", 2_000, ["ls"])
    (task / "WORKLOG.md").write_text("next")
    watch_inspect.main(task)
    saved = json.loads((task / "rollover_state.json").read_text())
    assert saved["spent"] == 1_000 and saved["session_total"] == 2_000


def test_status_step_end_is_a_boundary(boundary: Any):
    task, calls, source, _ = boundary
    rollout(source["path"], 1_000, ["ls"])
    (task / "WORKLOG.md").unlink()
    (task / "STATUS").write_text("t START step=a replay=safe\nt END step=a rc=0\n")
    state(task)
    watch_inspect.main(task)
    assert calls == [("stop", 12345), ("launch",)]


def test_context_over_double_cap_rolls_without_boundary(boundary: Any):
    task, calls, source, tokens = boundary
    tokens["current"] = 250
    rollout(source["path"], 1_000, ["ls"])
    (task / "STATUS").write_text("t START step=a replay=safe\n")
    os.utime(task / "WORKLOG.md", (1_000, 1_000))
    state(task, last_check=2_000)
    watch_inspect.main(task)
    assert calls == [("stop", 12345), ("launch",)]


def test_double_cap_waits_for_unsafe_step(boundary: Any):
    task, calls, source, tokens = boundary
    tokens["current"] = 250
    rollout(source["path"], 1_000, ["ls"])
    (task / "STATUS").write_text("t START step=train replay=never\n")
    os.utime(task / "WORKLOG.md", (1_000, 1_000))
    state(task, last_check=2_000)
    watch_inspect.main(task)
    assert calls == []


@pytest.mark.parametrize(
    ("compactions", "current_tokens", "has_boundary", "expected_rollover"),
    [
        pytest.param(
            0, 100_000, True, True, id="no_compaction_100k_over_1_5x_boundary"
        ),
        pytest.param(1, 100_000, True, True, id="compacted_100k_over_1_5x_boundary"),
        pytest.param(
            0, 125_000, False, True, id="no_compaction_125k_over_2x_no_boundary"
        ),
        pytest.param(1, 125_000, False, True, id="compacted_125k_over_2x_no_boundary"),
        pytest.param(0, 75_000, True, False, id="over_cap_75k_under_1_5x_continues"),
        pytest.param(0, 90_000, True, False, id="at_1_5x_90k_continues"),
        pytest.param(1, 85_000, True, False, id="compacted_85k_under_1_5x_continues"),
    ],
)
def test_rollover_thresholds(
    boundary: Any,
    compactions: int,
    current_tokens: int,
    has_boundary: bool,
    expected_rollover: bool,
) -> None:
    task, calls, source, tokens = boundary
    (task / "task.md").write_text("---\ntask_key: test\ncontext_budget: 60000\n---\n")
    tokens["current"] = current_tokens
    rollout(source["path"], 100_000, ["ls"], compactions=compactions)
    if has_boundary:
        state(task)
    else:
        (task / "STATUS").write_text("t START step=a replay=safe\n")
        os.utime(task / "WORKLOG.md", (1_000, 1_000))
        state(task, last_check=2_000)
    watch_inspect.main(task)
    expected = [("stop", 12345), ("launch",)] if expected_rollover else []
    assert calls == expected


def test_context_cap_precedence():
    assert task_budget.context_cap({"cap": 300}, 200, 100) == 300
    assert task_budget.context_cap({}, 200, 100) == 200
    assert task_budget.context_cap({}, None, 100) == 100
