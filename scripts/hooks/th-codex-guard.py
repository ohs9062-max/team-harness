#!/usr/bin/env python3
"""Fail-open Codex shell polling and denied-command retry guard."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time


def segments(command):
    lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|()\n')
    lexer.whitespace_split = True
    result = [[]]
    for token in lexer:
        if token and all(c in ';&|()\n' for c in token):
            result.append([])
        else:
            result[-1].append(token)
    return [x for x in result if x]


def sleep_block(command, limit):
    for args in segments(command):
        for i, word in enumerate(args[:-1]):
            if os.path.basename(word) in ('bash', 'sh', 'zsh') and args[i + 1] == '-c' and i + 2 < len(args):
                if sleep_block(args[i + 2], limit):
                    return True
            name = os.path.basename(word)
            value = args[i + 1]
            if name == 'watch' and value in ('-n', '--interval') and i + 2 < len(args):
                value = args[i + 2]
            elif name == 'watch' and value.startswith('--interval='):
                value = value.split('=', 1)[1]
            elif name not in ('sleep',):
                continue
            match = re.fullmatch(r'(\d+(?:\.\d+)?)([smhd]?)', value)
            if match and float(match[1]) * {'': 1, 's': 1, 'm': 60, 'h': 3600, 'd': 86400}[match[2]] >= limit:
                return True
    return False


def targets(command):
    checks = []
    for args in segments(command):
        while args and ('=' in args[0] and re.match(r'^[A-Za-z_][A-Za-z_0-9]*=', args[0])):
            args = args[1:]
        if not args:
            continue
        name = os.path.basename(args[0])
        if name in ('ths', 'th-status', 'th-status.sh', 'th-inbox-peek', 'th-inbox-peek.sh', 'pgrep', 'ps'):
            checks.append([name, *[x for x in args[1:] if not x.startswith('-')]])
        if name in ('cat', 'tail'):
            checks.extend([['file', x] for x in args[1:] if os.path.basename(x) in ('STATUS', 'WORKLOG.md', 'job.pid')])
    return checks


def rollout_exit_code(payload):
    """Codex PostToolUse gives only the output text; its rollout has the code."""
    path, call = payload.get('transcript_path'), payload.get('tool_use_id')
    if not isinstance(path, str) or not isinstance(call, str) or not call:
        return None
    try:
        with open(path, 'rb') as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 262144))
            lines = stream.read().decode('utf-8', 'replace').splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if call not in line:
            continue
        try:
            item = json.loads(line).get('payload', {}).get('item', {})
        except ValueError:
            continue
        if isinstance(item, dict) and item.get('id') == call and 'exit_code' in item:
            return item['exit_code']
    return None


def denied_response(response, exit_code=None):
    text = json.dumps(response, ensure_ascii=False)
    if not re.search(r'permission denied|rejected|not permitted|approval.{0,40}(?:denied|reject|거부)|승인.{0,20}거부', text, re.I):
        return False
    if exit_code is not None:
        return str(exit_code) != '0'
    if isinstance(response, dict):
        for key in ('exit_code', 'exitCode', 'returncode'):
            if key in response:
                return str(response[key]) != '0'
    # Codex code mode nests the shell result as JSON text: "exit_code":1.
    match = re.search(r'exit(?:ed with)?[ _](?:code|status)\\*"?\s*[:=]?\s*(-?\d+)', text, re.I)
    if match:
        return int(match.group(1)) != 0
    # Explicit approval rejections may not carry a process exit code.
    return bool(re.search(r'approval.{0,40}(?:denied|reject|거부)|승인.{0,20}거부', text, re.I))


RESULT_FILES = ('STATUS', 'WORKLOG.md', 'REPORT.md', 'FAILED', 'DONE')


WRITE_HEADS = {'echo', 'printf', 'cat', 'tee', 'touch', 'date', 'true', ':'}


def result_record(command):
    # Preserve worker reporting even if the same write previously failed:
    # only a command made solely of plain writes to result files qualifies.
    body = re.sub(r"<<-?\s*['\"]?(\w+)['\"]?\n.*?\n\1[ \t]*(?=\n|$)", '<<EOF', command, flags=re.S)
    if re.search(r'\$\((?!date\b)|`', body):
        return False
    writes = re.findall(r'(?:>>?|\btee(?:\s+-a)?|\btouch)\s*([^\s;&|<>]+)', body)
    if not writes or not all(os.path.basename(x.strip('"\'')) in RESULT_FILES for x in writes):
        return False
    for part in re.split(r'\n|;|&&|\|\||\|', body):
        words = part.split()
        if words and words[0] not in WRITE_HEADS:
            return False
    return True


def main():
    if os.environ.get('TH_CODEX_GUARD') == 'off':
        return
    payload = json.load(sys.stdin)
    event = payload.get('hook_event_name')
    if event not in ('PreToolUse', 'PostToolUse', 'UserPromptSubmit'):
        return
    session = payload.get('session_id') or os.environ.get('ORCA_PANE_KEY')
    data = payload.get('tool_input', {})
    if not isinstance(data, dict):
        return
    command = data.get('command', data.get('cmd'))
    if event != 'UserPromptSubmit' and not isinstance(command, str):
        return
    command = command if isinstance(command, str) else ''
    worker = os.environ.get('TH_ROLE') == 'worker' or 'TH_JOB_TASK' in os.environ
    checks = targets(command)
    retry = hashlib.sha256(command.encode()).hexdigest()
    watch = Path(os.environ.get('TH_WATCH_DIR', str(Path.home() / '.team-harness' / 'watch')))
    folder = watch / 'codex_guard'
    folder.mkdir(parents=True, exist_ok=True)
    now = time.time()
    rule = None
    with (folder / 'state.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = folder / 'state.json'
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            state = {'checks': [], 'denied': []}
        state['checks'] = [x for x in state['checks'] if now - x[0] < 600]
        state['denied'] = [x for x in state['denied'] if now - x[0] < 1800]
        state.setdefault('reads', [])
        if event == 'UserPromptSubmit':
            if session:
                state['checks'] = [x for x in state['checks'] if x[2] != session]
                state['denied'] = [x for x in state['denied'] if len(x) < 3 or x[2] != session]
        elif event == 'PostToolUse':
            if denied_response(payload.get('tool_response', ''), rollout_exit_code(payload)):
                state['denied'].append([now, retry, session])
        else:
            if sleep_block(command, 60 if worker else 10):
                rule = 'sleep'
            elif not (worker and result_record(command)) and any(retry == x[1] and (len(x) < 3 or x[2] == session) for x in state['denied']):
                rule = '권한 거부 재시도'
            elif session and not re.search(r'(?<![<])>(?![>])|>>', command):
                sys.path.insert(0, os.environ.get('TH_HARNESS_SRC', str(Path(__file__).resolve().parents[2] / 'src')))
                from team_harness.task_budget import parse_reads
                cwd = Path(payload.get('cwd') or os.getcwd())
                entries = []
                for name, ranges in parse_reads(command).items():
                    file = (cwd / name).resolve()
                    if file.name in RESULT_FILES:
                        continue
                    try:
                        mtime = file.stat().st_mtime_ns
                    except OSError:
                        continue
                    entries.extend([str(session), str(file), start, end, mtime] for start, end in ranges)
                if any(state['reads'].count(entry) >= 2 for entry in entries):
                    rule = '반복 조회'
                else:
                    state['reads'].extend(entries)
                    state['reads'] = state['reads'][-10000:]
            if not rule and not worker and session:
                for item in checks:
                    if sum(item == x[1] and session == x[2] for x in state['checks']) >= 2:
                        rule = '반복 상태 확인'
                        break
                    state['checks'].append([now, item, session])
        path.write_text(json.dumps(state, ensure_ascii=False))
    if event == 'UserPromptSubmit' and session:
        sys.path.insert(0, os.environ.get('TH_HARNESS_SRC', str(Path(__file__).resolve().parents[2] / 'src')))
        from team_harness.doc_triggers import note_prompt
        note_prompt(str(session), payload.get('prompt', ''))
    if rule:
        try:
            with (watch / 'guard.log').open('a') as log:
                log.write(json.dumps({'agent': 'codex', 'rule': rule, 'command': command}, ensure_ascii=False) + '\n')
        except OSError:
            pass
        reason = ('[th-codex-guard] 이미 읽은 내용입니다. 필요한 줄만 grep -n으로 확인하세요.' if rule == '반복 조회' else f'[th-codex-guard] {rule}: 폴링·재시도 금지. 지금 상태를 사용자에게 보고하고 턴을 끝낼 것. 완료는 watchd 알림으로 사용자에게 간다.')
        print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny', 'permissionDecisionReason': reason}}, ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        pass
