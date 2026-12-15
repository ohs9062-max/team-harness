# 전역 검증 정책 — 사용자 요구·구현 상태·실패 추적표

갱신: 2026-11-25 15:20 (코디네이터 작성). 워커는 이 문서를 **읽기 전용 기준**으로 쓴다. 상태가 바뀌면 코디네이터가 갱신한다.
요구 ID(R-번호)를 지시서·REPORT·커밋 메시지에 인용한다.

## 0. 위치

| 이름 | 위치 |
|---|---|
| main | `376283a` (origin 동일). 배포(th-sync)는 `d3cf149`, 배포 승인 없음 |
| 통합 커밋 | 브랜치 `task/final_main_20261125`, worktree `/home/hs/rang/team-harness/_outputs/final_main_20261125/wt`, 커밋 `193e53c` (main 위 단일 커밋, 42파일 +1864/-133) + **미커밋** 쿼터 재거부 pending 수정(`src/team_harness/result_guard.py`, `src/tests/test_result_guard.py`) |
| 정리 브랜치 | `task/test_hygiene_20261125` (30220b6, a6b4887, 0ecc0b3), worktree `/home/hs/rang/team-harness/_outputs/test_hygiene_20261125/wt` |
| 설계 v2 | `/home/hs/rang/team-harness/_outputs/verify_policy_design3_20261125/design.md` |
| 구현 검수(진행 중) | `/home/hs/rang/team-harness/_outputs/impl_audit_20261125/audit.md` (결과 1: 함수 단위 mock 판정, 종단·main 대비 회귀 대부분 미판정) |
| 작업 단위 분할(진행 중) | `/home/hs/rang/team-harness/_outputs/work_units_20261125/units.md` |

## 1. 사용자 요구 (원문 취지)

| ID | 요구 | 출처(날짜) |
|---|---|---|
| R1 | 중요한 결정·확인·채택·결과 순간에 검증이 **자동 발동**. 사용자가 "이거 중요하니 검증해"라고 하거나 코디네이터 재량으로 정하지 않고, **정책·로직이 정한다**. 학습·로직에 국한하지 않고 어떤 프로젝트·작업공간에서도 | 11-24 |
| R2 | team-harness에서 만들어 **전역 배포**(다른 프로젝트에 따로 만들지 않음) | 11-24 |
| R3 | 결과 코드: **0 = 성공**(요구 전부 완료·관문 통과), **1 = 애매·대기·멈춤**, **2 = 실패류**(실패·미달·구현 안 됨·효과 없음·기각). 문장 해석 없음 (11-26 개정: 11-24 원안은 2=정상) | 11-24, 11-26 |
| R4 | **사실로 확인된 심각한 결함만 사용자에게**. 나머지는 워커끼리 조율. 사용자 개입 최소 | 11-25 |
| R5 | **같은 문제는 최대 2회 검증**. 하루 상한 없음(문제당 2회만) | 11-25 |
| R6 | 코디네이터가 검증 없이 넘어가는 것 차단 + 워커와 싸우며 하루 허비하지 않기 | 11-24 |
| R7 | 코디네이터 자신의 잘못(지시 오인, 워커 결과 그대로 믿기, 직접 한 실험 미검증)도 잡기 | 11-24, 11-25 robot3 사례 |
| R8 | 사용자가 멈춘 작업은 자동 재시도 금지 | 11-25 |
| R9 | 사용량 한도 잠금은 만료되어야 함(수동 rm 불필요) | 11-25 |
| R10 | 반복 알림은 한 번만 | 11-25 |
| R11 | 손실 리포트 반복 버그 수정 | 11-25 |
| R12 | 테스트가 감시 프로세스를 남기지 않기, 가짜 알림 금지, 판정 뒤 반례가 버려지지 않기, 감시 프로세스 자기 종료 | 11-25 |
| R13 | 반영은 **기능 단위로 작게**, 단계별로. 몰아서 하지 않기. 검증은 main 대비 회귀·심각 결함만 차단, 새 기능 경계 사례는 '알려진 한계' | 11-25 |
| R14 | 외부 분석 반영: 실행≠검증≠결론 타당(**VERIFIED/VALIDATED 분리**), 장시간 학습 전 메커니즘 측정 게이트, 3계층 검증(결정론 우선), 요구사항 ID 추적 | 11-25 |
| R15 | 모든 실행 경로 적용(th-launch·job-start·watchd·protocol A/B/C·run/repl·SDK + **th 밖 직접 실행**: Claude hook) — AGENTS.md 규칙 4 | run/repl·protocol·SDK 워커 생성과 watchd 재시도·자동 계속 재실행의 공통 사건 측정; th-launch는 감시 부모 프로세스 없이 실행 이후 REPORT 첫 줄의 결과 코드를 별도 기록하고 실제 종료 코드는 알 수 없으면 unknown; 전체 모델 세션과 watchd 자동 감지 일부 미실측 (`design/designs/interception_matrix.md`) |
| C1 | 우회 환경변수(TH_CROSSCHECK_SKIP, TH_CANARY_SKIP, TH_PATHS_SKIP) 금지. main merge·push는 승인 범위 안에서만. kill·삭제는 승인 필요 | 상시 |
| R16 | **제1원칙**: 구현하는 모든 기능은 전역 설정으로 어디서든 실행된다. **제2원칙**: 앞으로 만들 모든 기능도 th로 가로채기할 수 있게 만든다 (R2·R15 상위 원칙) | 12-03 |

