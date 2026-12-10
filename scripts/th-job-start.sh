#!/usr/bin/env bash
set -euo pipefail
if (( $# < 3 )); then echo 'usage: th-job-start.sh TASK [--log FILE] -- COMMAND...' >&2; exit 2; fi
task=$(realpath -e -- "$1"); shift
[[ -d $task ]] || exit 2
exec {task_lock}>"$task/.th_launch.lock"
flock -x "$task_lock"
[[ ! -e $task/STOPPED_BY_USER ]] || { echo "사용자가 정지한 작업입니다" >&2; exit 1; }
if [[ -n ${TH_JOB_START_NOTIFY_FD:-} ]]; then
  printf R >&"$TH_JOB_START_NOTIFY_FD"
fi
script_dir=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)
wait_mode=0
if [[ ${1:-} == --wait ]]; then wait_mode=1; shift; fi
log="$task/logs/job.log"
if [[ ${1:-} == --log ]]; then [[ $# -ge 3 ]] || exit 2; log=$2; shift 2; fi
[[ ${1:-} == -- && $# -ge 2 ]] || exit 2
shift
unset TH_JOB_INBOX_OWNER TH_JOB_INBOX_SESSION TH_JOB_INBOX_AGENT
if (( ! wait_mode )) && [[ ${TH_ROLE:-} != worker && ! -e $task/worker.pid ]]; then
  source "$script_dir/th-watch-lib.sh"
  TH_JOB_INBOX_OWNER=$(project_owner "$PWD")
  TH_JOB_INBOX_SESSION=$(th_session_key)
  TH_JOB_INBOX_AGENT=unknown
  if [[ -n ${CLAUDECODE:-} ]]; then TH_JOB_INBOX_AGENT=claude
  elif [[ -n ${CODEX_HOME:-}${CODEX_THREAD_ID:-} ]]; then TH_JOB_INBOX_AGENT=codex; fi
  export TH_JOB_INBOX_OWNER TH_JOB_INBOX_SESSION TH_JOB_INBOX_AGENT
fi
rm -f -- "$task/.th_job_detached" "$task/.th_job_exec_event" "$task/.th_job_supervisor" "$task/exit_code"
if [[ -z ${TH_EXEC_ID:-} && -z ${TH_EXEC_EVENT_ID:-} ]]; then
  TH_PIPELINE_OUTPUT="$log" timeout 2s "$script_dir/th-env.sh" -m team_harness.launch_pipeline pre "$task" th_job_start "${1##*/}" "$@" >/dev/null 2>&1 || true
fi
mkdir -p -- "$(dirname "$log")"
rm -f -- "$task/job.pid" "$task/job.pid.start"
unset TH_JOB_EVENT_PATH
export TH_JOB_TASK="$task" TH_JOB_PY="$script_dir/th-env.sh"
if (( ! wait_mode )) && [[ -s $task/.th_job_exec_event ]]; then
  # Keep each attempt's event inode after a subsequent launch replaces the current one.
  TH_JOB_EVENT_PATH=$("$script_dir/th-env.sh" -c 'import json,os,sys; from pathlib import Path; p=Path(sys.argv[1]); src=p/".th_job_exec_event"; event=json.loads(src.read_text()); dst=p/(".th_job_exec_event."+event["event_id"]); os.link(src,dst); print(dst)' "$task") || TH_JOB_EVENT_PATH=""
  export TH_JOB_EVENT_PATH
fi
if (( wait_mode )); then
  exec {input_fd}<&0
  setsid bash -c '"$TH_JOB_PY" -c "import json,sys; from team_harness.agents.process_identity import capture_starttime; from pathlib import Path; p=Path(sys.argv[1]); pid=int(sys.argv[2]); start=capture_starttime(pid); assert start; (p / \"job.pid.start\").write_text(json.dumps({\"pid\":pid,\"start\":start}))" "$TH_JOB_TASK" "$$" && unset TH_JOB_PY && echo $$ > "$TH_JOB_TASK/job.pid.tmp" && mv -f -- "$TH_JOB_TASK/job.pid.tmp" "$TH_JOB_TASK/job.pid" && { if [[ -n ${TH_JOB_START_NOTIFY_FD:-} ]]; then printf S >&"$TH_JOB_START_NOTIFY_FD" && exec {TH_JOB_START_NOTIFY_FD}>&- && unset TH_JOB_START_NOTIFY_FD; fi; } && exec "$@"' _ "$@" <&$input_fd > >(exec {task_lock}>&-; tee -a "$log") 2> >(exec {task_lock}>&-; tee -a "$log" >&2) {task_lock}>&- &
  child=$!
  exec {input_fd}<&-
  trap 'kill -INT -- "-$child" 2>/dev/null || : ' INT
  trap 'kill -TERM -- "-$child" 2>/dev/null || : ' TERM
  for ((i=0; i<100; i++)); do
    [[ -s $task/job.pid ]] && break
    sleep 0.05
  done
  flock -u "$task_lock"
  exec {task_lock}>&-
  set +e
  wait "$child"
  rc=$?
  if kill -0 "$child" 2>/dev/null; then wait "$child"; rc=$?; fi
  set -e
  if [[ -z ${TH_EXEC_ID:-} && -z ${TH_EXEC_EVENT_ID:-} ]]; then
    timeout 2s "$script_dir/th-env.sh" -m team_harness.launch_pipeline post "$task" th_job_start "$rc" >/dev/null 2>&1 || true
  fi
  exit "$rc"
fi
"$script_dir/th-job-supervisor.sh" "$@" </dev/null >>"$log" 2>&1 {task_lock}>&- &
for ((i=0; i<100; i++)); do
  if [[ -s $task/job.pid ]]; then
    [[ ! -s $task/.th_job_exec_event ]] || : > "$task/.th_job_detached"
    # Use the same locked registry as th-launch; registration is fail-open.
    watch_dir=${TH_WATCH_DIR:-"$HOME/.team-harness/watch"}
    if mkdir -p -- "$watch_dir"; then
      (
        flock -x 200 || exit 1
        if ! grep -qxF -- "$task" "$watch_dir/tasks.txt" 2>/dev/null; then
          if [[ ${TH_ROLE:-} != worker && ! -e $task/worker.pid ]]; then
            : > "$task/.th_job_only"
          fi
          printf '%s\n' "$task" >> "$watch_dir/tasks.txt"
        fi
      ) 200>"$watch_dir/tasks.lock" || true
    fi
    cat "$task/job.pid"; exit 0
  fi
  sleep 0.05
done
echo 'job PID was not recorded within 5 seconds' >&2
exit 1
