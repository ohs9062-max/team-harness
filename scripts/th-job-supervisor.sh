#!/usr/bin/env bash
# Wait outside the job's session so job.pid remains the command's process-group leader.
set -uo pipefail
task=$TH_JOB_TASK
script_dir=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)
"$TH_JOB_PY" -c 'import json,sys; from pathlib import Path; from team_harness.agents.process_identity import capture_starttime; p=Path(sys.argv[1]); pid=int(sys.argv[2]); event=json.loads((p/".th_job_exec_event").read_text())["event_id"] if (p/".th_job_exec_event").exists() else ""; (p/".th_job_supervisor").write_text(json.dumps({"pid":pid,"start":capture_starttime(pid),"event_id":event}))' "$task" "$$" || exit 1
setsid bash -c '"$TH_JOB_PY" -c "import json,sys; from team_harness.agents.process_identity import capture_starttime; from pathlib import Path; p=Path(sys.argv[1]); pid=int(sys.argv[2]); start=capture_starttime(pid); assert start; (p / \"job.pid.start\").write_text(json.dumps({\"pid\":pid,\"start\":start}))" "$TH_JOB_TASK" "$$" && unset TH_JOB_PY TH_JOB_EVENT_PATH && echo $$ > "$TH_JOB_TASK/job.pid.tmp" && mv -f -- "$TH_JOB_TASK/job.pid.tmp" "$TH_JOB_TASK/job.pid" && exec "$@"' _ "$@" &
child=$!
wait "$child"
rc=$?
exec 9>"$task/.th_launch.lock"
flock -x 9 || exit 0
# The hard-linked attempt state survives subsequent launches and serializes
# against a watcher posting the current event.
if [[ -n ${TH_JOB_EVENT_PATH:-} && -f $TH_JOB_EVENT_PATH ]]; then
  timeout 2s "$script_dir/th-env.sh" -m team_harness.launch_pipeline post "$task" th_job_start "$rc" "$TH_JOB_EVENT_PATH" >/dev/null 2>&1 || true
fi