| R17 | 문서 지도에 따라 필요한 시점에 세션별 문서 읽기 알림을 제공하고 압축 후 초기화 | 12-03 |

## 2. 구현 상태

| ID | 내용 | 상태 | 위치 |
|---|---|---|---|
| K63 | R12 테스트 하위 환경에서 maintenance 상주 방지 및 세션 종료 누출 검사 | **구현·검증 중** | `src/tests/conftest.py` |
| K62 | R13 지시서 외부 경로 점검에서 git HEAD를 head 읽기 명령으로 오인하지 않음 | **구현·검증 중** | `src/team_harness/brief_check.py` |
| K61 | R12 색인 쓰기 트랜잭션 분할, 잘못된 작업공간 경로 무시, 관찰 처리별 pre 사건 색인 | **구현·검증 중** | `src/team_harness/state_index.py`, `src/team_harness/observation_events.py`, `src/team_harness/exec_pipeline.py` |
| K60 | R12 색인 잠금 중 기존 DB 읽기 전용 조회 | **구현·검증 중** | `src/team_harness/state_recall.py` |
| K59 | R17 문서 지도 기반 알림, 지도 없는 프로젝트의 기본 문서, 안 읽은 긴 작업 시작 거부 | **구현(독립 검증 생략: 12-08 사용자 지시)** | `src/team_harness/doc_triggers.py` |
| R11 | 손실 리포트: 디렉터리 아닌 owner 정규화, 루트별 실패 격리, report.last 기록 | **main 반영** | 376283a |
| R8 | `th-stop.sh` + `STOPPED_BY_USER` 표식, watchd 자동 재시도·계속·롤오버·자동 검증 차단, 수동 th-launch 시 해제, 부모 정지 시 하위 검증 워커 정지 | **main 반영** | `scripts/th-stop.sh`, `src/team_harness/task_stop.py` |
| R9 | 쿼터 잠금 `expires=`(메시지 시각+5분, 기본 12h, 용량 15분), 자정 넘김 다음 날 보정, 기존 잠금 작성+12h | **main 반영** | `src/team_harness/quota_lock.py` |
| R10 | 자동 재시도 실패 알림 작업·종류·사유 기준 1회 | **main 반영** | `scripts/th-watch-lib.sh` |
| R10 | 검수 실패 알림에 FAIL 항목의 원인 표시 | **main 반영** | `scripts/th-watchd.sh` |
| R3 | REPORT 첫 줄·저널 결정 줄 정확 형식 판정(0=성공·1=보류·2=실패, 누락·오형식=1) | **main 반영** | `03ce156` (`src/team_harness/result_guard.py`) |
| R1 일부 | 결과 2 REPORT·결과 0/2 실험 종료의 자동 독립 검증 연결(K55, TH-D65): watchd·관찰 post가 공통 auto_adopt 호출; 단순 FAILED 제외, 1회 표식·중단/ship/검증자 제외·TH_AUTO_ADOPT=0; 쿼터 잠금은 대기 알림(정기 재시도는 후속) | K55 구현·격리 재현 | auto_adopt.py, result_guard.py, exec_pipeline.py, th-watchd.sh |
| R1 일부 | 실험 지시서 `## 입력 반영`·`## 대조군` 필수(TH_BRIEF_OK로 우회 불가) | 통합 커밋(미반영) | `src/team_harness/brief_check.py` |
| R5 | 같은 작업 폴더의 완료 판정 2회 상한(K56, TH-D66). 3번째는 사용자 승인 내용이 없으면 rc=2와 판단 요청 알림 | **main 반영** | `d7224a7` (`src/team_harness/crosscheck.py`) |
| R6 일부 | 새 TH-D 결정 push 시 채택된 `Crosscheck:` trailer·영수증 검증 | **main 반영** | `42ddc9c`, `965f326`, `16b681f` (`.githooks/pre-push`, `src/team_harness/adoption_gate.py`) |
| R6 | main push 범위에 `Crosscheck:` 또는 `Verify-Exempt:` trailer 필수(team-harness 저장소만) | 통합 커밋(미반영) | `.githooks/pre-push` |
| R12 | DONE 뒤 증거 변경에도 FAIL+반례 보존(PASS는 엄격), FAIL 문구는 실제 FAIL 항목, 테스트 TH_NO_DAEMON 기본, TH_ONCE crosscheck 제외, adopt_brief 경로 오인 수정 | 통합 커밋에 cherry-pick(미반영) | 30220b6, a6b4887 |
| R12 | watch 디렉터리·잠금 파일이 사라지면 watchd 자기 종료 | main 반영: fix(R12): stop watchd when its watch directory or lock is replaced | 0ecc0b3 |
| R7 일부 | 코디네이터 결과 0 부정 결론의 전후 비교표와 결과 2 독립 검증 표지를 Stop에서 확인(K64) | 구현, 배포 전 | `src/team_harness/answer_check.py`, `scripts/hooks/th-answer-check.py`, TH-D67 |
| R7 일부 | 저널(코디네이터 work_log) 중요 결정·결과 2(실패류; 미반영 A07 result_guard.py는 반영 시 새 방향으로 전환) → 자동 검증. 줄 내용 해시 집합 커서 | **구현됐으나 기본 꺼짐**(`.team-harness/journal-auto-verify`=true일 때만) | result_guard.py, `scripts/journal-hook.sh` |
| R1·R4·R7·R14·R15 나머지 | 설계 v2 1~3단계: `verify_policy.toml`, 장부 `verify/events.jsonl`, 심각도 수치 기준, case.json 재실행 판정, 제3 검토자 1명, 자동 수정 1회, 장시간 작업 전 검증, 직접 수정 코드 첫 결과 검증, merge·push·배포·삭제 전 관문(전역), Stop hook(결과 없이 턴 종료 차단), run/repl 최종 게이트, 21시 일일 목록, 지시서에 결과 코드 뜻 자동 삽입, VERIFIED/VALIDATED, 메커니즘 측정 게이트, 요구사항 ID | **미구현** | 설계 v2 |
| R2 | 전역 배포 | **미실행**(승인 필요) | th-sync |
| R16 | 제1원칙(전역 적용)·제2원칙(가로채기 가능) 최상위 기준 명시 | 문서 반영(AGENTS.md 0장·전역 원칙 블록) / 강제: brief_check·worker_digest 적용 경로 경고, pre-push paths_check(새 TH-D만) | `AGENTS.md`, `templates/global_principles_block.md`, `04534b0` (`src/team_harness/paths_check.py`) |

