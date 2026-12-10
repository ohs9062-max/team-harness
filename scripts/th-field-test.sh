#!/usr/bin/env bash
# 후보 커밋의 hook을 임시 HOME에 설치하고, 다른 워크스페이스의 임시 브랜치에서
# 실제 Claude·Codex 세션으로 기능을 돌려 판정한다. 통과 기록이 없으면 main push가 거부된다.
set -euo pipefail
script_dir=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)
if [[ ${1:-} == run ]]; then
  shift
fi
exec "$script_dir/th-env.sh" -m team_harness.field_test run --root "$(cd "$script_dir/.." && pwd)" "$@"
