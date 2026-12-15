# AGENTS.md — team-harness 작업 기준 (정본)

> **규칙은 이 파일 한 곳에만 쓴다. `CLAUDE.md`를 만들지 않는다**(있으면 Claude가 이 파일을 자동으로 읽지 않는다. `.githooks/pre-commit`이 커밋을 거부한다). Claude·Codex·agy 모두 `AGENTS.md`를 자동으로 읽으므로 누가 코디네이터·워커가 되든 같은 규칙을 본다.
> upstream(writeitai/team-harness) 원문은 `docs/upstream/`에 참고용으로만 보관한다. 이 저장소는 upstream과 갈라진 fork이며 upstream 계약(loopy-loop API, PyPI 릴리스)을 따르지 않는다.

## 0. 제1·제2원칙 (모든 기능의 최상위 기준)

- **제1원칙 — 전역 적용**: 구현하는 모든 기능은 전역 설정으로 어디서든 실행되게 만든다.
  전역 설정(전역 지시 블록·전역 hook·PATH shim·git hook·전역 명령, `th-sync`로 배포)으로 어떤 프로젝트·작업공간·실행 방식(th 워커, 사용자의 직접 Claude/Codex/agy 실행, 코디네이터 직접 수행)에서든 동작한다. 특정 저장소·th 작업 폴더에서만 동작하면 미완료다.
- **제2원칙 — 가로채기 가능**: 앞으로 만드는 모든 기능은 th로 가로채기할 수 있게 만든다.
  th 가로채기 공통 파이프라인(2장)의 실행 전/후 단계에 등록해, th가 모든 가로채기 지점에서 그 기능을 적용할 수 있게 만든다. 가로채기 지점에 판정 로직을 따로 두지 않는다. 증거는 지시서 적용 경로 표와 REPORT `## th 밖 재현`이다.
- **완료 판정 — 다른 워크스페이스의 실제 사용** (2026-12-09 사용자 지적: "team-harness는 정책과 내 의견으로 설계하고 로직 짜는 게 전부인데 왜 그것도 못하냐", "몇 % 됐는지 계속 물어보게 한다", "1원칙을 계속 말하는데 왜 구현을 못하냐"):
  - 테스트·독립 검증 통과는 "코드가 설명대로 동작한다"는 뜻일 뿐 완료가 아니다. 완료는 다른 워크스페이스(robot3 등)에서 **실제 Claude·Codex 세션으로 직접 돌려** 걸리고, 걸린 뒤 행동이 바뀌는 것을 기록으로 확인한 때다. 그 기록이 없으면 "효과 미확인"으로 보고한다.
  - 상태·진행률은 다른 워크스페이스 실제 기록에서 센 숫자(거부·자동 실행·검증 발동 횟수)로만 보고한다. "거의 됐다", "몇 %" 같은 추정을 쓰지 않는다.
  - 기능을 보완하거나 새로 만들기 전에, 이미 있는 기능이 다른 워크스페이스에서 실제로 몇 번 발동했는지 먼저 센다. 0이면 새 층을 쌓지 말고 그 기능의 시작 조건부터 끝까지 따라가 고친다(2026-12-09: 자동 검증은 `REPORT.md`가 있어야만 시작해 robot3 작업 약 820개 중 3번만 발동했는데, 며칠 동안 그 바깥만 고쳤다).
  - 문서의 규칙은 코드 검사(거부·대신 실행)로 바뀐 것만 지켜진다. 문서나 메모리에만 적은 재발 방지는 완료가 아니다. 규칙을 추가하면 그것을 강제하는 코드 위치를 함께 적고, 없으면 "검사 없음"으로 적는다.
  - 독립 검증 토큰은 사용자 작업(다른 워크스페이스의 결과)을 검증하는 데 우선 쓴다. team-harness 자체 변경 검증만 반복하며 비용을 쓰지 않는다.
  - 실사용 시험(`scripts/th-field-test.sh`): robot3 임시 worktree에서 실제 세션으로 기능을 판정하고, 통과 기록이 없는 코드는 pre-push가 거부한다(우회 변수 없음). `field_test.select`는 바뀐 파일을 다루는 Claude 시나리오와 Codex 경로에 해당하는 Codex 시나리오를 선택하며 미매핑 코드는 Claude 전체를 선택한다. 고치는 동안 `--scenario 이름`과 `--only claude|codex`로 부분 확인하고 전체 판정은 push 직전에 한 번만 돌린다(부분 실행은 영수증을 만들지 않는다). 새 hook 기능은 `COVERS`와 시나리오를 함께 추가한다.