## 3. 실패·반례·알려진 한계 (해결 전 반영 금지 여부 표시)

| # | 내용 | 근거 | 상태 |
|---|---|---|---|
| K50 | 작업 산출물 worktree가 배포 동기화에서 변경되거나 blocked로 보고됨 | `src/team_harness/deployment.py` | 해결 — 주 worktree의 `_outputs` 아래 worktree를 증거로 보존하고 동기화와 상태 문제 판정에서 제외 |
| K51 | 종료 후 미채택 검증이 재검증을 막음 | `src/team_harness/crosscheck.py` | 해결 — 이전 검증을 번호가 붙은 폴더에 보존 후 재검증 |
| K52 | 테스트 실행기 바깥의 th-launch·th-job-start 조상으로 PATH shim 테스트가 관찰을 건너뜀 | `scripts/th-test.sh`, `src/team_harness/proc_observer.py` | 해결 — 테스트 실행기 PID에서 조상 검사 중단 |
| K48 | 보관 후 이전 경로의 종료 워커에 관찰 종료 알림 발생 | `state_index.py`, `observation_events.py` | 해결 — 보관 로그로 등록 경로와 종료 시각 확인 |
| K49 | 채택 검증자가 재현·테스트 명령을 실행하지 않고 로그만으로 판정할 수 있음 | `src/team_harness/crosscheck.py` 검증 지시문 | 해결 — 격리 실행과 VERDICT 실행 증거를 요구하고 미실행 시 보류 |
| K47 | 기한 안에 DONE을 남긴 뒤 기한 후 VERDICT.md만 수정해도 PASS로 채택 가능 | `src/team_harness/crosscheck.py`, `_outputs/k_crosscheck_timeout_20261202/.th_adopt/agy/VERDICT.md` | 해결 — DONE과 VERDICT.md 중 늦은 수정 시각으로 기한 판정 |
| K46 | 기한 내 완료된 검증이 나중에 조회되면 시간 초과로 채택 보류 | `src/team_harness/crosscheck.py` | DONE 수정 시각으로 완료 기한 판정; 미완료는 현재 시각 사용 |
| K45 | git hook 경로의 판독 불가 알림과 미확인 사건 누적 | `launch_pipeline.py`, `exec_pipeline.py` | 해결 — git hook은 pre/post 장부를 유지하고 관찰 검수 및 알림을 생략 |
| K31 | 부분 설치 시 명령 미실행 | `_outputs/p2_review_20261127/sol/REPORT.md #1` | 알려진 한계, 후속 |
| K32 | PID에 보낸 INT/QUIT 무시 | `_outputs/p2_review_20261127/sol/REPORT.md #2` | 알려진 한계, 후속 |
| K33 | 잠금 무제한 대기 | `_outputs/p2_review_20261127/sol/REPORT.md #3; carbon/REPORT.md #2` | 알려진 한계, 후속 |
| K34 | 신호 사망을 128+n 종료 코드로 보고 | `_outputs/p2_review_20261127/carbon/REPORT.md #4` | 수정: 기록 후 동일 신호로 종료 |
| K35 | owner를 cwd 상위 .git으로 잡아 임시 실행 알림 유입 | `_outputs/p2_review_20261127/carbon/REPORT.md #1; sol/REPORT.md #8` | 알려진 한계, 후속 |
| K36 | FAILED 미은퇴 | `_outputs/p2_review_20261127/carbon/REPORT.md #8` | 알려진 한계, 후속 |
| K37 | 비대화 판정 5곳 불일치 | `_outputs/p2_review_20261127/carbon/REPORT.md #6; sol/REPORT.md #12` | 알려진 한계, 후속 |
| K38 | FD/SIGPIPE 상속 변경 | `_outputs/p2_review_20261127/sol/REPORT.md #4` | 알려진 한계, 후속 |
| K39 | 원본 task 검수 인계 단절 | `_outputs/p2_review_20261127/sol/REPORT.md #7` | 알려진 한계, 후속 |
| K40 | Claude hook과 실행기 분열 | `_outputs/p2_review_20261127/sol/REPORT.md #9; carbon/REPORT.md` | 알려진 한계, 후속 |
| K42 | 채택 알림이 UNAVAILABLE의 FAIL·반례·판정 없음을 숨김; 최상위 `.auto_continue.lock`이 원본 증거 변경 유발 (R10·R12, K6 관련) | `_outputs/k38_adopt_notice_20261201/before.log` | 알림에 실제 VERDICT·반례와 UNAVAILABLE 사유 병기; 잠금만 추가 제외, 로그 감시, 채택 게이트 유지 |
| K41 | agy 구식 기본 모델로 워커와 검증자 실행 실패 | K37 agy model 작업 | 공유 기본값 Gemini 4 Carbon (High)로 교체 |
| K58 | linked worktree 코디네이터 세션에서 정본 current_status가 주입되지 않음 | Claude SessionStart journal hook | workspace 상태를 우선하고 없으면 project_owner 상태를 경로 표제와 함께 주입; worker와 prompt 동작 유지 |
| K43 | current_status.md가 일일 이관 대상에서 누락되어 세션 상태가 계속 증가 | k43_status_archive_20261201 | maintenance 공통 archive_daily에서 전역 등록 owner의 ISO/MM-DD·굵은 날짜·설명 제목 기록 이관; 최근 2일+섹션별 5개/진행 중 3일/날짜 제목 전체 정책, 섹션별 누적 표시; 보호 초과도 이관 후 경고·백업·fsync·동시 편집 검사 |
| K44 | 사건 result_code: REPORT가 처음에 심볼릭 링크였다가 갱신된 외부 파일을 가리키는 경우와 REPORT에 결과: 0 작성 후 FAILED로 종료하는 경우 result_code가 0일 수 있음 | p10b_result_code_post_20261201 검증 경계 사례 | 알려진 한계 |
| K30 | 독립 검증자가 STATUS를 대상 worktree(cwd)에 써서 adopt 증거 해시가 바뀌고 종합이 '채택 보류'가 됨(crosscheck adopt_snapshot은 최상위 STATUS만 휘발 취급) | `_outputs/p2_shim_executor_20261126/.th_adopt/CROSSCHECK.md` | 미해결 — 후속 단위 |
| K29 | `verify_result.json`을 처음부터 못 읽으면(깨진 JSON) 검수 알림이 아예 나가지 않음(`th-watchd.sh:236-237`, main부터 있던 동작) | `_outputs/a06_verify_fail_reason_20261126_v1/.th_adopt/terra/VERDICT.md` | 알려진 한계, 후속 |
| K1 | 저널: inode 교체 + 앞부분 편집 시 새 결정 누락(오프셋 방식) | `_outputs/final_fix_20261125/.th_adopt/terra/VERDICT.md` | 해시 집합 방식으로 해결 |
| K2 | 저널: 첫 줄 삭제 + 새 결정 추가 시 누락 | `_outputs/final_fix_20261125/.th_adopt_retry/terra/VERDICT.md` | 해결 |
| K3 | 저널: 이전 offset 커서 이행 시 대기 결정 누락(2건) | `_outputs/journal_cursor_20261125/.th_adopt*/terra/VERDICT.md` | 이행 코드 제거로 해결(이전 형식은 배포된 적 없음) |
| K4 | 저널: 같은 작업 폴더를 가리키는 서로 다른 중요 결정 2줄 중 두 번째 검증 생략(task_key 마커 공유) | `_outputs/journal_final_20261125/.th_adopt/terra/VERDICT.md`, `result_guard.py:83` | **미해결** — 저널 자동 검증 기본 꺼짐의 이유 |
| K5 | 재시도 중 쿼터 재거부를 failed로 기록 → 이후 자동 검증 영구 0회 | `_outputs/ship_core_20261125/.th_adopt/terra/VERDICT.md`, `result_guard.py:127` | 미커밋 수정으로 해결(impl_audit mock: pending→pending→started), 커밋 전 |
| K6 | `observed_verify.py:109` FAIL이 아닌 WARN·검증 없음도 PASS로 전달 | 외부 분석, 코디네이터·impl_audit 확인(main·통합 둘 다) | **미해결, 심각(잘못된 성공 보고)** — main에 이미 있는 결함 |
| K7 | `brief_check.py:212` 원인 가설 있는데 증상 재현 절 누락이 warn | 외부 분석, 코디네이터 확인 | **미해결** |
| K8 | 테스트 리퍼가 다른 실행의 테스트 watchd까지 TERM | `_outputs/ship_core_20261125/REPORT.md` | 테스트 실행 자손의 PID·시작시각과 pidfd로 범위 축소, 채택 검증 대기 |
| K9 | 2회 상한은 같은 decision ID만 공유(자동·수동·저널 키가 다르면 각각) | `_outputs/final_review_codex_20261125/findings.md` #5 | 문서화만 |
| K10 | run/repl 내장 코디네이터는 실험 절 누락을 경고만, 자동 crosscheck 없음 | agy findings F10 | 문서화만 |
| K11 | 검증 중 추적되지 않은 운영 파일 변화로 저장소 상태 변경 UNAVAILABLE | CROSSCHECK.md 다수 | 저장소 상태 비교에서 추적되지 않은 파일 제외; HEAD와 추적 파일 변경은 감지 |
| K12 | 전체 테스트 중 `test_th_launch_rejects_claude_without_user_request`는 워커 환경의 `TH_USER_REQUESTED_CLAUDE=1` 상속 시 실패 | test_hygiene2 REPORT | 관문은 `env -u TH_USER_REQUESTED_CLAUDE`로 실행 |
| K13 | 실제 inbox(`/home/hs/rang/team-harness/.claude/inbox.md`) 884~894줄 가짜 사건 남음(저장소 안 fixture 원인) | 코디네이터 확인 | 삭제는 승인 필요, 재발 방지: fixture는 저장소 밖 `mktemp -d` |
| K14 | `/tmp/th-test-home-*` 약 60개 잔존 | test_hygiene3 REPORT | 이번 실행 증가분만 관리 |
| A01 한계 | pidfd 미지원 또는 강제 중단 시 테스트 자원 정리 미보장 | 기존 동작과 동일 | 알려진 한계 (K8, K14) |
| K25 | th 밖 관찰 후처리 `observed_verify.py:16,40`이 STOPPED를 확인하지 않음 | `observed_verify.py:16,40` | 알려진 한계, 후속 단위 |
| K26 | 결과 1로 범위 밖 미완 보고 시 watchd 자동 계속 2회 낭비 | watchd 자동 계속 | 알려진 한계, 후속 단위 |
| K28 | owner 없을 때 자동 계속 실패 후 owner가 생겨도 기존 자동 계속 표식이 재호출을 막아 알림 미전달(main부터 있던 동작) | `_outputs/a05_failure_once_20261126_v3/.th_adopt/terra/VERDICT.md` | 알려진 한계, 후속 |
| K27 | 관찰 기록 읽기·디코딩 오류 시 th-stop rc1·STOP_INCOMPLETE 줄 없음, 표식은 incomplete | `_outputs/a04_user_stop_20261126_v3/.th_adopt/terra/VERDICT.md` | 알려진 한계, 사용자 결정 |
| K24 | 쿼터 잠금 판정에서 파일 읽기 직후 stat이 FileNotFoundError면 해제로 본다(quota_lock.py:47,77; 실제로는 파일 삭제 시에만) | `_outputs/a03_quota_expiry_20261126_r2_v3/.th_adopt/terra/VERDICT.md` | 알려진 한계, 사용자 결정 |
| K23 | design 디렉터리 source의 채택 영수증에 decisions.md 대상 누락 | `src/team_harness/adoption_gate.py` | 해결 (커밋: fix(R6,K23): bind design directory receipt subject) |
| K22 | Claude hook 실행 감싸기(P1)는 `&&`·`;`·`\|`·`&` 복합 셸 명령을 감싸지 않고 원래대로 실행(`exec_map.py:14`) | `_outputs/p1_claude_hook_20261125_v2/.th_adopt/terra/VERDICT.md` | 공통 분류기에서 복합 명령 구간별 가로채기 구현; 끝의 단독 `&` 및 명령 치환을 분류하고 백그라운드 래퍼로 종료 코드를 기록; 중간 `&`는 기존 처리 유지; 큰따옴표 안의 명령 치환도 원문에서 추출해 재귀 분류(깊이 3); 더 깊은 치환은 분류되지 않을 수 있음. 인용된 `&&`·`;`도 구분자로 볼 수 있음(`echo "&&" python train.py` 과잉 감싸기); 복합 구간의 사용자 규칙은 인용 정규화 후 적용; 셸 주석(`#`) 안의 대상도 감쌀 수 있음 |
| K55 | 종료 판정 result_guard 호출처가 없어 결과 2·실험 결론의 독립 검증이 수동 실행에 의존 | 수정 전 test_auto_adopt.py: 자동 발동 3건 실패 | 공통 auto_adopt를 watchd 종료 분기·관찰 post에 연결; 격리 HOME/모델 스텁·preflight 검수, 채택 검증 대기 |
| K72 | R1·R7 문제 알림에 색인된 원인·이력 자동 첨부 누락 | 하위 작업 제외·색인 갱신 대기·종류 판정 누락 | 읽기 전용 조회와 정확한 작업·문제 판정 및 채택 반례 첨부 |
| K77 | R1·R12 복사된 상태 DB의 유지보수가 원본 작업과 알림을 변경 | 감시 폴더 실경로 및 기존 DB 판별 | 사본 유지보수 차단, 읽기 전용 조회 유지 |
| K74 | R1·R7 같은 주제의 작업·검증·판단 이력 자동 표시 | 사용자 입력·워커 시작·독립 검증 시작 | 읽기 전용 참고 이력. 알려진 한계: 저장 값 오류는 K82 후속 |
| K75 | R1·R7·R10 문제 알림 원인 누락과 중복 첨부 | K72 후속: 실패 이유 손실·대상 판정 누락 | 읽기 전용 간결 요약과 작업별 중복 제거. 알려진 한계: 작업 경로가 없는 관찰 종료 알림은 이력을 붙이지 못하며 K73에서 처리 |
| K73a | R1·R7·R10 직접 명령 실패 종료 및 이유 기록 | Claude 실패 이벤트와 로그 기반 실패 이유 | PostToolUseFailure 처리 및 FAILED에 가린 로그 이유 기록. PATH shim은 로그 없음 |
| K73b | R1·R7·R10 직접 명령 실패 직후 유사 실패 이력 누락 | 색인 전 작업의 실패 이유와 읽기 전용 유사 이력 조회 | 공통 실행 후 단계와 Claude·Codex hook에 참고 이력 표시; agy 출력 미지원 근거 불충분 |
| K81 | 추정 사용량과 쿼터 잠금의 기본 차단 해제 | 명시적 설정 시 기존 차단 유지 | 실제 쿼터 오류 기록 및 작업별 재시도 방지 |
| K67 | ths가 만료된 쿼터 잠금을 문구의 시각만 읽어 잠김으로 표시 | 격리 watch 디렉터리에서 만료 codex·유효 agy 전후 재현 | 공통 lock_expiry로 만료 제외 및 유효 잠금의 실제 해제 시각 표시; 읽기 전용 유지 |
| K64 | 코디네이터 최종 답은 REPORT 검수 경로 밖이라 근거 없는 부정 결론이 통과함 | Stop payload 전후 재현 | Claude·Codex·agy Stop 검사; 표현·표지의 제한된 패턴과 transcript 파싱은 한계 |
| K65 | Stop 검사에서 이전 답과 인용된 부정 문구를 잘못 차단함 | 격리 Stop payload 전후 재현 | 현재 답 우선 및 마지막 user 뒤 transcript 검사; 부정 표현에서 코드·인용 제외 |
| K70 | 문서는 배포를 별도 승인으로 적었으나 auto_sync가 main 반영 뒤 자동 배포함 | `src/team_harness/deployment.py` auto_sync, 2026-12-07 10:11:45 배포 기록 | 해결 — 자동 배포 유지, main 반영 승인에 배포 포함으로 문서 개정 |
| K71 | 설명이 붙은 답 첫 줄 결과 코드가 Stop 검사를 우회함 | 격리 Claude·Codex Stop payload 전후 재현 | 답 전용 첫 비어 있지 않은 줄 판독; REPORT 형식 판정은 유지 |
| K69 | 테스트 실행기 바깥 실행기 조상 때문에 hook 테스트가 빠짐 | 실제 실행기 이름 부모 셸 안팎 재현 | hook이 공통 조상 검사와 테스트 경계를 사용; 앞 두 인자만 비교 |
| K57 | 검증 중 worktree 하위 STATUS 등 harness 기록이 증거 변경으로 판정됨 | 격리 worktree에서 src/STATUS 추가 전후 스냅샷 비교 | worktree 하위 bookkeeping 제외; 추적 소스 변경은 감지 |
| K76 | R1 자동·수동 채택 검증에서 제한 원본의 심볼릭 링크 때문에 시작 실패 | 링크 원본의 격리 자동·직접 실행 전후 재현 | 공통 adopt 사본에서 링크 제외, 대상은 증거에 보존하고 검증 지시서에 누락 고지 |
| K78 | 형식이 무효인 완료 채택 판정이 색인에서 PASS로 기록됨 | 격리 환경에서 일본어 판정문 색인·알림 전후 재현 | 공통 판정 형식 검사로 INVALID 색인 및 기존 행 교정 |
| K82 | R1·R7 코디네이터 이력의 작업 오연결과 복합 종류 누락 | 등록 작업 절대 경로 우선 및 작업공간별 유일 이름, 기존 색인 원자적 재계산 | 미해결 상태를 적은 이력은 실패 해결 근거에서 제외; 400자에 잘린 기존 행 161개는 다시 계산할 때 연결하지 않음(새 줄은 전체 글로 연결) |
| K83 | R1·R7 매 입력마다 이력을 조회하면서 세션 내 중복 출력 억제 | 주제 없는 최근 이력, 세션별 줄 해시·압축 초기화, DB 조회 실패 알림 | 자동 작업 알림 제외; DB 읽기 전용, 저장 실패 시 이력 출력 |

