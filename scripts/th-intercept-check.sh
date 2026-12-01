#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
python3 "$root/scripts/intercept_check.py" "$@"
ROOT="$root" python3 - <<'PY'
import json, os, pathlib, subprocess, tempfile, time

root = pathlib.Path(os.environ['ROOT'])
with tempfile.TemporaryDirectory(prefix='th-intercept-job-') as tmp:
    base = pathlib.Path(tmp)
    task, watch = base / 'task', base / 'watch'
    task.mkdir(); watch.mkdir()
    env = os.environ.copy()
    for key in ('TH_EXEC_ID', 'TH_EXEC_EVENT_ID', 'TH_ROLE', 'TH_WORKSPACE', 'TH_WORKER_OUTPUT_DIR', 'PYTHONPATH'):
        env.pop(key, None)
    env.update(HOME=tmp, TH_WATCH_DIR=str(watch), TH_NO_DAEMON='1', TH_ONCE='1', TH_JEV_WATCH='off', TEAM_HARNESS_JEV='0')
    subprocess.run([str(root / 'scripts/th-job-start.sh'), str(task), '--', 'sh', '-c', 'sleep 1; exit 7'], cwd=tmp, env=env, check=True, capture_output=True)
    time.sleep(2)
    subprocess.run([str(root / 'scripts/th-watchd.sh')], cwd=tmp, env=env, check=True, capture_output=True)
    time.sleep(1)
    event = json.loads((task / '.th_job_exec_event').read_text())
    rows = [json.loads(line) for line in (watch / 'exec_pipeline.jsonl').read_text().splitlines()]
    posts = [row for row in rows if row['phase'] == 'post' and row['event']['event_id'] == event['event_id']]
    if not event['ended_at'] or event['exit_code'] is not None or len(posts) != 1:
        raise SystemExit('FAIL job/detached post')
    print('PASS job/detached watchd post=1 exit_code=unknown')
PY
# Exercise the worker-producing paths with a fake CLI. The legacy checks above
# separately report whether complete interactive sessions were exercised.
cd "$root"
env -u PYTHONPATH -u TH_EXEC_ID -u TH_EXEC_EVENT_ID \
    "$root/scripts/th-env.sh" -m pytest -q -s src/tests/test_spawner_interception.py
env -u PYTHONPATH -u TH_EXEC_ID -u TH_EXEC_EVENT_ID \
    "$root/scripts/th-env.sh" -m pytest -q -s src/tests/test_watchd_interception_measure.py
