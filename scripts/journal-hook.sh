#!/usr/bin/env bash
# Claude Code SessionStart hook: make a workspace status file available as context.
set -euo pipefail

[[ ${TH_ROLE:-} == worker ]] && exit 0

workspace=${CLAUDE_PROJECT_DIR:-$PWD}
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=scripts/th-watch-lib.sh
source "$script_dir/th-watch-lib.sh"
owner=$(project_owner "$workspace")
inbox="$owner/.claude/inbox.md"

if [[ ${1:-} != prompt ]]; then
  session_payload=$(cat)
  printf '%s' "$session_payload" | timeout 1s "$script_dir/th-env.sh" -m team_harness.recall_hook session "$workspace" 2>/dev/null || true
  printf '%s' "$session_payload" | th_python "$script_dir/../src/team_harness/doc_triggers.py" "$workspace" || true
  status="$workspace/.claude/current_status.md"
  [[ -f $status ]] || status="$owner/.claude/current_status.md"
  if [[ -f $status ]]; then
    printf '## current_status (%s)\n' "$status"
    cat "$status"
  fi
fi

if [[ ${1:-} == prompt ]]; then
  prompt_payload=$(cat)
  printf '%s' "$prompt_payload" | timeout 1s bash -c '
    payload=$(cat)
    rc=0
    printf "%s" "$payload" | timeout 0.8s "$1/th-env.sh" -m team_harness.recall_hook prompt "$2" 2>/dev/null || rc=$?
    if [[ $rc == 124 ]]; then
      printf "%s" "$payload" | "$1/th-env.sh" -m team_harness.recall_hook timeout "$2" 2>/dev/null || true
    fi
  ' _ "$script_dir" "$workspace" || true
  th_python "$script_dir/../src/team_harness/policy_notice.py" "$workspace" || true
  offset_file="$workspace/.claude/.inbox_offset"
  mkdir -p "$(dirname "$offset_file")"
  current_size=0
  [[ -f $inbox ]] && current_size=$(wc -c < "$inbox")
  if [[ ! -f $offset_file ]]; then
    printf '%s\n' "$current_size" > "$offset_file"
    exit 0
  fi
  previous_size=$(<"$offset_file")
  [[ $previous_size =~ ^[0-9]+$ ]] || previous_size=0
  if (( current_size > previous_size )); then
    printf '## 새 사건\n'
    if [[ ${TH_AUTO_RECALL:-1} != 0 ]]; then
      tail -c "+$(( previous_size + 1 ))" "$inbox" | timeout 2s "$script_dir/th-env.sh" -m team_harness.recall_hook events 2>/dev/null || tail -c "+$(( previous_size + 1 ))" "$inbox"
    else
      tail -c "+$(( previous_size + 1 ))" "$inbox"
    fi
  fi
  printf '%s\n' "$current_size" > "$offset_file"
else
  printf '%s' "$session_payload" | th_python "$script_dir/../src/team_harness/policy_notice.py" "$workspace" --session-start || true
  if (( $# == 0 )) && [[ -f $inbox ]]; then
    printf '## inbox (최근)\n'
    tail -n 10 "$inbox"
    if [[ ${TH_AUTO_RECALL:-1} != 0 ]]; then
      timeout 2s "$script_dir/th-env.sh" -m team_harness.recall_hook recent "$workspace" 2>/dev/null || true
    fi
  fi
fi