## 1. 이 워크스페이스는 무엇이고 왜 있나

team-harness는 **사용자의 모든 AI 에이전트 작업에 붙는 전역 실행·검증·감시 계층**이다.

- 대상: 모든 프로젝트·작업공간, 모든 실행 방식 — th로 띄운 워커, 사용자가 직접 실행한 Claude/Codex/agy, 코디네이터가 th 없이 직접 실행한 명령, git merge/push.
- 해결하려는 문제: AI 코디네이터·워커가 ① 결과를 확인하지 않고 "완료/효과 없음/원인 아님"을 보고하고, ② 같은 실수를 반복하고, ③ 사용자가 매번 "이거 검증해", "th 밖에도 적용해"라고 다시 말해야 하는 것.
- 목표: **사용자가 지시하지 않아도 정책과 코드가 자동으로** 실행을 기록하고, 위험을 막고, 중요한 결과를 검증하고, 사실로 확인된 심각한 문제만 사용자에게 올린다.
- 검증 대상에는 **코디네이터 자신**도 포함된다: 지시 오인, 워커 보고를 확인 없이 수용, 코디네이터가 직접 돌린 실험·결론(예: 2026-11-25 robot3 — 학습을 직접 돌리고 중간 신호 측정 없이 "효과 없음" 보고).
- 사용자 요구 전체·구현 상태·알려진 결함: `design/requirements.md` (요구 ID R1~, 결함 K1~). **문서 지도에 따른 알림이 오면 해당 절을 읽고 지시서·REPORT·커밋에 R/K 번호를 인용한다.**

## 2. 무엇을 만드는가 — 가로채기 공통 파이프라인 (제2원칙의 구현 구조)

이 절은 **0장 제2원칙의 구현 구조**다. 새 기능은 th 전용으로 만들지 않고 아래 공통 파이프라인에 등록해야 완료다.

```text
가로채기 지점 ──▶ 공통 파이프라인 ──────────────────────────────▶ 사건·장부
  PATH shim (codex/agy/claude)      실행 전 단계: 정지 확인, 사용량 한도 잠금,
  Claude hook (PreToolUse/            지시서 점검, 실행 정책, 위험 명령 가드
    PostToolUse/Stop/SessionStart)  실행
  Codex hook                        실행 후 단계: 결과 코드 판정, 관찰 기록,
  git hook (merge/push)               자동 독립 검증, 검증 2회 상한, 알림
  th-launch / watchd / th run·repl / protocol / SDK
```

- 각 가로채기 지점은 어댑터로서 **같은 공통 파이썬 함수**를 부르며, 파이프라인의 실행 전/후 단계에 등록한 기능은 모든 실행 방식에 일괄 적용된다.
- 이미 있는 가로채기: 전역 PATH shim `~/.team-harness/shim/bin/{codex,agy}` → `shim/<tool>` → `src/team_harness/launch_shim.py`(관찰 작업 등록 + 쿼터·지시서·실행 정책 경고) → 종료 시 `observation_events.py` → `observed_verify.py`. Claude 전역 hook: `scripts/hooks/*`, `scripts/journal-hook.sh`. git: `.githooks/`. **새로 만들기 전에 이 경로를 확장한다.**
- 판정 로직의 입력을 th 작업 폴더(STATUS·DONE·REPORT)에만 묶지 않는다. 입력은 "실행 사건"(누가·어디서·명령·출력·종료 코드·결과 파일)이고 th 작업 폴더는 그 사건을 만드는 한 가지 방법이다.
- 설계·지시서의 **적용 경로 표** 열 규격: th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | git hook. 각 칸은 붙는 지점(파일:줄) 또는 '없음 + 이유'를 적는다. 단어("th 밖")만 적는 것은 표가 아니다.
- 완료 판정의 **`## th 밖 재현`**에는 th-launch 없이 직접 실행한 명령과 출력을 적는다. 없으면 미완료(결과 1)다.
- 제1원칙의 전역 적용 수단(hook·shim·전역 지시 블록)은 `th-sync`로 배포한다. **main 반영 승인에는 전역 배포가 포함된다**: 메인 체크아웃이 push된 새 main이 되면 maintenance의 `auto_sync`가 자동 배포한다. main 반영 승인을 요청할 때 이 사실을 함께 알린다.

## 3. 결과 코드와 검증 원칙

