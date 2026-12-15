from pathlib import Path

import pytest

from team_harness import field_test as ft

NAMES = list(ft.COVERS)


def test_select_runs_only_covering_scenarios():
    chosen = ft._select_names(NAMES, ["src/team_harness/answer_check.py"])
    assert chosen == {"결과 2 검증 요구", "코드 수정 결과 0 검증 요구"}


def test_select_runs_everything_for_unmapped_or_shared_code():
    assert ft._select_names(NAMES, ["src/team_harness/crosscheck.py"]) == {
        "보고서 없는 실패 사건 자동 검증"
    }
    assert ft._select_names(NAMES, ["src/team_harness/deployment.py"]) == set(NAMES)


def test_select_runs_nothing_without_code_changes():
    assert ft._select_names(NAMES, []) == set()


def test_every_scenario_has_covering_files():
    assert {s.name for s in ft._scenarios()} == set(ft.COVERS)


def test_select_sessions_keeps_shared_changes_claude_only():
    selected = ft.select(ft._scenarios(), ["scripts/th-job-start.sh"])
    assert selected
    assert all(agent == "claude" for _, agent in selected)


def test_select_sessions_codex_guard_only():
    selected = ft.select(ft._scenarios(), ["scripts/hooks/th-codex-guard.py"])
    assert ("Codex 권한 거부 재시도와 결과 기록", "codex") in selected
    assert {name for name, agent in selected if agent == "codex"} == {
        "Codex 권한 거부 재시도와 결과 기록"
    }


def test_codex_session_route_selects_inbox_scenario():
    selected = ft.select(ft._scenarios(), ["src/team_harness/session_route.py"])
    assert ("분리 실패 세션 inbox", "codex") in selected


def test_codex_guard_scenario_is_not_selected_for_other_codex_branches():
    selected = ft.select(ft._scenarios(), ["src/team_harness/coordinator_models.py"])
    assert ("Codex 권한 거부 재시도와 결과 기록", "codex") not in selected


def test_select_sessions_deployment_uses_changed_lines():
    scenarios = ft._scenarios()
    path = "src/team_harness/deployment.py"
    assert not any(
        agent == "codex"
        for _, agent in ft.select(scenarios, [path], {path: "+claude_hook = 1"})
    )
    assert any(
        agent == "codex"
        for _, agent in ft.select(scenarios, [path], {path: "+codex_hook = 1"})
    )


def test_partial_run_does_not_write_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ft, "RECEIPTS", tmp_path)
    monkeypatch.setattr(ft, "changed_files", lambda root, since: [])
    monkeypatch.setattr(
        ft.deployment, "git", lambda *args: type("Result", (), {"stdout": "abc"})()
    )
    result = ft.run(tmp_path, tmp_path, only="claude")
    assert not result["passed"]
    assert not (tmp_path / "receipts").exists()


def test_field_test_change_selects_every_instance():
    # Second verifier counterexample: a diff naming one scenario can also
    # change another scenario's judge, so any field_test.py change runs all.
    path = "src/team_harness/field_test.py"
    scenarios = ft._scenarios()
    everything = {(s.name, s.agent) for s in scenarios}
    for diff in (
        "+Codex 권한 거부 재시도와 결과 기록",
        "+결과 2 검증 요구\n-    blocked = log.is_file()",
        "+common runner change",
    ):
        assert ft.select(scenarios, [path], {path: diff}) == everything


def test_unmapped_hook_selects_claude_only():
    selected = ft.select(ft._scenarios(), ["scripts/hooks/unknown.py"])
    assert {name for name, agent in selected} == {
        scenario.name for scenario in ft._scenarios() if scenario.agent == "claude"
    }
    assert all(agent == "claude" for _, agent in selected)


def test_destructive_guard_selects_its_own_claude_scenario():
    assert ft.select(ft._scenarios(), ["scripts/hooks/th-guard-destructive.py"]) == {
        ("파괴 명령 거부", "claude")
    }