## 4. 오늘의 진행 원칙 (R13)

1. 기능 추가 동결 → 통합 커밋을 기능 단위로 쪼개 하나씩 검수·검증·main 반영.
2. 검증 주장은 "main 376283a 대비 회귀 없음 + 심각 결함(보안·삭제·손실·잘못된 성공 보고) 없음". 새 기능 경계 사례는 위 3장에 추가.
3. 검증 중에는 작업 폴더·worktree를 수정하지 않는다(증거 변경 → UNAVAILABLE).
4. 재현·테스트 fixture는 저장소 밖. 관문: `uv run ruff check src/`, `uv run ruff format --check src/`, `uv run pyright src/`, `env -u PYTHONPATH -u TH_USER_REQUESTED_CLAUDE bash scripts/th-test-watchd.sh`.
5. 결과 코드 뜻: 0 = 성공(요구 전부 완료·관문 통과), 1 = 일부 미완·판정 보류, 2 = 실패(종료 코드 관례와 같은 방향; 11-26 개정).

## 5. 지시서 결함 (15:30 추가 — 사용자 지적)
| # | 내용 | 근거 | 상태 |
|---|---|---|---|
| K15 | **오늘까지 지시서가 th 경로 구현만 요구했다.** `paths:` 줄에 "가드 hook(th 밖 직접 실행)" 같은 단어만 넣었고, th 밖에서 같은 판정이 **어디에 붙어 동작하는지·재현 명령**은 요구하지 않았다. 설계 v2도 "th 밖"이 1회만 나온다. `brief_check.py:221`·`paths_check.py:62`는 "th 밖" 단어 존재만 확인해 통과시켰다 | `_outputs/stop_retry_fix_20261125/task.md:7`, `verify_policy_design3_20261125/design.md` | **미해결** — work_units 단위 0: 지시서·설계에 기능별 `th 밖 적용 지점`(전역 hook·git hook·전역 명령)과 `## th 밖 재현`(th-launch 없이 실행한 명령·출력) 필수, 없으면 brief_check error·verify FAIL |