- **결과 코드**(REPORT.md 첫 줄 `결과: N`, 종료 코드 관례와 같은 방향): `0` 성공(요구 전부 완료·관문 통과), `1` 애매·대기·멈춤·일부 미완·판정 보류, `2` 실패류(실패·미달·구현 안 됨·효과 없음·기각). 문장 해석 없이 첫 줄로 판정한다. 형식이 틀리면 1.
- 검증은 **자동 발동**한다(코디네이터 재량 아님): 결과 2, 실험 결론, 중요 결정·채택, main 반영 전.
- **같은 문제는 최대 2회 검증**한다. 3번째는 사용자 판단으로 올린다. 하루 상한은 없다.
- **사실로 확인된 심각한 결함만 사용자에게** 올린다(보안·삭제·데이터 손실·잘못된 성공 보고). 나머지는 워커끼리 조율한다.
- 실행 완료 ≠ 검증 ≠ 결론 타당. "효과 없음·원인 아님" 같은 부정 결론은 **같은 입력으로 수정 전후 중간 신호를 비교한 표** 없이는 판정 보류(1)다. 장시간 학습 전에 메커니즘(손실 구성·노출 횟수 등)을 먼저 측정한다.
- 원인 가설이 있는 수정은 **수정 전 실패 → 수정 후 통과** 재현을 지시서 `## 증상 재현`에 넣고, 워커는 REPORT에 `지시 원인: 지지` 또는 `지시 원인: 반박 — 실제 원인 … (파일:줄)`을 쓴다.
- WARN·검수 없음·판독 불가를 PASS로 바꾸지 않는다(K6).

## 4. 반영 원칙 — 작게, 단계별로

- 기능 하나 = 커밋 하나 = 검증 1회 = main 반영. 여러 기능을 한 커밋에 묶지 않는다(2026-11-25: 20여 변경을 묶어 검증이 6회 연속 기각되고 main에 아무것도 반영되지 않았다).
- 독립 검증 주장은 "main 대비 회귀 없음 + 심각 결함 없음"으로 묻는다. 새 기능의 경계 사례는 차단하지 않고 REPORT `알려진 한계`와 추적표 K 항목에 기록한 뒤 후속 단위로 고친다.
- 반영 대기 중에는 기능을 덧붙이지 않는다. 새 요구는 추적표에 쌓는다.
- 검증이 도는 동안 작업 폴더·worktree를 수정하지 않는다(증거 변경 → 판정 불가).
- 강제·검증 로직을 더할 때마다 워커가 읽을 코드가 늘어난다(결함 → 강제 로직 → 코드 증가 → 상한 도달 → 롤오버 → 재탐색 → 과소비 → 사용량 한도 → 미완료, 2026-12-15). 기존 모듈을 넓히기 전에 그 모듈을 워커가 한 세션에 읽을 수 있는지 보고, 지시서는 워커 하나가 읽을 범위를 문맥 상한 안으로 나눈다. 강제: 작업 예산·재탐색 감지(`src/team_harness/task_budget.py`, `watch_inspect.py`). 모듈 크기 검사는 없음.

## 5. 실제 작업 흐름과 도구

| 단계 | 도구 |
|---|---|
| 워커 실행 | `scripts/th-launch.sh <작업폴더> codex|agy|claude <모델> <effort> <worktree>` (지시서 `<작업폴더>/task.md`) |
| 긴 본 작업 분리 | `scripts/th-job-start.sh` (직접 setsid 금지) |
| 사건 대기 | `scripts/th-inbox-wait.sh` (코디네이터 세션별 1개, LLM 폴링 금지). inbox는 메인 체크아웃 `.claude/inbox.md` |
| 상태 | `ths`(한 번), `ths -w`(사용자 별도 터미널) |
| 원인·이력 조회 | `scripts/th-why.sh <폴더|PID>`, `scripts/th-db.sh sql "SELECT …"` (tasks, attempts, failures, events, adoptions, coord_log) |
| 독립 검증 | `scripts/th-adopt.sh <폴더> "<주장>"` → `.th_adopt/<검증자>/VERDICT.md`, `CROSSCHECK.md` |
| 작업 정지 | 사용자 승인 후. 정지된 작업은 자동 재시도하지 않는다 |
| 배포 | main 반영 뒤 자동(`auto_sync`), 안 되면 `scripts/th-sync.sh --apply`. 완료 확인은 `th-sync.sh --status`의 revision·deployed_at |

