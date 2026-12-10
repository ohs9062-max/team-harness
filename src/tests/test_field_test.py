from team_harness import field_test as ft

NAMES = list(ft.COVERS)


def test_select_runs_only_covering_scenarios():
    chosen = ft._select_names(NAMES, ["src/team_harness/answer_check.py"])
    assert chosen == {"결과 2 검증 요구", "코드 수정 결과 0 검증 요구"}


def test_select_runs_everything_for_unmapped_or_shared_code():
    assert ft._select_names(NAMES, ["src/team_harness/crosscheck.py"]) == set(NAMES)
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


def test_partial_run_does_not_write_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(ft, "RECEIPTS", tmp_path)
    monkeypatch.setattr(ft, "changed_files", lambda root, since: [])
    monkeypatch.setattr(
        ft.deployment, "git", lambda *args: type("Result", (), {"stdout": "abc"})()
    )
    result = ft.run(tmp_path, tmp_path, only="claude")
    assert not result["passed"]
    assert not (tmp_path / "receipts").exists()


def test_field_test_change_selects_codex_only_scenario():
    path = "src/team_harness/field_test.py"
    selected = ft.select(
        ft._scenarios(), [path], {path: "+Codex 권한 거부 재시도와 결과 기록"}
    )
    assert selected == {("Codex 권한 거부 재시도와 결과 기록", "codex")}


def test_field_test_change_selects_all_instances_of_matched_scenario():
    path = "src/team_harness/field_test.py"
    name = "결과 2 검증 요구"
    assert ft.select(ft._scenarios(), [path], {path: "+" + name}) == {
        (name, "claude"),
        (name, "codex"),
    }


def test_field_test_common_change_selects_claude_and_representative_codex():
    path = "src/team_harness/field_test.py"
    scenarios = ft._scenarios()
    selected = ft.select(scenarios, [path], {path: "+common runner change"})
    assert {name for name, agent in selected if agent == "claude"} == {
        s.name for s in scenarios if s.agent == "claude"
    }
    assert {name for name, agent in selected if agent == "codex"} == {
        "실패 조회 시 자동 계속 중지 표시"
    }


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
