#!/usr/bin/env bash
# Summarise a large log or session record without loading it into an agent's
# context: size, outcome lines, counts and the tail.  Session records (.jsonl)
# are reduced to tool calls, errors and final text.  K94: large outputs read
# directly were a main cause of worker context growth (2026-12-15).
set -euo pipefail
if [[ $# -lt 1 || $1 == -h || $1 == --help ]]; then
  echo "usage: th-log-summary.sh FILE [tail-lines]" >&2
  exit 2
fi
file=$1
tail_lines=${2:-30}
[[ -f $file ]] || { echo "not a file: $file" >&2; exit 2; }
printf '== %s: %s lines, %s bytes\n' "$file" "$(wc -l < "$file")" "$(wc -c < "$file")"
if [[ $file == *.jsonl ]]; then
  python3 - "$file" "$tail_lines" <<'PY'
import collections, json, sys
path, keep = sys.argv[1], int(sys.argv[2])
kinds = collections.Counter(); errors = []; texts = []
for line in open(path, errors="replace"):
    try:
        row = json.loads(line)
    except ValueError:
        continue
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    message = row.get("message") if isinstance(row.get("message"), dict) else {}
    kinds[payload.get("type") or row.get("type")] += 1
    content = message.get("content")
    for block in content if isinstance(content, list) else []:
        if block.get("type") == "tool_result" and block.get("is_error"):
            errors.append(json.dumps(block.get("content"), ensure_ascii=False)[:200])
        if block.get("type") == "text":
            texts.append(block["text"][:200].replace("\n", " "))
    if payload.get("type") == "agent_message":
        texts.append(str(payload.get("message", ""))[:200].replace("\n", " "))
print("kinds:", dict(kinds.most_common(8)))
print(f"errors: {len(errors)}"); [print("  ", e) for e in errors[-5:]]
print("last texts:"); [print("  ", t) for t in texts[-min(keep, 8):]]
PY
  exit 0
fi
pattern='(^|[^[:alnum:]])(PASS|FAIL|FAILED|ERROR|Error|error|Traceback|passed|failed|rc=[0-9]+|결과:)'
printf -- '-- outcome lines (%s)\n' "$(grep -Ec "$pattern" "$file" || true)"
grep -En "$pattern" "$file" | tail -n 20 || true
printf -- '-- tail %s\n' "$tail_lines"
tail -n "$tail_lines" "$file"