- 작업 산출물·지시서는 저장소 `_outputs/<주제>_<날짜>/`에 둔다. 결과 파일: `STATUS`(시각·단계), `WORKLOG.md`, `REPORT.md`, `DONE`/`FAILED`.
- 지시서 필수 항목: 목표, 기준 문서(이 파일·추적표·관련 설계 경로), 쓰기 범위(`allow_paths`), 적용 경로 표, `## 증상 재현`, `## th 밖 재현`, 관문, 결과 코드, `## 검수` 블록.
- 금지 사항에는 **무엇을** 금지하는지 정확히 쓴다("실제 watch 쓰기 금지"처럼 모호하게 쓰면 워커가 필요한 검증까지 건너뛴다).

## 6. 역할

- **코디네이터**(Claude 기본, Codex로 바뀌어도 이 문서 기준): 범위·우선순위·지시서·결과 검증·보고만 한다. 코드·문서 수정, 병합, 커밋·push는 지시서로 워커에 맡긴다(사용자가 직접 하라고 한 경우 예외). 워커 보고를 그대로 믿지 않고 원본(코드·로그·산출물)으로 확인한다.
- **워커**: 기본 Codex Terra medium → Terra high → Sol medium → Sol high(상향 이유 기록). agy는 단순·대량 작업과 Codex 쿼터 소진 시. Claude 워커는 사용자가 명령할 때만(Sonnet), 끝나면 후속은 Codex.
- 실행 동시성·사용량 상한 때문에 작업을 미루지 않는다(`TH_MAX_PARALLEL`, `TH_IGNORE_BUDGET`). 단 같은 파일 작업은 순서를 지킨다. 쿼터 오류가 처음 나면 배치를 멈춘다.
- 사용자에게 보이는 답·보고는 한국어, 짧고 쉽게: 무엇이 구현됐고 어떻게 동작하는지.
- 코디네이터 세션 교체를 권하지 않는다(맥락·의도 유지가 우선, 토큰 절감은 워커 쪽에서). 이미 받은 사용자 권한을 다시 묻지 않는다.
- 코디네이터는 자기 프로젝트 작업만 한다. 다른 프로젝트 작업은 그 프로젝트 창에서.

## 7. 사용자 승인이 필요한 것 (항상)

- main merge·push(사용자가 승인한 범위 안에서만, 전역 배포 포함), main에 반영되지 않은 코드의 전역 배포, 프로세스 kill, 파일·결과 삭제/이동.
- 우회 환경변수 사용 금지: `TH_CROSSCHECK_SKIP`, `TH_CANARY_SKIP`, `TH_PATHS_SKIP`.
- 사용자의 이메일 등 개인정보를 외부 요청에 넣지 않는다.

## 8. 개발 관문

```bash
git config core.hooksPath .githooks
uv sync --extra dev
uv run ruff check src/
uv run ruff format --check src/
uv run pyright src/
env -u PYTHONPATH -u TH_USER_REQUESTED_CLAUDE bash scripts/th-test-watchd.sh   # 전체 테스트(격리 HOME)
bash scripts/th-test.sh src/tests/test_x.py -q                                  # 일부 테스트
```

- **맨 `uv run pytest`를 쓰지 않는다.** 격리 없이 돌면 실제 HOME에 테스트 감시 프로세스·가짜 사건이 남는다(2026-11-25 수백 개 누출). 테스트·재현 fixture는 저장소 밖 `mktemp -d`.
- 임포트는 한 줄에 하나(ruff `force-single-line`), pytest는 `asyncio_mode = "auto"`.

## 9. 문서 지도

"읽을 때"의 `수정:<경로>`는 그 경로를 고칠 때 해당 문서를 읽으라는 알림을 띄운다(`doc_triggers.parse_map`). 쉼표로 여러 조건을 적는다.