## 6. 구조 원칙 (15:35 — 사용자 지시, 모든 단위의 기준)

- 상태: Codex Bash hook에도 공통 실행기 연결(P4, TH-D59; 배포 전). Claude Bash hook에 공통 파이프라인과 동기 job-start 연결을 추가했다(P1: `160b74f`, `5a5d12e`; 복합 명령 구간별 분류 K22). PATH shim(P2) main 반영: 셸에서 직접 친 비대화 codex/agy/claude를 th 작업(shim-jobs)으로 실행
- 원인: 판정 로직의 **입력이 th 작업 폴더(STATUS·DONE·REPORT)** 였다. th로 띄우지 않으면 폴더가 없어 아무것도 발동하지 않는다. 그 위에 "th 밖" 행을 덧붙이는 식이라 반복 실패.
- 원칙: 판정 로직은 **실행 사건 하나**(누가·어디서·어떤 명령·출력·종료 코드·결과 파일)를 입력으로 받는 공통 함수다. th는 여러 호출자 중 하나일 뿐이다.
- 진입점 매핑(어댑터): th-launch/watchd(작업 폴더 → 사건), Claude hook(PreToolUse/PostToolUse의 Bash 명령·출력 → 사건, Stop → 최종 보고), Codex/agy hook 또는 전역 래퍼, git hook(merge·push), th run/repl·protocol·SDK. 코디네이터가 무엇으로 실행하든 hook이 사건을 넘긴다 — 코디네이터 선택에 의존하지 않는다.
- 기존 th 기능은 그대로 두고 어댑터로 감싼다.
- (15:40 사용자 정정) hook이 사건만 남기면 **사후 기록**일 뿐, 작업 폴더·STATUS·정지·쿼터·재시도·자동 검증 같은 th 실행 기능은 th로 안 켜면 여전히 없다. 따라서 진입점 매핑은 **실행 자체를 th 실행기로 감싸는 것**이어야 한다:
  - Claude PreToolUse hook이 명령을 **바꿔서**(updatedInput) th 실행기로 감싼다 — 매핑 표에 걸리는 명령(에이전트 CLI codex/agy/claude -p, 학습·평가·실험, 장시간 작업)은 작업 폴더 자동 생성 + th 실행 기능 적용. 짧은 조회 명령은 기록만.
  - 셸에서 직접 치는 경우: PATH 앞 전역 shim(codex/agy/claude 등)이 같은 실행기로 감싼다.
  - 매핑 표(명령 패턴 → 실행 종류·인자)는 전역 설정 파일 하나, th-sync로 배포. 코디네이터 선택과 무관.
