# Coordinator journal rule

Every coordinator writes and maintains these workspace files regardless of
mode, agent, or whether a harness skill is loaded.  This is an automatic
standing rule, not a project-specific policy.

- `.claude/current_status.md` is overwritten and kept to 40 lines or fewer.
  It contains: fixed principles, adopted model, a table of active work
  (folder, worker, purpose, start, expected finish), decisions waiting for an
  owner, the five newest decisions (who, when, why), and recent mistakes and
  lessons.
- `.claude/work_log.md` is append-only, one event per line, in the form
  `YYYY-MM-DD HH:MM | kind(지시/시작/완료/실패/결정/실수) | work | one line | path`.
  At a date boundary, move the prior day's file to `work_log_YYYYMMDD.md` and
  begin a new `work_log.md`.
- Read `current_status.md` at session start, immediately after a conversation
  summary, and before launching long work.  Read only the tail of
  `work_log.md` when detailed history is needed.
- For cost control, update only changed lines in `current_status.md`; do not
  rewrite it wholesale.  Append `work_log.md` with one shell append operation.
  Launch/watch scripts record repeating instruction, completion, and failure
  events automatically; coordinators write only judgment events (decisions,
  mistakes, and causes).

Use `templates/current_status.md` and `templates/work_log.md` for new
workspaces.  Global agent instructions make this rule apply even without a
skill.

`th run` and `th repl` have an embedded coordinator, but it is not the outer
workspace coordinator.  Its journal belongs to its dedicated run directory:
`<run_dir>/journal/current_status.md` and `<run_dir>/journal/work_log.md`.
The embedded coordinator may read the workspace's `.claude/current_status.md`,
`.claude/work_log.md`, and `.claude/inbox.md` for context, but must never write
them; those files remain owned by the coordinator working in that workspace.

Daily maintenance archives dated status records to `.claude/history.md` for all
registered coordinator workspaces (never worker output directories). The target
is 2048 UTF-8 bytes and 40 lines; retain today and yesterday plus the five newest
entries per record section. Preserve `사용자 의도·선호`, `Fixed principles`,
`Adopted model` / `채택 모델`, `Active work` / `진행 중`, and `Decisions waiting` /
`결정 대기` sections verbatim. Only `Recent decisions`, `Recent mistakes and
lessons`, and dated level-two sections are eligible; unknown sections and undated
entries stay. If protected content alone exceeds the target, emit one maintenance
event and leave status untouched; other retained overflow also emits an event.
Back up the original under `.claude/archive/`, fsync history before atomic status
replacement, and skip replacement if an editor changed the source. History
transaction markers prevent duplicate append on retries. Launch/watch appenders,
not daily maintenance, rotate `work_log.md` when its modification date changes.