| 문서 | 내용 | 읽을 때 |
|---|---|---|
| `design/requirements.md` | 사용자 요구(R)·구현 상태·알려진 결함(K) 추적표 | 지시서 |
| `design/designs/operating_policy.md` | 운영 정책 상세: 모델·위임·검증·재실행 | 실험, 지시서 |
| `design/decisions.md` | 결정 기록(TH-D) | push, 수정:src/** |
| `design/coordinator_journal.md` | 코디네이터 current_status·work_log 형식 | 수정:scripts/journal-hook.sh, 수정:scripts/install-journal-rule.sh |
| `design/designs/exec_pipeline.md` | 공통 실행 파이프라인과 PATH shim 연결 | 수정:src/team_harness/exec_*.py, 수정:src/team_harness/launch_shim.py, 수정:shim/*, 수정:scripts/hooks/* |
| `design/designs/interception_matrix.md` | 가로채기 지점별 적용 경로와 실측 | 수정:scripts/hooks/*, 수정:scripts/th-intercept-check.sh, 수정:src/team_harness/launch_*.py |
| `design/designs/global_apply.md` | 전역 자동 적용(hook·shim·전역 지시 설치) | 수정:src/team_harness/deployment.py, 수정:scripts/th-sync.sh, 수정:scripts/install-*.sh |
| `design/designs/reliability-and-global-deployment.md` | 문서 편집 보존·전역 배포·maintenance | 수정:src/team_harness/maintenance.py, 수정:src/team_harness/deployment.py |
| `design/designs/worker_context_rollover.md` | 워커 문맥 상한·롤오버·작업 예산·인계 | 수정:src/team_harness/worker_context.py, 수정:src/team_harness/watch_inspect.py, 수정:src/team_harness/task_budget.py, 수정:src/team_harness/rollover_paths.py, 수정:src/team_harness/worker_relaunch.py |
| `design/designs/worker_digest.md` | 워커 판정과 요약의 분리 | 수정:src/team_harness/worker_digest.py, 수정:scripts/th-watch-lib.sh |
| `design/designs/worker-judgment-durability-guide.md` | 워커 판단 결과 보존·단계 재생 | 수정:src/team_harness/step_records.py |
| `design/designs/worker-rate-limit-circuit-breaker.md` | 사용량 한도·실패 차단기 | 수정:src/team_harness/quota_lock.py, 수정:src/team_harness/failure_gate.py |
| `design/designs/process-lifecycle-and-reaping.md` | 워커 프로세스 수명·고아 정리 | 수정:src/team_harness/task_stop.py, 수정:src/team_harness/proc_observer.py, 수정:src/team_harness/registry_hygiene.py |
| `design/designs/independent_crosscheck.md` | 독립 채택 검증(th-adopt·crosscheck) | 수정:src/team_harness/crosscheck.py, 수정:src/team_harness/auto_adopt.py, 수정:src/team_harness/adoption_gate.py, 수정:scripts/th-adopt.sh, 수정:scripts/th-crosscheck.sh |
| `design/designs/state_index_db.md` | 상태 색인 DB(th-db·th-why) | 수정:src/team_harness/state_*.py, 수정:scripts/th-db.sh, 수정:scripts/th-why.sh |
| `design/designs/inbox-session-routing.md` | inbox 사건의 세션별 전달 | 수정:src/team_harness/inbox_events.py, 수정:src/team_harness/detached_inbox.py, 수정:src/team_harness/session_route.py |
| `design/designs/workspace_docs_policy.md` | 워크스페이스 규칙 문서 작성·이관 | 수정:src/team_harness/docs_migrate.py |
| `design/designs/bounded-coordinator-file-reading.md` | SDK 코디네이터 파일 읽기 범위 제한 | 수정:src/team_harness/tools/fs_tools.py |
| `design/designs/coordinator-shell-command-lifecycle.md` | SDK 코디네이터 셸 명령 수명 | 수정:src/team_harness/tools/shell_tools.py, 수정:src/team_harness/coordinator/* |
| `design/designs/embedded-caller-run-and-spawn-contract.md` | 임베디드 호출자 실행 기록·작업 할당 규약 | 수정:src/team_harness/caller_contract.py |
| `design/designs/jev-decision-router.md` | Jev 결정 라우터 | 수정:src/team_harness/decisions/* |
| `design/designs/jev-all-paths.md` | 모든 실행 경로의 Jev 조언 | 수정:src/team_harness/decisions/* |
| `design/designs/documentation-site.md` | 공개 문서 사이트 설계 | |
| `design/user_config/worker_suffix.md` | 모든 워커 지시서 뒤에 붙는 공통 규칙 | 수정:design/user_config/* |
| `design/harness_protocol/` | MODE A/B/C 정본 | th protocol |
| `design/analysis/` | 과거 분석 기록(참고용) | |
| `docs/archive/` | AGENTS.md에서 옮긴 경위·사례 | |
| `docs/upstream/` | upstream 원문(참고용, 구속력 없음) | |

세션 시작엔 이 표만, 문서 본문은 알림이 올 때 해당 절만 읽는다.

`.claude/`(current_status·work_log)와 코디네이터 메모리는 코디네이터 세션 상태일 뿐이다. **원칙·요구의 정본은 이 파일과 추적표**이며, 새 원칙이 생기면 이 파일에 쓴다.