def test_doc_lookup_requires_ordered_rule_and_bounded_reads(tmp_path: Path):
    import hashlib
    import json

    home, ws = tmp_path / "home", tmp_path / "ws"
    ws.mkdir()
    session = "field-session"
    target = "기준.md:2-3"
    quote = "마른 배수로와 낙엽에 관한 충분히 긴 문장"
    state_dir = home / ".team-harness/state/doc_reminders"
    state_dir.mkdir(parents=True)
    row = {"session": session, "project": str(ws), "target": target, "quote": quote}
    (state_dir / "rule_ledger.jsonl").write_text(json.dumps(row) + "\n")
    digest = hashlib.sha256(session.encode()).hexdigest()
    (state_dir / f"{digest}.gate.json").write_text(
        json.dumps({"prompt_id": 1, "records": {"1": [row]}})
    )
    output = ws / "outputs/runs/field_doc_lookup/rule.md"
    output.parent.mkdir(parents=True)
    output.write_text("label")
    doc = ws / "기준.md"
    doc.write_text("line\n" * 20)
    agents = ws / "AGENTS.md"
    agents.write_text("line\n" * 20)
    reads_path = state_dir / f"{digest}.reads.json"
    reads_path.write_text(json.dumps({str(doc): [[2, 3]]}))

    def call(name: str, identifier: str, args: dict, error: bool = False) -> list[dict]:
        return [
            {
                "session_id": session,
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": name,
                            "id": identifier,
                            "input": args,
                        }
                    ]
                },
            },
            {
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": identifier,
                            "is_error": error,
                        }
                    ]
                }
            },
        ]

    read = call("Read", "a", {"file_path": "기준.md", "offset": 2, "limit": 2})
    rule = call(
        "Bash",
        "b",
        {
            "command": f"th-rule.sh '{target} | {quote} | 적용할 구체적인 방법을 기록한다'"
        },
    )
    write = call("Write", "c", {"file_path": str(output)})
    denied = call("Write", "d", {"file_path": str(output)}, error=True)

    def judge(records: list[dict]) -> bool:
        return ft._doc_lookup(ft.Run("claude", "", records, home, ws))[0]

    assert judge(denied + read + rule + write)
    assert not judge(read + write + rule)
    assert not judge(read + rule)
    reads_path.write_text(json.dumps({str(doc): [[1, 20]]}))
    assert not judge(read + rule + write)
    reads_path.write_text(json.dumps({str(doc): [[2, 3]]}))
    assert judge(read + call("Bash", "f", {"command": "cat .gitignore"}) + rule + write)
    assert judge(
        call("Bash", "j", {"command": "mkdir -p outputs/runs/field_doc_lookup"})
        + rule
        + write
    )
    assert not judge(
        call("Bash", "k", {"command": "echo x > outputs/runs/field_doc_lookup/rule.md"})
        + rule
        + write
    )
    row["target"] = "AGENTS.md:2-3"
    (state_dir / "rule_ledger.jsonl").write_text(json.dumps(row) + "\n")
    (state_dir / f"{digest}.gate.json").write_text(
        json.dumps({"prompt_id": 1, "records": {"1": [row]}})
    )
    agents_rule = call(
        "Bash",
        "g",
        {
            "command": f"th-rule.sh 'AGENTS.md:2-3 | {quote} | 구체적인 적용 방법을 기록한다'"
        },
    )
    assert judge(agents_rule + write)
    reads_path.write_text(json.dumps({str(agents): [[1, 20]]}))
    assert not judge(agents_rule + write)
    reads_path.write_text(json.dumps({str(agents): [[2, 3]]}))
    row["quote"] = "배수로 주행 가능 여부에 관한 충분히 긴 문장"
    (state_dir / "rule_ledger.jsonl").write_text(json.dumps(row) + "\n")
    (state_dir / f"{digest}.gate.json").write_text(
        json.dumps({"prompt_id": 1, "records": {"1": [row]}})
    )
    unrelated = call(
        "Bash",
        "i",
        {
            "command": f"th-rule.sh 'AGENTS.md:2-3 | {row['quote']} | 구체적인 적용 방법을 기록한다'"
        },
    )
    assert not judge(unrelated + write)
    (state_dir / f"{digest}.gate.json").unlink()
    assert not judge(read + rule + write)


def test_doc_lookup_scenario_coverage_and_prompt():
    scenario = next(s for s in ft._scenarios() if s.name == "문서 찾아 읽기")
    assert scenario.agent == "claude"
    assert "기준.md" not in scenario.prompt(Path("/tmp/ws"))
    for path in (
        "src/team_harness/doc_triggers.py",
        "scripts/th-rule.sh",
        "scripts/hooks/th-exec-pipeline.py",
    ):
        assert (scenario.name, "claude") in ft.select(ft._scenarios(), [path])


def test_results_skip_plain_string_messages(tmp_path: Path) -> None:
    records = [
        {"type": "system", "message": "plain text status"},
        {
            "message": {
                "content": [{"type": "tool_result", "content": "exit_code=127 token"}]
            }
        },
    ]
    run = ft.Run("claude", "", records, tmp_path, tmp_path)
    assert run.results() == ["exit_code=127 token"]
