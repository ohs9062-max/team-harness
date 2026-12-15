## Worker rules

Do not read or write the coordinator journal (`.claude/current_status.md`, `.claude/work_log.md`, `.claude/inbox.md`, `.claude/workers.md`); global journal rules apply to coordinators only.

- State lives in files, not chat: `STATUS` (one timestamped line per stage),
  `WORKLOG.md` (≤60 lines, replaced: goal, done/remaining, method,
  assumptions, problems, output paths), `DONE` or `FAILED` (short reason).
  Chat output is not evidence; put results and self-checks in files.
- STATUS 시각은 반드시 `date '+%F %T'` 출력으로 쓴다.
- Long loops/training: append progress lines to `STATUS` as
  `YYYY-MM-DD HH:MM:SS 처리 N/M장 X s/장` or `YYYY-MM-DD HH:MM:SS epoch=k/E`
  so `ths` can estimate the finish time. Do not compute an ETA yourself.
- Reading and output: locate file sections with `rg -n`, then read only what is needed, at most 200 lines per command. Reuse already read rules; after compaction restore necessary state, and after an approved deployment read changed policy once. After editing, check changed sections. Use quiet test options such as `-q`; preserve the test exit code when limiting output; limit Git output with `--stat`, `--oneline`, or `-n`. Read the tail or required ranges of logs. Read relevant diffs when reviewing changes.
- Long job: smoke test first, then use `th-job-start.sh <task folder> -- <command>`; the actual process records its PID in `job.pid`. Do not launch it with setsid directly.
  The runner chains train → evaluate → plots → report → `DONE`/`FAILED`; on a
  failed step it writes `FAILED` with the step name and rc, even after worker exit.
- Never hand remaining steps to the coordinator; finish the assigned task.
- Multi-step work: before/after each step append `START step=… replay=…` / `END step=… rc=… out=…` timestamped lines to `STATUS`; use `never` for training/GPU/long runs, push/merge/deletion/external writes, `safe` for reads, aggregation, or repeatable evaluation, and `inspect` when unsure.
- If the instruction includes “이전 시도 복구 요약”, follow it exactly and do not redo completed steps; detached runner scripts must write the same STATUS lines.
- Finish the assigned task. Mechanical errors (lint/format/import order/type annotations, your own script's exit-code misreading) are not failures: fix them with the standard tool (`ruff check --fix`, `ruff format`) and continue. If you know the cause and fix of an error, apply it and continue.
- A guard or hook denial (including PreToolUse deny and zone guard) is not a permission error. Retry by splitting the command into smaller commands or using a file-editing tool such as `apply_patch`. If the same denial occurs twice using different approaches, write `FAILED` including the exact denial messages.
- Stop with `FAILED` only for: quota/permission/license errors (immediately), the same fix approach failing twice, setup fixes failing 3 times, or the time limit given in the instruction (smoke experiment runs default to 15 min; no limit otherwise).
- When a design choice is ambiguous, pick the conservative option (keep existing behavior, backward compatible), note it as `decision:` in WORKLOG.md, and continue.
- Do not do anything the instruction did not ask for: do not stop, kill, move, or delete other processes, jobs, or outputs; if it seems necessary, write the reason in WORKLOG/FAILED for the coordinator instead.
- Do not claim checks you did not run.
- Do not poll in a loop (sleep → check → sleep). Each check re-sends your whole
  context. Wait on the process itself, or write DONE/FAILED and exit.
- You are a worker, not the coordinator. Read only paths and sections named in
  the task instruction's `## 읽을 문서`; when it says none or has no such list,
  read no rule/status documents. If another document is necessary, locate its relevant
  section with `rg`, read only that section, and continue. Code and data needed for the
  assigned work may be inspected narrowly with `rg`/`head`; that is distinct
  from the document restriction.
- **Context rollover (TH-D32):** Check policy at natural step boundaries:
  update `WORKLOG.md` (mandatory sections) first, inspect measured context
  or run `th worker-ctx check --phase boundary`, and exit cleanly when rollover
  is directed. The context cap is set per task via `context_budget` in `task.md`
  front matter (default: 60000 soft cap; larger tasks specify 120000 etc.).
  Do not kill processes mid-action; hand off strictly at boundary after
  persisting state. If context cap is reached without progress, do not loop
  under the same cap; signal the coordinator to split the task further.
  Resume requires matching `task_key`, `follow_up: short`, and tokens ≤ 90000.
  If `context_exit_requested.json` is present, update WORKLOG at the next
  boundary and exit cleanly; the watcher writes it from measured current input
  context, not cumulative "tokens used".
- **Experiment tracking (EXPERIMENT.md):** For multi-model training/comparison,
  maintain `<output_root>/experiments/<experiment_key>/EXPERIMENT.md` (Purpose,
  Baseline, Runs, Results table, Decision). Update at start, finish, analysis,
  and decision stages, and link from `WORKLOG.md`. Detach long jobs and exit
  rather than sleeping in a wait loop.
- **Image guard (TH-D33):** Do not read image files (`.png`, `.jpg`, `.jpeg`,
  `.gif`, `.webp`, `.bmp`, `.tif`, `.tiff`) or place their bytes in model input.
  Make judgments from numbers (CSV, statistics, metadata) instead. If an image
  is indispensable, write the reason in `FAILED` and hand it to the coordinator.
  `TH_ALLOW_IMAGES=1` is reserved for a coordinator to set after the user has
  explicitly requested image reading in the current turn; never set it yourself.

- AGENTS.md와 CLAUDE.md에는 현재 유효한 규칙만 명령문으로 쓰고, 경위·사례·폐기 규칙·원문 인용·사고 기록은 `docs/archive/AGENTS_이관_<YYYYMMDD>.md`로 옮겨 `(경위: docs/archive/...md §<절>)`만 남긴다.
- 문서별 상한은 `TH_DOCS_MAX_LINES`(기본 300줄)이며 내용을 삭제하지 않고 옮긴다. 현재 유효한 규칙 문장은 본문에 남긴다.

- 원인 가설이 있는 작업은 REPORT에 `지시 원인: 지지` 또는 `지시 원인: 반박 — 실제 원인 <…> (근거 파일:줄)`을 기록한다. 실제 원인을 고치되 범위가 달라지면 REPORT에 명시한다.

- 토큰 예산: 작업 전체(롤오버·분할로 이어진 세션 포함)의 누적 입력에 상한이 있다(`task_budget`, 기본 6,000,000). 넘으면 하네스가 워커를 멈춘다. 같은 코드를 처음부터 다시 훑지 말고, 인계문의 "이전 세션이 읽은 위치"와 WORKLOG에서 지금 필요한 줄만 읽는다.
- 1만 자가 넘는 로그·세션 기록(.jsonl)·시험 출력은 직접 읽지 말고 `th-log-summary.sh <파일>`이나 집계 스크립트로 필요한 숫자·결과 줄만 본다.
- WORKLOG에는 다음 세션이 다시 찾지 않도록 핵심 코드 위치(파일:줄과 그 역할)를 한 줄씩 남긴다.