- (15:45 코디 확인) **가로채기는 이미 있다**: TH-D52/53(2026-11-16) 전역 PATH shim `~/.team-harness/shim/bin/{codex,agy}` → `shim/codex`·`launch_shim.py`. 단 동작은 "실행 전 관찰 기록만, 판정 강제 없음"(`launch_shim.py:1`)이고, 관찰 작업 검증은 `observed_verify.py`(K6 WARN→PASS 결함). 빠진 것: ① shim이 th 실행 기능(작업 폴더·정지·쿼터·결과 코드·자동 검증)을 적용하지 않음, ② claude·학습/평가 명령(python 등)은 shim 대상 아님, ③ Claude 코디의 Bash 직접 실행은 PreToolUse 가드가 차단·관찰만. → **새로 만들지 말고 기존 shim·관찰 경로를 확장**한다.
- (15:40 사용자 지시, 최종 원칙) **기능별로 가로채기를 붙이지 않는다.** 가로채기 지점(PATH shim·Claude hook·git hook)은 하나의 공통 파이프라인 `실행 전 단계 → 실행 → 실행 후 단계`를 부르고, th 기능은 이 파이프라인에 **등록**된다(정지 확인·쿼터 잠금·지시서 점검·실행 정책·결과 코드·자동 검증·2회 상한·관찰 기록 …). th-launch/watchd도 같은 파이프라인을 부른다. 새 th 기능은 등록만 하면 누가·무엇으로·어떻게 실행하든 적용된다.
- (P0) 공통 사건·단계 API와 PATH shim pre 및 관찰 종료 post를 연결했다. 직접 exec의 종료 코드는 미관찰이며, 다른 가로채기 지점은 후속 단위다.

