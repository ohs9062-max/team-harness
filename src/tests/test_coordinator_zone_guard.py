"""Worker-only coordinator-zone PreToolUse guard regression tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from team_harness.coordinator_zone import coordinator_paths_in_command

REPO = Path(__file__).resolve().parents[2]
GUARD = REPO / "scripts" / "hooks" / "coordinator_zone_guard.py"


def run_guard(
    tmp_path: Path, payload: dict[str, object], **env: str
) -> dict[str, object]:
    result = subprocess.run(
        [sys.executable, str(GUARD)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
        cwd=tmp_path,
        env={
            **{
                k: v
                for k, v in os.environ.items()
                if k not in {"TH_WORKER_ALLOW_PATHS", "TH_WORKSPACE"}
            },
            "HOME": str(tmp_path),
            "TH_HARNESS_SRC": str(REPO / "src"),
            **env,
        },
    )
    return json.loads(result.stdout) if result.stdout else {}


def denied(value: dict[str, object]) -> bool:
    output = value.get("hookSpecificOutput", {})
    return isinstance(output, dict) and output.get("permissionDecision") == "deny"


@pytest.mark.parametrize(
    ("template", "blocked"),
    [
        ("cat >> design/decisions.md <<'EOF'\n{target}로 옮긴다\nEOF\n", False),
        (
            "*** Begin Patch\n*** Update File: design/decisions.md\n+{target}\n*** End Patch\n",
            False,
        ),
        ("*** Begin Patch\n*** Add File: {target}\n+text\n*** End Patch\n", True),
        (
            "*** Begin Patch\n*** Update File: {target}\n-old\n+new\n*** End Patch\n",
            True,
        ),
        ("*** Begin Patch\n*** Delete File: {target}\n*** End Patch\n", True),
        (
            "*** Begin Patch\n*** Update File: safe\n*** Move to: {target}\n*** End Patch\n",
            True,
        ),
        ("cat > {target} <<EOF\ntext\nEOF\n", True),
        ("python3 - <<PY\nopen('{target}')\nPY\n", True),
        ("cat <<-EOF\n\t{target}\n\tEOF\necho safe\n", False),
        ("tee {target} <<'END'\ntext\nEND\n", True),
        ("bash <<EOF\ncat {target}\nEOF\n", True),
        ("cat <<EOF\ntext\nEOF\ncat {target}\n", True),
        (
            "apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: safe\n+{target}\n*** End Patch\nPATCH\n",
            False,
        ),
        (
            "apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: {target}\n+x\n*** End Patch\nPATCH\n",
            True,
        ),
    ],
)
def test_literal_bodies_and_patch_headers(
    tmp_path: Path, template: str, blocked: bool
) -> None:
    target = tmp_path / "other" / ("." + "claude") / "archive"
    command = template.format(target=target)
    payload: dict[str, object] = {"tool_input": {"command": command}}
    assert denied(run_guard(tmp_path, payload, TH_ROLE="worker")) is blocked


def test_no_immediate_failed_advice_in_source_or_scripts() -> None:
    forbidden = "FAILED에 이유를" + " 쓰세요"
    for root in (REPO / "src", REPO / "scripts"):
        for path in root.rglob("*.py"):
            assert forbidden not in path.read_text(encoding="utf-8"), str(path)


def test_worker_guard_blocks_coordinator_zone_but_not_source_or_own_output(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    own_output = workspace / "_outputs" / "task"
    own_output.mkdir(parents=True)
    common = {
        "TH_ROLE": "worker",
        "TH_WORKSPACE": str(workspace),
        "TH_WORKER_OUTPUT_DIR": str(own_output),
    }

    def read(path: Path) -> dict[str, object]:
        return {
            "hook_event_name": "PreToolUse",
            "tool_name": "Read",
            "tool_input": {"file_path": str(path)},
        }

    result = run_guard(tmp_path, read(tmp_path / ".claude" / "workers.md"), **common)
    assert denied(result)
    output = result["hookSpecificOutput"]
    assert isinstance(output, dict)
    reason = output["permissionDecisionReason"]
    assert "다른 방법으로도 막히면" in reason
    assert "FAILED에 이유를" + " 쓰세요" not in reason
    assert denied(
        run_guard(
            tmp_path, read(workspace / "_outputs" / "other" / "WORKLOG.md"), **common
        )
    )
    assert not denied(run_guard(tmp_path, read(own_output / "WORKLOG.md"), **common))
    assert not denied(
        run_guard(tmp_path, read(workspace / "src" / "code.py"), **common)
    )


def test_worker_guard_allows_explicit_task_front_matter_path(tmp_path: Path) -> None:
    target = tmp_path / ".team-harness" / "worker_suffix.md"
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": f"cat {target}"},
    }
    result = run_guard(
        tmp_path,
        payload,
        TH_ROLE="worker",
        TH_WORKER_ALLOW_PATHS=json.dumps([str(target)]),
    )
    assert not denied(result)


def test_worker_guard_blocks_claude_directory_in_any_project(tmp_path: Path) -> None:
    other_project_record = tmp_path / "other-project" / ".claude" / "work_log.md"
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Read",
        "tool_input": {"file_path": str(other_project_record)},
    }
    common = {"TH_ROLE": "worker", "TH_WORKSPACE": str(tmp_path / "workspace")}

    assert denied(run_guard(tmp_path, payload, **common))
    assert not denied(
        run_guard(
            tmp_path,
            payload,
            TH_WORKER_ALLOW_PATHS=json.dumps([str(other_project_record)]),
            **common,
        )
    )
    for name in (".claude_backup", "claude"):
        allowed_path = tmp_path / "other-project" / name / "work_log.md"
        payload["tool_input"] = {"file_path": str(allowed_path)}
        assert not denied(run_guard(tmp_path, payload, **common))


def test_worker_guard_blocks_absolute_and_parent_claude_command_paths(
    tmp_path: Path,
) -> None:
    absolute = "/tmp/p/.claude/current_status.md"
    parent_relative = "../p/.claude/x.md"
    assert coordinator_paths_in_command(f"cat {absolute}", cwd=tmp_path) == [
        Path(absolute)
    ]
    assert coordinator_paths_in_command(f"cat {parent_relative}", cwd=tmp_path) == [
        (tmp_path / parent_relative).resolve()
    ]

    for command in (f"cat {absolute}", f"cat {parent_relative}"):
        assert denied(
            run_guard(
                tmp_path,
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "tool_input": {"command": command},
                },
                TH_ROLE="worker",
            )
        )


def test_worker_guard_handles_codex_payloads_and_allows_without_worker_role(
    tmp_path: Path,
) -> None:
    codex_payloads: list[dict[str, object]] = [
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "exec_command",
            "tool_input": {"cmd": "cat .claude/work_log.md"},
        },
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "shell",
            "tool_input": {"command": ["bash", "-lc", "cat .claude/work_log.md"]},
        },
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "cwd": str(tmp_path),
            "tool_input": {"command": "cat .claude/work_log.md"},
        },
    ]
    for payload in codex_payloads:
        assert denied(run_guard(tmp_path, payload, TH_ROLE="worker"))
        env = {k: v for k, v in os.environ.items() if k != "TH_ROLE"}
        env["HOME"] = str(tmp_path)
        env["TH_HARNESS_SRC"] = str(REPO / "src")
        res = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=True,
            cwd=tmp_path,
            env=env,
        )
        assert res.stdout == ""


def test_install_script_updates_claude_and_codex_hooks_idempotently(
    tmp_path: Path,
) -> None:
    install_script = REPO / "scripts" / "install-coordinator-zone-guard.sh"
    claude_settings = tmp_path / ".claude" / "settings.json"
    codex_hooks = tmp_path / ".codex" / "hooks.json"
    codex_backup = tmp_path / ".codex" / "hooks.json.bak_20261019c"
    codex_hooks.parent.mkdir(parents=True)
    initial_codex = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": ": orca-agent-hook-form=1;",
                            "timeout": 10,
                        }
                    ]
                }
            ]
        }
    }
    codex_hooks.write_text(json.dumps(initial_codex), encoding="utf-8")
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "TH_CLAUDE_HOOKS_DIR": str(tmp_path / ".claude" / "hooks"),
        "TH_CLAUDE_SETTINGS": str(claude_settings),
        "TH_CODEX_HOOKS": str(codex_hooks),
        "TH_CODEX_HOOKS_BACKUP": str(codex_backup),
    }
    subprocess.run(["bash", str(install_script)], check=True, env=env)
    subprocess.run(["bash", str(install_script)], check=True, env=env)

    assert codex_backup.exists()
    assert json.loads(codex_backup.read_text(encoding="utf-8")) == initial_codex
    updated = json.loads(codex_hooks.read_text(encoding="utf-8"))
    pre_tool_use = updated["hooks"]["PreToolUse"]
    assert len(pre_tool_use) == 2
    assert pre_tool_use[0]["hooks"][0]["command"] == ": orca-agent-hook-form=1;"
    assert "coordinator_zone_guard.py" in pre_tool_use[1]["hooks"][0]["command"]


def test_printf_escaped_newlines_allow_own_output(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    own = workspace / "_outputs" / "task"
    command = f"printf '...\\n출력: {own}\\n' > {own}/WORKLOG.md"
    assert not denied(
        run_guard(
            tmp_path,
            {"hook_event_name": "PreToolUse", "tool_input": {"cmd": command}},
            TH_ROLE="worker",
            TH_WORKSPACE=str(workspace),
            TH_WORKER_OUTPUT_DIR=str(own),
        )
    )


@pytest.mark.parametrize(
    "suffix", [".", ",", ";", ":", "!", "?", ")", "]", "}", ">", "'", '"', "`", ".),"]
)
def test_command_path_trailing_punctuation(tmp_path: Path, suffix: str) -> None:
    target = tmp_path / "outputs" / "runs" / "retrain_v19_test100_20261029"
    assert coordinator_paths_in_command(
        f"echo 'save to {target}{suffix} then'", cwd=tmp_path
    ) == [target]


def test_command_path_parentheses_and_escape(tmp_path: Path) -> None:
    target = tmp_path / "outputs" / "runs" / "x" / "STATUS"
    assert coordinator_paths_in_command(f"cat ({target})", cwd=tmp_path) == [target]
    assert coordinator_paths_in_command(f"printf '{target}\\n'", cwd=tmp_path) == [
        target
    ]


@pytest.mark.parametrize(
    "particle",
    ["에", "을", "를", "은", "는", "이", "가", "로", "으로", "의", "와", "과", "도"],
)
def test_command_path_korean_particle(tmp_path: Path, particle: str) -> None:
    target = tmp_path / "outputs" / "runs" / "abc_1029"
    assert coordinator_paths_in_command(f"echo {target}{particle}", cwd=tmp_path) == [
        target
    ]


def test_existing_korean_path_and_parent_directory(tmp_path: Path) -> None:
    target = tmp_path / "outputs" / "runs" / "한글이"
    target.mkdir(parents=True)
    assert coordinator_paths_in_command(f"cat {target}", cwd=tmp_path) == [target]
    assert coordinator_paths_in_command(f"cat {target}/..", cwd=tmp_path) == [
        target.parent
    ]
    assert coordinator_paths_in_command(f"cat {target}/.", cwd=tmp_path) == [target]


def test_guard_allows_both_path_variants_and_denies_other(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    own = workspace / "outputs" / "runs" / "abc_1029"
    original = workspace / "outputs" / "runs" / "abc_1029에"
    common = {
        "TH_ROLE": "worker",
        "TH_WORKSPACE": str(workspace),
        "TH_WORKER_OUTPUT_DIR": str(own),
    }

    def check(path: Path, **env: str) -> bool:
        return denied(
            run_guard(
                tmp_path,
                {
                    "hook_event_name": "PreToolUse",
                    "tool_input": {"cmd": f"echo {path}"},
                },
                **env,
            )
        )

    assert not check(Path(str(own) + "."), **common)
    assert not check(original, **common)
    assert not check(original, **{**common, "TH_WORKER_OUTPUT_DIR": str(original)})
    assert not check(
        original,
        **{
            **common,
            "TH_WORKER_OUTPUT_DIR": "",
            "TH_WORKER_ALLOW_PATHS": json.dumps([str(original)]),
        },
    )
    assert check(workspace / "outputs" / "runs" / "other", **common)


@pytest.mark.parametrize(
    ("template", "blocked"),
    [
        (
            "rg -n 'events.log|_outputs/|archive.last|\\\\.claude/archive' {own}/samples/*/task.md",
            False,
        ),
        ("rg PAT {target}", True),
        ("grep -e '{target}' {own}/file", False),
        ("grep -e PAT {target}", True),
        ("sed -n 's/{target}/y/p' {own}/file", False),
        ("awk '/{target}/' {own}/file", False),
        ("rg '{target}' {own}/file | grep -e '{target}' {own}/file", False),
        ("rg '{target}' {own}/file | grep PAT {target}", True),
        ("rg -f {target} {own}/file", True),
        ("perl -ne 'print if /{target}/' {own}/file", False),
        ("ag '{target}' {own}/file && fgrep '{target}' {own}/file", False),
        ("rg --unknown '{target}' {own}/file", True),
    ],
)
def test_search_pattern_arguments(tmp_path: Path, template: str, blocked: bool) -> None:
    own = tmp_path / "_outputs" / "own"
    target = tmp_path / "other" / ("." + "claude") / "archive"
    command = template.format(own=own, target=target)
    payload: dict[str, object] = {"tool_input": {"command": command}}
    assert (
        denied(run_guard(tmp_path, payload, TH_ROLE="worker", TH_OUTPUT_DIR=str(own)))
        is blocked
    )


def test_brief_reads_and_ancestors(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    own = ws / "outputs/runs/full3d_20261208/current"
    own.mkdir(parents=True)
    (own / "task.md").write_text(
        f"full3d_20261208/link/ba\n{tmp_path}/.claude/secret\n"
    )
    env = {
        "TH_ROLE": "worker",
        "TH_WORKSPACE": str(ws),
        "TH_WORKER_OUTPUT_DIR": str(own),
    }

    def check(command: str) -> bool:
        return denied(
            run_guard(
                tmp_path,
                {"tool_name": "Bash", "tool_input": {"command": command}},
                **env,
            )
        )

    target = ws / "outputs/runs/full3d_20261208/link/ba"
    assert not check(f"ls {target}")
    assert not check(f"ls {own.parent}")
    assert not check(f"ls {ws}/outputs/runs")
    assert check(f"cat {target.parent}/secret")
    assert check(f"cat {tmp_path}/.claude/secret")
    for command in (
        f"echo x > {target}/x",
        f"rm {target}/x",
        f"mv x {target}/x",
        f"cp x {target}/x",
        f"tee {target}/x",
        f"sed -i s/x/y/ {target}/x",
        f"touch {target}/x",
        f"mkdir {target}/x",
        f"python3 -c \"open('{target}/x','w')\"",
        f"python3 -c \"__import__('os').unlink('{target}/x')\"",
    ):
        assert check(command), command
    for tool in ("Write", "Edit"):
        assert denied(
            run_guard(
                tmp_path,
                {"tool_name": tool, "tool_input": {"file_path": str(target / "x")}},
                **env,
            )
        )
    assert check(
        f"apply_patch <<'EOF'\n*** Begin Patch\n*** Update File: {target}/x\n+x\n*** End Patch\nEOF"
    )


def test_recorded_read_commands(tmp_path: Path) -> None:
    import re

    cases = json.loads((REPO / "src/tests/data/zone_real_reads.json").read_text())
    own = tmp_path / "own"
    own.mkdir()
    for case in cases[2:]:
        command = case["command"]
        paths = re.findall(r"(/[\w./+-]+/outputs/runs/[\w.-]+)", command)
        workspace = paths[0].split("/outputs/runs/")[0]
        env = {
            "TH_ROLE": "worker",
            "TH_WORKSPACE": workspace,
            "TH_WORKER_OUTPUT_DIR": str(own),
        }
        payload = {
            "tool_name": "Bash",
            "cwd": case["cwd"],
            "tool_input": {"command": command},
        }
        (own / "task.md").write_text("\n".join(paths))
        assert not denied(run_guard(tmp_path, payload, **env)), command
        (own / "task.md").write_text("unrelated")
        assert denied(run_guard(tmp_path, payload, **env)), command


def test_compound_reads_and_writes(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    own = ws / "_outputs" / "own"
    own.mkdir(parents=True)
    target = ws / "_outputs" / "other"
    (own / "task.md").write_text("_outputs/other")
    env = {
        "TH_ROLE": "worker",
        "TH_WORKSPACE": str(ws),
        "TH_WORKER_OUTPUT_DIR": str(own),
    }

    def check(command: str) -> bool:
        return denied(
            run_guard(
                tmp_path,
                {"tool_name": "Bash", "tool_input": {"command": command}},
                **env,
            )
        )

    for command in (
        f"ls {target}; rg x {target} | grep x && wc {target} || sort {target}",
        f"find {target} -type f 2>/dev/null",
        f"sed -n '1,2p' {target} >/dev/null",
        f"python3 -c \"print('abc'.replace('a','b')); open('{target}')\"",
        f"python3 - <<'PY'\nfrom pathlib import Path\nprint(Path('{target}').read_text())\nPY",
    ):
        assert not check(command), command
    for command in (
        f"ls {target}; rm -rf {target}",
        f"cat {target} | tee {target}/x",
        f"find {target} -delete",
        f"sed -i s/x/y/ {target}",
        f"python3 -c \"from pathlib import Path; Path('{target}').unlink()\"",
        f"python3 -c \"open('{target}', 'w')\"",
        f"cat {target} > {target}/x",
        f"sort -o {target}/x {target}",
        f"python3 -c \"from pathlib import Path; Path('{target}').replace('x')\"",
    ):
        assert check(command), command
    (own / "task.md").write_text("_outputs\nother")
    assert check(f"ls {target}")
    assert not check(f"ls {own.parent}")


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("sed -n '1w out' input", False),
        ("uniq input output", False),
        ("diff --output=out a b", False),
        ("rg --pre 'rm' x input", False),
        ("python3 -c \"from os import remove as r; r('x')\"", False),
        ("python3 -c \"import shutil as s; s.rmtree('x')\"", False),
        ("python3 -c \"import cv2; cv2.imwrite('x', a)\"", False),
        ("python3 -c \"print(open('x').read().replace('a','b'))\"", True),
        ("python3 -c \"from pathlib import Path as P; P('x').replace('y')\"", False),
        (
            "python3 -c \"from pathlib import Path; p = Path('x'); p.replace('y')\"",
            False,
        ),
        ("python3 -c \"import sys; sys.stdout.write('ok')\"", True),
    ],
)
def test_read_classifier_mutations(command: str, expected: bool) -> None:
    from team_harness.coordinator_zone import _shell_read_only

    assert _shell_read_only(command) is expected
