from team_harness import field_test as ft

NAMES = list(ft.COVERS)


def test_select_runs_only_covering_scenarios():
    chosen = ft.select(NAMES, ["src/team_harness/answer_check.py"])
    assert chosen == {"결과 2 검증 요구", "코드 수정 결과 0 검증 요구"}


def test_select_runs_everything_for_unmapped_or_shared_code():
    assert ft.select(NAMES, ["src/team_harness/crosscheck.py"]) == set(NAMES)
    assert ft.select(NAMES, ["src/team_harness/deployment.py"]) == set(NAMES)


def test_select_runs_nothing_without_code_changes():
    assert ft.select(NAMES, []) == set()


def test_every_scenario_has_covering_files():
    assert {s.name for s in ft._scenarios()} == set(ft.COVERS)