- 알려진 한계: 셸 직접 실행의 PATH shim은 출력 사본을 job.log에 남기지 않는다.

| K66 | WARN 등 PASS가 아닌 검수에 VERIFIED 표지 및 관찰 종료 PASS 오보고 | 수정 전후 격리 재현 | PASS만 VERIFIED, FAIL은 VERIFY_FAILED, 그 외 VERIFY_NONE; 관찰 종료는 기존 판정 우선 (TH-D69) |
| K85 | R1·R7 재시작 시 현재 작업의 이전 판정 표시 | 같은 작업·검증자의 연속된 동일 판정을 30분 이내에 합쳐 표시 | DB 변경 없이 조회, 검증자 지시서·증거 제외 |

| K86 | R7·R10 정보성 inbox 알림만으로 대기 코디네이터를 깨우지 않음 | 토큰 관찰·손실 리포트는 보류, 완료·실패 또는 시간 만료에 함께 전달 | `TH_INBOX_WAKE_ALL=1`로 기존 동작 복원 |
| K90 | 롤오버 3회 뒤 분할 요청이 알림뿐이라 워커가 상한 없이 계속 실행(12-15 한 세션 770만, 같은 worktree 워커 2개) | 분할 필요 시 워커 종료·FAILED(watchd), run/repl·protocol 종료 | 해결 — TH-D32 개정 |
| K91 | 세션 상한만 있고 작업 단위 누적 상한 없음(12-15 한 작업 세션 6개 약 2,000만) | 누적 입력 작업 예산, 세션 교체·분할(parent_task)에도 이어받음 | 해결 — 기본 600만, 조정 대상 |
| K92 | 롤오버 인계가 한 일만 넘기고 읽은 위치는 넘기지 않음 | `HANDOFF_READS.md` 자동 생성, 재실행 지시문에 첨부 | 해결 |
| K93 | 롤오버 뒤 같은 코드 재탐색 반복(겹침 34%→75%) | 50% 이상 재탐색 시 상한 1회 확대 뒤 분할 | 해결 — 범위 읽기만 셈 |
| K94 | 큰 로그·세션 기록을 워커가 직접 읽음 | `th-log-summary.sh`, 워커 지시, 인계문에 큰 출력 표시 | 일부 — 직접 읽기 차단 검사 없음 |
| K95 | 작업 범위와 무관한 고정 상한 | 재탐색 시 작업별 상한 1.5배(최대 15만) | 일부 — 작업 시작 전 범위 추정 없음 |
| K96 | 강제 로직이 쌓여 단일 모듈 비대(`doc_triggers.py` 1,960줄)로 워커 읽기 비용 증가 | 책임 분리 | 후속 검토(사용자 7순위) |
| K98 | 압축 전 롤오버로 같은 코드 재조회 비용 증가 | Codex 작업 상한 자동 압축, 출력 제한, 압축 후 롤오버와 반복 조회 가드 | 일부 — 실행 중 강제 resume 미지원 |
