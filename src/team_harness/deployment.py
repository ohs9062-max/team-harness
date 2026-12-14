"""Deploy one pushed checkout to global commands, policies and worktrees."""

from __future__ import annotations

import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib

from team_harness.hook_identity import managed_hook

ROOT = Path(__file__).resolve().parents[2]


def git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def atomic_write(path: Path, content: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.deploy.{os.getpid()}")
    try:
        temporary.write_bytes(content)
        if mode is not None:
            temporary.chmod(mode)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def backup(path: Path, home: Path) -> None:
    if not path.is_symlink() and not path.is_file():
        return
    key = hashlib.sha256(str(path).encode()).hexdigest()[:12]
    content = str(path.readlink()).encode() if path.is_symlink() else path.read_bytes()
    kind = "link" if path.is_symlink() else "file"
    fingerprint = kind + "-" + hashlib.sha256(content).hexdigest()[:12]
    target = (
        home
        / ".team-harness/deployment-backups"
        / f"{datetime.now():%Y%m%dT%H%M%S}-{key}-{fingerprint}-{path.name}"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists() and not target.is_symlink():
        if path.is_symlink():
            target.symlink_to(path.readlink())
        else:
            shutil.copy2(path, target)


def install_file(source: Path, target: Path, home: Path) -> None:
    mode = source.stat().st_mode & 0o777
    if (
        not target.is_symlink()
        and target.is_file()
        and source.read_bytes() == target.read_bytes()
        and target.stat().st_mode & 0o777 == mode
    ):
        return
    backup(target, home)
    atomic_write(target, source.read_bytes(), mode)


def remember_policy(path: Path, directory: Path) -> None:
    if not path.is_file():
        return
    content = path.read_bytes()
    history = directory / "policy_history"
    target = history / (hashlib.sha256(content).hexdigest() + ".md")
    atomic_write(target, content, 0o600)
    for old in sorted(
        history.glob("[0-9a-f]" * 64 + ".md"),
        key=lambda p: p.stat().st_mtime_ns,
        reverse=True,
    )[20:]:
        old.unlink()


def install_link(source: Path, target: Path, home: Path) -> None:
    if target.is_symlink() and target.resolve() == source.resolve():
        return
    backup(target, home)
    temporary = target.with_name(f".{target.name}.deploy.{os.getpid()}")
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(source)
    temporary.replace(target)


SHIM_BEGIN = "# >>> team-harness shim >>>"
SHIM_END = "# <<< team-harness shim <<<"


def _shim_block() -> str:
    return (
        SHIM_BEGIN
        + "\n"
        + 'export PATH="$HOME/.team-harness/shim/bin:$PATH"\n'
        + SHIM_END
        + "\n"
    )


def _without_shim_block(text: str) -> str:
    return re.sub(
        r"(?m)^" + re.escape(SHIM_BEGIN) + r"\n.*?^" + re.escape(SHIM_END) + r"\n?",
        "",
        text,
        flags=re.S,
    )


def install_shim(root: Path, home: Path) -> None:
    directory = home / ".team-harness/shim/bin"
    directory.mkdir(parents=True, exist_ok=True)
    for tool in ("codex", "agy", "claude"):
        install_link(root / "shim" / tool, directory / tool, home)
    for name in (".bashrc", ".profile"):
        target = home / name
        old = target.read_text() if target.exists() else ""
        clean = _without_shim_block(old)
        new = (
            clean + ("\n" if clean and not clean.endswith("\n") else "") + _shim_block()
        )
        if old != new:
            backup(target, home)
            atomic_write(
                target,
                new.encode(),
                (target.stat().st_mode & 0o777) if target.exists() else 0o644,
            )


def enable_shim(root: Path, home: Path) -> None:
    marker = home / ".team-harness/shim/enabled"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    install_shim(root, home)


def remove_shim(root: Path, home: Path) -> None:
    (home / ".team-harness/shim/enabled").unlink(missing_ok=True)
    for name in (".bashrc", ".profile"):
        target = home / name
        if target.is_file():
            old = target.read_text()
            new = _without_shim_block(old)
            if old != new:
                backup(target, home)
                atomic_write(target, new.encode(), target.stat().st_mode & 0o777)
    for tool in ("codex", "agy", "claude"):
        target = home / ".team-harness/shim/bin" / tool
        if target.is_symlink() and target.resolve() == (root / "shim" / tool).resolve():
            target.unlink()


def shim_status(root: Path, home: Path) -> str:
    links = all(
        (home / ".team-harness/shim/bin" / tool).is_symlink()
        and (home / ".team-harness/shim/bin" / tool).resolve()
        == (root / "shim" / tool).resolve()
        for tool in ("codex", "agy", "claude")
    )
    blocks = all(
        (home / name).is_file() and (home / name).read_text().count(_shim_block()) == 1
        for name in (".bashrc", ".profile")
    )
    return "installed" if links and blocks else "absent or drift"


def shim_status_display(root: Path, home: Path) -> str:
    enabled = (home / ".team-harness/shim/enabled").is_file()
    return f"{'켜짐' if enabled else '꺼짐'} ({shim_status(root, home)})"


INSTALLER_ASSETS = (
    ".claude/CLAUDE.md",
    ".codex/AGENTS.md",
    ".gemini/GEMINI.md",
    ".agy/AGENTS.md",
    ".agy/INSTRUCTIONS.md",
    ".config/agy/AGENTS.md",
    ".claude/settings.json",
    ".codex/hooks.json",
    ".codex/config.toml",
    ".codex/hooks/th-exec-pipeline.py",
    ".codex/hooks/th-codex-guard.py",
    ".codex/hooks/th-answer-check.py",
    ".gemini/config/hooks.json",
    ".gemini/hooks/th-exec-pipeline.py",
    ".gemini/hooks/th-answer-check.py",
    ".claude/hooks/image_guard.py",
    ".claude/hooks/coordinator_zone_guard.py",
    ".claude/hooks/th-exec-pipeline.py",
    ".claude/hooks/th-answer-check.py",
)


def _codex_trust_hash(event: str, matcher: str, command: str) -> str:
    identity: dict = {
        "event_name": event,
        "hooks": [
            {"type": "command", "command": command, "async": False, "timeout": 600}
        ],
    }
    # Codex leaves matcher out of the identity for groups without one (Stop);
    # an empty string yields a hash Codex never trusts and the hook is skipped.
    if matcher:
        identity["matcher"] = matcher
    encoded = json.dumps(
        identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()


def _register_codex_trust(config: Path, records: dict[str, str]) -> None:
    text = config.read_text() if config.exists() else ""
    parsed = tomllib.loads(text)
    states = parsed.get("hooks", {}).get("state", {})
    for key, fingerprint in records.items():
        existing = states.get(key, {})
        if (
            existing.get("enabled") is True
            and existing.get("trusted_hash") == fingerprint
        ):
            continue
        header = f"[hooks.state.{json.dumps(key, ensure_ascii=False)}]"
        boundaries = []
        for candidate in re.finditer(r"(?m)^[ \t]*\[[^\n]*", text):
            try:
                tomllib.loads(text[: candidate.start()])
            except tomllib.TOMLDecodeError:
                continue
            boundaries.append(candidate)
        match = next(
            (
                candidate
                for candidate in boundaries
                if re.fullmatch(
                    r"[ \t]*" + re.escape(header) + r"[ \t]*(?:\#.*)?",
                    candidate.group(),
                )
            ),
            None,
        )
        if match:
            stop = next(
                (item.start() for item in boundaries if item.start() > match.start()),
                len(text),
            )
            body = text[match.end() : stop]
            for name, value in (
                ("enabled", "true"),
                ("trusted_hash", json.dumps(fingerprint)),
            ):
                pattern = rf"(?m)^([ \t]*{name}[ \t]*=[ \t]*)[^\n#]*(.*)$"
                if re.search(pattern, body):
                    body = re.sub(
                        pattern,
                        lambda m, value=value: m.group(1) + value + m.group(2),
                        body,
                        count=1,
                    )
                else:
                    body = "\n" + name + " = " + value + body
            text = text[: match.end()] + body + text[stop:]
        elif key in states:
            raise ValueError(f"cannot safely edit Codex hook state: {key}")
        else:
            text += (
                ("\n" if text and not text.endswith("\n") else "")
                + f"\n{header}\nenabled = true\ntrusted_hash = {json.dumps(fingerprint)}\n"
            )
    tomllib.loads(text)
    config.parent.mkdir(parents=True, exist_ok=True)
    if not config.exists() or config.read_text() != text:
        config.write_text(text)


def install_hooks(root: Path, home: Path) -> dict[str, str]:
    """Prepare installer output privately, then back up only changed assets.

    Installers merge into a copy of the user's files, so a parse failure cannot
    leave half-written live settings. Only declared assets are promoted; their
    contents and credentials never enter deployment output.
    """
    installed = {}
    with tempfile.TemporaryDirectory(
        prefix="deployment-stage-", dir=home / ".team-harness"
    ) as stage_name:
        stage = Path(stage_name)
        for relative in INSTALLER_ASSETS:
            source = home / relative
            if source.is_file():
                target = stage / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        environment = dict(
            os.environ,
            HOME=str(stage),
            TH_INSTALL_TARGET_HOME=str(home),
            TH_CLAUDE_HOOKS_DIR=str(stage / ".claude/hooks"),
            TH_CLAUDE_SETTINGS=str(stage / ".claude/settings.json"),
            TH_CODEX_HOOKS=str(stage / ".codex/hooks.json"),
            TH_CODEX_HOOKS_BACKUP=str(stage / ".codex/hooks.json.before-deployment"),
        )
        for name in (
            "install-journal-rule.sh",
            "install-image-guard.sh",
            "install-coordinator-zone-guard.sh",
            "install-exec-pipeline-hook.sh",
        ):
            script = root / "scripts" / name
            if not script.is_file():
                raise ValueError(f"deployment installer missing: {script}")
            setup = subprocess.run(
                ["bash", str(script)],
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )
            if setup.returncode:
                raise RuntimeError(f"{name}: {setup.stderr.strip()}")
        # Extend the installed Claude pre-hook without changing the Bash matcher.
        claude_settings = stage / ".claude/settings.json"
        claude_data = json.loads(claude_settings.read_text())
        pre_entries = claude_data.setdefault("hooks", {}).setdefault("PreToolUse", [])
        bash_entry = next(
            entry
            for entry in pre_entries
            if entry.get("matcher") == "^Bash$"
            and any(
                "th-exec-pipeline.py" in item.get("command", "")
                for item in entry.get("hooks", [])
            )
        )
        exec_hook = next(
            item
            for item in bash_entry["hooks"]
            if "th-exec-pipeline.py" in item.get("command", "")
        )
        pre_entries.append({"matcher": "^(Write|Edit)$", "hooks": [exec_hook.copy()]})
        pre_entries.append({"matcher": "^Read$", "hooks": [exec_hook.copy()]})
        prompt_entries = claude_data["hooks"].setdefault("UserPromptSubmit", [])
        for entry in prompt_entries:
            entry["hooks"] = [
                item
                for item in entry.get("hooks", [])
                if not managed_hook(
                    item,
                    [
                        home / ".claude/hooks/th-exec-pipeline.py",
                        "~/.claude/hooks/th-exec-pipeline.py",
                    ],
                    allowed_env={"TH_HARNESS_SRC": str(root / "src")},
                )
            ]
        prompt_entries[:] = [entry for entry in prompt_entries if entry.get("hooks")]
        prompt_entries.append({"hooks": [exec_hook.copy()]})
        claude_settings.write_text(
            json.dumps(claude_data, ensure_ascii=False, indent=2) + "\n"
        )
        codex_hook = stage / ".codex/hooks/th-exec-pipeline.py"
        codex_hook.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / "scripts/hooks/th-exec-pipeline.py", codex_hook)
        codex_settings = stage / ".codex/hooks.json"
        data = json.loads(codex_settings.read_text()) if codex_settings.exists() else {}
        hook_path = home / ".codex/hooks/th-exec-pipeline.py"
        command = f"TH_HARNESS_SRC={shlex.quote(str(root / 'src'))} python3 {shlex.quote(str(hook_path))} --codex"
        hooks = data.setdefault("hooks", {})
        trust_records = {}
        guard_path = home / ".codex/hooks/th-codex-guard.py"
        shutil.copy2(
            root / "scripts/hooks/th-codex-guard.py",
            stage / ".codex/hooks/th-codex-guard.py",
        )
        guard_command = f"TH_HARNESS_SRC={shlex.quote(str(root / 'src'))} python3 {shlex.quote(str(guard_path))}"
        for event in ("PreToolUse", "PostToolUse"):
            entries = hooks.setdefault(event, [])
            for entry in entries:
                entry["hooks"] = [
                    item
                    for item in entry.get("hooks", [])
                    if not managed_hook(
                        item,
                        [hook_path],
                        allowed_args=[("--codex",)],
                        allowed_env={"TH_HARNESS_SRC": str(root / "src")},
                    )
                    and not managed_hook(
                        item,
                        [guard_path],
                        allowed_env={"TH_HARNESS_SRC": str(root / "src")},
                    )
                ]
            entries[:] = [entry for entry in entries if entry.get("hooks")]
            target = next(
                (entry for entry in entries if entry.get("matcher") == "^Bash$"), None
            )
            if target is None:
                target = {"matcher": "^Bash$", "hooks": []}
                entries.append(target)
            label = "pre_tool_use" if event == "PreToolUse" else "post_tool_use"
            for hook_command in (guard_command, command):
                target["hooks"].append({"type": "command", "command": hook_command})
                key = f"{home / '.codex/hooks.json'}:{label}:{entries.index(target)}:{len(target['hooks']) - 1}"
                trust_records[key] = _codex_trust_hash(label, "^Bash$", hook_command)
        entries = hooks.setdefault("UserPromptSubmit", [])
        for entry in entries:
            entry["hooks"] = [
                item
                for item in entry.get("hooks", [])
                if not managed_hook(
                    item,
                    [guard_path],
                    allowed_env={"TH_HARNESS_SRC": str(root / "src")},
                )
            ]
        entries[:] = [entry for entry in entries if entry.get("hooks")]
        entries.append({"hooks": [{"type": "command", "command": guard_command}]})
        key = f"{home / '.codex/hooks.json'}:user_prompt_submit:{len(entries) - 1}:0"
        trust_records[key] = _codex_trust_hash("user_prompt_submit", "", guard_command)
        answer_path = home / ".codex/hooks/th-answer-check.py"
        shutil.copy2(
            root / "scripts/hooks/th-answer-check.py",
            stage / ".codex/hooks/th-answer-check.py",
        )
        answer_command = f"TH_HARNESS_SRC={shlex.quote(str(root / 'src'))} python3 {shlex.quote(str(answer_path))} --codex"
        entries = hooks.setdefault("Stop", [])
        for entry in entries:
            entry["hooks"] = [
                item
                for item in entry.get("hooks", [])
                if not managed_hook(
                    item,
                    [answer_path],
                    allowed_args=[("--codex",)],
                    allowed_env={"TH_HARNESS_SRC": str(root / "src")},
                )
            ]
        entries[:] = [entry for entry in entries if entry.get("hooks")]
        entries.append({"hooks": [{"type": "command", "command": answer_command}]})
        key = f"{home / '.codex/hooks.json'}:stop:{len(entries) - 1}:0"
        trust_records[key] = _codex_trust_hash("stop", "", answer_command)
        codex_settings.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        _register_codex_trust(stage / ".codex/config.toml", trust_records)
        agy_hook = stage / ".gemini/hooks/th-exec-pipeline.py"
        agy_hook.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / "scripts/hooks/th-exec-pipeline.py", agy_hook)
        agy_settings = stage / ".gemini/config/hooks.json"
        agy_settings.parent.mkdir(parents=True, exist_ok=True)
        agy_data = json.loads(agy_settings.read_text()) if agy_settings.exists() else {}
        agy_command = f"TH_HARNESS_SRC={shlex.quote(str(root / 'src'))} python3 {shlex.quote(str(home / '.gemini/hooks/th-exec-pipeline.py'))} --agy"
        agy_data["team-harness-exec"] = {
            event: [
                {
                    "matcher": "run_command",
                    "hooks": [
                        {"type": "command", "command": agy_command, "timeout": 30}
                    ],
                }
            ]
            for event in ("PreToolUse", "PostToolUse")
        }
        shutil.copy2(
            root / "scripts/hooks/th-answer-check.py",
            stage / ".gemini/hooks/th-answer-check.py",
        )
        agy_answer = home / ".gemini/hooks/th-answer-check.py"
        agy_data["team-harness-answer-check"] = {
            "Stop": [
                {
                    "type": "command",
                    "command": f"TH_HARNESS_SRC={shlex.quote(str(root / 'src'))} python3 {shlex.quote(str(agy_answer))} --agy",
                    "timeout": 30,
                }
            ]
        }
        agy_settings.write_text(
            json.dumps(agy_data, ensure_ascii=False, indent=2) + "\n"
        )
        for relative in INSTALLER_ASSETS:
            source = stage / relative
            if source.is_file():
                target = home / relative
                install_file(source, target, home)
                installed[str(target)] = digest(target)
    return installed


def _coordinator_body(text: str) -> tuple[int, int] | None:
    """Find real table boundaries, ignoring examples inside TOML strings/arrays.

    A header-looking line inside a value has an incomplete TOML prefix. Let
    the standard parser distinguish it instead of inventing a second lexer.
    """
    start = None
    for match in re.finditer(r"(?m)^[ \t]*\[[^\n]*", text):
        try:
            tomllib.loads(text[: match.start()])
            header = tomllib.loads(match.group())
        except tomllib.TOMLDecodeError:
            continue
        if start is not None:
            return start, match.start()
        if header == {"coordinator": {}}:
            start = match.end()
    return (start, len(text)) if start is not None else None


def merge_config(path: Path, home: Path) -> None:
    text = path.read_text(encoding="utf-8") if path.exists() else "[coordinator]\n"
    data = tomllib.loads(text)
    coordinator = data.get("coordinator", {})
    if not isinstance(coordinator, dict):
        raise ValueError("coordinator must be a TOML table")
    bounds = _coordinator_body(text)
    if bounds is None:
        text += "\n[coordinator]\n"
        bounds = _coordinator_body(text)
    assert bounds is not None
    start, end = bounds
    section = text[start:end]
    prompt = coordinator.get("system_prompt", "")
    # Migrate only the identifiable legacy managed prompt in THIS table.
    # Never match another table's field or an example inside a quoted value.
    if isinstance(prompt, str) and prompt.lstrip().startswith(
        "## Coordinator policy: minimize tokens"
    ):
        experiment = re.search(r"(?ms)^- Experiment design check.*?(?=^- |\Z)", prompt)
        retained = experiment.group().strip() if experiment else ""
        for match in re.finditer(r"(?m)^[ \t]*system_prompt[ \t]*=[ \t]*", section):
            try:
                tomllib.loads(section[: match.start()])
            except tomllib.TOMLDecodeError:
                continue
            # Find the complete parsed value, not the first quote-like
            # delimiter: escaped triple quotes can occur inside a prompt.
            value_end = None
            for quotes in re.finditer(r"[\"']+", section[match.end() :]):
                candidate = match.end() + quotes.end()
                try:
                    prefix = tomllib.loads(section[:candidate])
                except tomllib.TOMLDecodeError:
                    continue
                if prefix.get("system_prompt") == prompt:
                    value_end = candidate
                    break
            if value_end is None:
                raise ValueError("cannot safely locate the managed prompt value")
            section = (
                section[: match.end()] + json.dumps(retained) + section[value_end:]
            )
            break
    for name, value in (
        ("operating_policy_file", "operating_policy.md"),
        ("worker_suffix_file", "worker_suffix.md"),
    ):
        if name not in coordinator:
            section = section.rstrip() + f'\n{name} = "{value}"\n'
    updated = text[:start] + section + text[end:]
    tomllib.loads(updated)  # Validate before replacing a working configuration.
    if not path.exists() or path.read_text() != updated:
        backup(path, home)
        atomic_write(path, updated.encode(), 0o600)


def worktrees(root: Path) -> list[Path]:
    result = git(root, "worktree", "list", "--porcelain", "-z")
    if result.returncode:
        raise RuntimeError(result.stderr)
    return [
        Path(item.removeprefix("worktree "))
        for item in result.stdout.split("\0")
        if item.startswith("worktree ")
    ]


def excluded_worktree(path: Path, main_worktree: Path) -> str:
    if path.resolve().is_relative_to((main_worktree / "_outputs").resolve()):
        return "task worktree; preserved as evidence"
    if ".th_docs" in path.parts:
        return "documentation migration artifact; preserved for inspection"
    return ""


def sync_worktrees(root: Path, revision: str) -> list[dict[str, str]]:
    results = []
    paths = worktrees(root)
    for path in paths:
        if reason := excluded_worktree(path, paths[0]):
            results.append({"path": str(path), "state": "excluded", "reason": reason})
            continue
        head = git(path, "rev-parse", "HEAD").stdout.strip()
        if head == revision:
            results.append({"path": str(path), "state": "current"})
            continue
        if not git(path, "merge-base", "--is-ancestor", revision, "HEAD").returncode:
            results.append(
                {
                    "path": str(path),
                    "state": "contains_revision",
                    "reason": "deployed revision present; local commits preserved",
                }
            )
            continue
        if git(path, "merge-base", "--is-ancestor", "HEAD", revision).returncode:
            results.append(
                {
                    "path": str(path),
                    "state": "blocked",
                    "reason": "diverged history; global commands are current",
                }
            )
            continue
        # Git refuses overlapping edits and untracked-file collisions. Never
        # stash, reset, force-checkout or merge a diverged branch automatically.
        result = git(path, "merge", "--ff-only", "--no-edit", revision)
        results.append(
            {
                "path": str(path),
                "state": "updated" if not result.returncode else "blocked",
                "reason": (result.stderr or result.stdout).strip()[-1000:],
            }
        )
    return results


def _git_global_env(home: Path) -> dict[str, str]:
    env = os.environ.copy()
    if Path(env.get("HOME", "")) != home:
        env.pop("GIT_CONFIG_GLOBAL", None)
        env.pop("XDG_CONFIG_HOME", None)
    env["HOME"] = str(home)
    return env


def _git_global_target(home: Path, env: dict[str, str]) -> Path:
    if env.get("GIT_CONFIG_GLOBAL"):
        return Path(env["GIT_CONFIG_GLOBAL"])
    config = home / ".gitconfig"
    xdg = Path(env.get("XDG_CONFIG_HOME", str(home / ".config"))) / "git/config"
    return xdg if not config.exists() and xdg.exists() else config


def git_hook_status(home: Path) -> str:
    result = subprocess.run(
        ["git", "config", "--global", "--get-all", "core.hooksPath"],
        env=_git_global_env(home),
        capture_output=True,
        text=True,
        check=False,
    )
    values = result.stdout.splitlines()
    expected = str(home / ".team-harness/githooks")
    if values and values != [expected]:
        return f"blocked: existing core.hooksPath={', '.join(values)}"
    return "installed" if values else "not installed"


def install_git_hooks(root: Path, home: Path) -> str:
    state = git_hook_status(home)
    if state.startswith("blocked:"):
        return state
    target = home / ".team-harness/githooks"
    for source_hook in sorted((root / "githooks").iterdir()):
        if source_hook.is_file():
            install_file(source_hook, target / source_hook.name, home)
    source = target / ".source"
    content = (str(root.resolve()) + "\n").encode()
    if not source.is_file() or source.read_bytes() != content:
        backup(source, home)
        atomic_write(source, content, 0o600)
    if state != "installed":
        env = _git_global_env(home)
        backup(_git_global_target(home, env), home)
        subprocess.run(
            ["git", "config", "--global", "core.hooksPath", str(target)],
            env=env,
            check=True,
            capture_output=True,
        )
    return "installed"


def apply(root: Path = ROOT, home: Path | None = None, candidate: bool = False) -> dict:
    """Deploy; candidate=True stages an unpushed commit into a throwaway HOME."""
    home = home or Path.home()
    if candidate and home.resolve() == Path(pwd.getpwuid(os.getuid()).pw_dir).resolve():
        raise ValueError("candidate deployment only targets a throwaway HOME")
    directory = home / ".team-harness"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "deployment.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        revision = git(root, "rev-parse", "HEAD").stdout.strip()
        if not revision or git(root, "diff", "--quiet", "HEAD").returncode:
            raise ValueError(
                "commit and validate tracked changes before global deployment"
            )
        if (
            not candidate
            and git(
                root,
                "merge-base",
                "--is-ancestor",
                revision,
                "refs/remotes/origin/main",
            ).returncode
        ):
            raise ValueError(
                "push the candidate to origin/main before global deployment"
            )
        installed = {}
        links = {}
        for relative, target in (
            ("design/designs/operating_policy.md", directory / "operating_policy.md"),
            ("design/user_config/worker_suffix.md", directory / "worker_suffix.md"),
        ):
            if relative == "design/designs/operating_policy.md":
                remember_policy(target, directory)
            install_file(root / relative, target, home)
            if relative == "design/designs/operating_policy.md":
                remember_policy(target, directory)
            installed[str(target)] = digest(target)
        for skill in ("orca-harness-protocol", "team-harness"):
            for client in (".agents", ".claude", ".codex"):
                target = home / client / "skills" / skill / "SKILL.md"
                install_file(root / "skills" / skill / "SKILL.md", target, home)
                installed[str(target)] = digest(target)
        merge_config(directory / "config.toml", home)
        # Include user overrides in the installed-state fingerprint without
        # exposing their contents or copying credentials into the repository.
        installed[str(directory / "config.toml")] = digest(directory / "config.toml")
        bin_dir = home / ".local/bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        for source in sorted((root / "scripts").glob("th-*.sh")):
            for name in (source.name, source.stem):
                target = bin_dir / name
                links[str(target)] = str(source.resolve())
                install_link(source, target, home)
        target = bin_dir / "ths"
        source = root / "scripts/th-status.sh"
        install_link(source, target, home)
        links[str(target)] = str(source.resolve())
        wrapper = (
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f'exec {shlex.quote(str(root / "scripts/th-env.sh"))} -m team_harness "$@"\n'
        )
        if (
            (bin_dir / "th").is_symlink()
            or not (bin_dir / "th").is_file()
            or (
                (bin_dir / "th").read_bytes() != wrapper.encode()
                or (bin_dir / "th").stat().st_mode & 0o777 != 0o755
            )
        ):
            backup(bin_dir / "th", home)
            atomic_write(bin_dir / "th", wrapper.encode(), 0o755)
        installed[str(bin_dir / "th")] = digest(bin_dir / "th")
        installed.update(install_hooks(root, home))
        git_hooks = "candidate" if candidate else install_git_hooks(root, home)
        shim_enabled = (home / ".team-harness/shim/enabled").is_file()
        if shim_enabled and not candidate:
            install_shim(root, home)
        result = {
            "schema": 1,
            "shim_installed": shim_enabled,
            "git_hooks": git_hooks,
            "source": str(root),
            "revision": revision,
            "deployed_at": datetime.now().astimezone().isoformat(),
            "files": installed,
            "links": links,
            "worktrees": [] if candidate else sync_worktrees(root, revision),
        }
        atomic_write(
            directory / "deployment.json",
            (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode(),
            0o600,
        )
        return result


def status(home: Path | None = None) -> dict:
    home = home or Path.home()
    manifest = home / ".team-harness/deployment.json"
    if not manifest.exists():
        return {
            "state": "not deployed",
            "shim": shim_status_display(ROOT, home),
            "git_hooks": git_hook_status(home),
        }
    data = json.loads(manifest.read_text(encoding="utf-8"))
    drift = [
        name
        for name, expected in data["files"].items()
        if Path(name).is_symlink()
        or not Path(name).is_file()
        or digest(Path(name)) != expected
    ]
    drift.extend(
        name
        for name, expected in data.get("links", {}).items()
        if not Path(name).is_symlink() or str(Path(name).resolve()) != expected
    )
    source = Path(data["source"])
    source_dirty = bool(git(source, "diff", "--name-only", "HEAD").stdout)
    data["git_hooks"] = git_hook_status(home)
    data["shim"] = shim_status_display(source, home)
    if (home / ".team-harness/shim/enabled").is_file() and shim_status(
        source, home
    ) != "installed":
        drift.append("shim")
    data["source_dirty"] = source_dirty
    data["source_head"] = git(source, "rev-parse", "HEAD").stdout.strip()
    data["source_matches_deployment"] = data["source_head"] == data["revision"]
    main_worktree = worktrees(source)[0] if data.get("worktrees") else source
    for row in data.get("worktrees", []):
        path = Path(row["path"])
        if reason := excluded_worktree(path, main_worktree):
            row.update(state="excluded", reason=reason)
            for field in (
                "head",
                "tracked_dirty",
                "at_deployed_revision",
                "contains_deployed_revision",
            ):
                row.pop(field, None)
            continue
        current = git(path, "rev-parse", "HEAD")
        row["head"] = current.stdout.strip()
        row["tracked_dirty"] = bool(
            git(path, "status", "--porcelain", "--untracked-files=no").stdout
        )
        row["at_deployed_revision"] = row["head"] == data["revision"]
        row["contains_deployed_revision"] = not git(
            path, "merge-base", "--is-ancestor", data["revision"], "HEAD"
        ).returncode
    data["drift"] = drift
    data["state"] = (
        "drift"
        if drift or source_dirty or not data["source_matches_deployment"]
        else "current"
    )
    return data


def auto_sync() -> None:
    manifest = Path.home() / ".team-harness/deployment.json"
    if not manifest.exists():
        return
    data = json.loads(manifest.read_text(encoding="utf-8"))
    root = Path(data["source"])
    revision = git(root, "rev-parse", "HEAD").stdout.strip()
    if (
        revision != data["revision"]
        and not git(
            root, "merge-base", "--is-ancestor", revision, "refs/remotes/origin/main"
        ).returncode
        and not git(root, "diff", "--quiet", "HEAD").returncode
    ):
        apply(root)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--remove-shim", action="store_true")
    parser.add_argument("--enable-shim", action="store_true")
    parser.add_argument("--home", type=Path)
    args = parser.parse_args()
    try:
        if args.enable_shim:
            enable_shim(ROOT, args.home or Path.home())
            result = {"shim": "enabled"}
        elif args.remove_shim:
            remove_shim(ROOT, args.home or Path.home())
            result = {"shim": "removed"}
        else:
            result = apply(home=args.home) if args.apply else status(args.home)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"deployment failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
