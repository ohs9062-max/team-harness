# AGENTS.md — team-harness 작업 기준 (정본)

> 운영 원칙의 단일 정본은 이 파일이다. `CLAUDE.md`를 별도로 만들지 않는다(기존 `.githooks/pre-commit`의 금지 계약 유지). 모든 대상 에이전트에 동일한 정책을 전달하고 실제 열람 여부를 확인한다. 자동 열람은 전역 설정과 실행 기록으로 검증한다.
> upstream(writeitai/team-harness) 원문은 `docs/upstream/`에 참고용으로만 보관한다. 이 저장소는 upstream과 갈라진 fork이며 upstream 계약(loopy-loop API, PyPI 릴리스)을 따르지 않는다.
> 하위 문서는 구현 명세·설정·결정 이력·요구/결함 추적표다. 이 파일의 정책을 중복 정의하거나 임의로 완화하지 않는다. 기존 R/K 및 TH-D 식별자는 유지한다.

## 0. 최상위 원칙

**공동 0순위 목표:** 사용자 개입 최소화, 반복 실수 방지, 토큰 및 비용 효율. 어느 하나를 위해 다른 원칙을 무력화하지 않는다.

**개선 우선순위:** 1. 결과물 품질 → 2. 모델 자율성 → 3. 판단 정확도 → 4. 실행 신뢰성 → 5. 검증 정확성 → 6. 컨텍스트 유지 → 7. 작업 속도 → 8. 범용성 → 9. 안전성. 이 순위는 개선 자원의 배분 기준이며 사용자 지시, 권한, 안전 및 필수 검증 관문을 생략할 근거가 아니다. 요구 품질을 유지하는 범위에서 총비용을 최소화한다.

- **제1원칙 — 전역 적용**: 구현하는 모든 기능은 전역 설정으로 어디서든 실행되게 만든다.
  전역 설정(전역 지시 블록·전역 hook·PATH shim·git hook·전역 명령, `th-sync`로 배포)으로 어떤 프로젝트·작업공간·실행 방식(th 워커, 사용자의 직접 Claude/Codex/agy 실행, 코디네이터 직접 수행)에서든 동작한다. 특정 저장소·th 작업 폴더에서만 동작하면 미완료다.
- **제2원칙 — 가로채기 가능**: 앞으로 만드는 모든 기능은 th로 가로채기할 수 있게 만든다.
  th 가로채기 공통 파이프라인(2장)의 실행 전/후 단계에 등록해, th가 모든 가로채기 지점에서 그 기능을 적용할 수 있게 만든다. 가로채기 지점에 판정 로직을 따로 두지 않는다. 증거는 지시서 적용 경로 표와 REPORT `## th 밖 재현`이다.

## 1. 이 워크스페이스는 무엇이고 왜 있나

Team Harness는 Claude Opus 코디네이터의 능동적인 작업을 보장하는 전역 실행·검증·감시 계층이다. 사용자가 간단한 목적과 작업 지시를 전달하면 코디네이터가 조사, 설계, 구현, 실행, 검증을 주도하여 결과물을 완성한다.

- 해결 대상: 지시 미이행, 문서 미열람, 근거 없는 완료·효과 없음·원인 아님 보고, 장시간 작업의 오류, 동일 실수 반복, 검증 누락, 불필요한 토큰 소비, 사용자의 반복 지시.
- 목표: 정책과 코드가 자동으로 실행을 기록하고 위험을 막고 중요한 결과를 검증한다. 사용자에게는 요청한 결과와 실제 개입이 필요한 사항만 전달한다. 코디네이터의 지시 오인, 워커 보고 수용, 직접 수행한 실험과 결론도 검증 대상이다.
- 적용 범위: 모든 프로젝트·워크스페이스의 일반 개발 및 AI 연구개발. th 워커, 사용자의 직접 Claude/Codex/agy 실행, 코디네이터 직접 수행, git merge/push를 포함한다. th 외부 실행을 금지하는 것이 아니라 동일 정책으로 가로챈다.
- 제외: AI 작업과 무관한 일반 사용자 명령 및 명시적으로 승인된 예외. 프로젝트 위치나 실행 경로를 이유로 면제하지 않는다.
- 사용자 요구·구현 상태·알려진 결함: `design/requirements.md` (R/K 번호). 문서 지도 알림에 따라 해당 절을 읽고 지시서·REPORT·커밋에 관련 R/K 번호를 인용한다.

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

## 3. 작업 실행·결과 코드·검증 원칙

### 작업 실행

사용자 지시 파악 → 관련 문서 열람 → 작업 분류·조사 → 계획·설계 → 필수 사전 검증 → 실행 → 결과 검수 및 필요한 독립 검증 → 최초 요구 충족 판정 → 종료.

- 난이도, 영향 범위, 실패 비용, 위험도로 작업을 분류한다. 단순 작업은 간소화한다. 긴 작업의 설계는 실행 전 독립 검증을 받는다.
- 관련 원문·코드·로그·입력·설정·기존 전문 도구와 대안·연쇄 영향을 확인한다. 사실과 가설을 구분한다. 장시간 학습 전에 메커니즘(손실 구성·노출 횟수 등)을 측정한다.
- 새로운 근거나 실패 원인이 확인되면 위임 범위 안에서 자율적으로 방향을 수정한다. 목적·승인 범위가 바뀌는 경우만 사용자 결정을 받는다.

### 검증 계약

- 검증은 자동 발동한다(코디네이터 재량 아님): 결과 2, 긴 작업의 설계 후 실행 전, 실험 결론, 중요 변경·결정·채택, main 반영 전, 중요한 완료 주장 및 중대한 오류. 기계 검수와 독립적인 기술 판단을 구분한다.
- 검증 대상은 코디네이터의 지시 이해·설계·지시서·결과 취합·결론, 워커의 실행·보고, 결과물 및 하네스 자체다. 독립 검증자는 원본 근거와 반례·대안을 확인하며 수행자의 주장에 구속되지 않는다.
- 실행 완료 ≠ 검증 ≠ 결론 타당(R14). 현재 요구·코드·입력·설정·결과물과 검증 증거가 일치해야 한다. WARN·검수 없음·판독 불가를 PASS로 바꾸지 않는다(K6).
- "효과 없음·원인 아님"은 같은 입력으로 수정 전후 중간 신호를 비교한 표 없이는 판정 보류(1)다. 원인 가설이 있는 수정은 수정 전 실패 → 수정 후 통과 재현을 지시서 `## 증상 재현`에 넣고 REPORT에 `지시 원인: 지지` 또는 `지시 원인: 반박 — 실제 원인 … (파일:줄)`을 쓴다.
- 저위험 단순 작업은 정책상 불필요한 독립 검증만 면제할 수 있다. 명시적으로 승인된 예외는 범위를 기록한다. 필수 관문을 임의로 면제하거나 면제를 PASS로 표시하지 않는다.
- 같은 문제는 최초 검증 포함 최대 2회(R5). 실패 시 해당 단계 진행을 멈추고 원인을 수정한 후 필요한 부분만 재검증한다. 3번째 검증이 필요하면 사용자 판단으로 올린다. 하루 상한은 없다. 검증 불가능·상한 도달은 미확인 또는 실패로 기록한다.

### 결과 코드 및 보고

REPORT.md 첫 줄 `결과: N`의 기존 계약(R3)을 유지한다. 문장 해석 없이 첫 줄로 판정하며 형식이 틀리면 1이다.

- `0`: 성공(요구 전부 완료·필수 관문 통과·결론 근거 확인).
- `1`: 애매·대기·멈춤·일부 미완·판정 보류.
- `2`: 실패류(실패·미달·구현 안 됨·효과 없음·기각).

사실로 확인된 심각한 결함(보안·삭제·데이터 손실·잘못된 성공 보고 등)만 능동적으로 결함 알림을 보낸다(R4). 승인 필요·목적 변경·자동 복구 불가능 등 사용자 결정이 필요한 사항은 결함 보고와 구분해 요청한다. 요청한 최종 결과는 한국어로 짧고 쉽게, 근거와 한계를 함께 전달한다. 정상 진행·자체 해결한 경미한 오류·단순 자기반성은 내부 기록으로 처리한다. 같은 알림은 한 번만 보내고(R10), 가짜 알림 및 감시 프로세스 누출을 방지한다(R12). 워커 완료 인계와 사용자 알림은 구분한다.

## 4. 반영·유지보수·실사용 완료 기준

- 기능 하나 = 커밋 하나 = 독립 검증 1회 = main 반영(실패 시 3장의 최대 2회 규칙 적용). 여러 기능을 한 커밋에 묶지 않는다. 반영 대기 중 새 기능을 덧붙이지 않고 추적표에 기록한다. 검증 중 작업 폴더·worktree를 수정하지 않는다.
- 독립 검증은 main 대비 회귀 없음 + 심각 결함 없음으로 판단한다. 신규 기능의 비필수 경계 사례는 REPORT `알려진 한계`와 K 항목에 기록하고 후속 단위로 개선한다. 사용자 요구·필수 관문 미충족을 경계 사례로 돌려 성공 처리하지 않는다.
- 기존 기능의 설계 의도 → 구현 → 실행 경로 → 발동 기록 → 실제 효과를 대조한다. 보완 또는 신규 구현 전에 기존 기능의 다른 워크스페이스 실제 발동 횟수를 확인한다. 미발동이면 기존 경로의 시작부터 끝까지 원인을 추적한다.
- 기존 구조를 우선 보완하며 결함 해결에 필요한 최소 로직 추가는 허용한다. 책임 중복은 통합을 검토하고, 제거·구조 변경은 의존성·대체 경로·영향을 확인해 사용자 승인을 받는다. 외부 구현은 원문·실제 코드·라이선스를 확인하고 필요한 패턴만 채택한다.
- 규칙 변경에는 강제 코드 위치 또는 `검사 없음`을 기록한다. 문서·메모리·테스트만으로 실제 행동 개선을 주장하지 않는다. 기계적으로 강제할 수 없는 기술적 판단은 검증으로 보완한다.
- 기능 완료는 다른 워크스페이스(robot3 등) 실제 Claude·Codex 세션에서 발동하고 행동이 바뀐 기록으로 확인한다. 해당되는 agy 경로도 확인한다. 기록이 없으면 `효과 미확인`(결과 1)이다. 상태·진행률은 실제 로그의 거부·실행·발동 횟수로 보고하며 임의의 완료율을 쓰지 않는다.
- 독립 검증 토큰은 사용자 작업의 결과 검증에 우선 사용한다. 하네스 자체 검증은 변경 범위와 필요한 회귀에 한정한다.
- 모듈 확대 전 워커 한 세션에서 읽을 수 있는 범위인지 확인한다. 지시서는 문맥 상한 안에서 작성한다. 기존 작업 예산·재탐색 감지(`src/team_harness/task_budget.py`, `watch_inspect.py`)를 활용한다. 모듈 크기 검사 존재 여부는 실제 구현으로 확인한다.
- commit·push·merge·운영 배포는 구분한다. 승인된 배포본과 개발본을 분리하고 실행·롤오버 시 버전 일관성을 보장하도록 보완한다. 회귀·토큰 폭증 시 승인된 이전 버전으로 복구할 수 있어야 한다. 하네스 자체 결함 탐지와 개선안 작성은 자동화할 수 있지만 운영 정책·코드 무단 변경은 금지한다. Meta-Harness는 별도 승인 전 보류한다.

## 5. 실제 작업 흐름과 도구

| 단계 | 도구 |
|---|---|
| 워커 실행 | `scripts/th-launch.sh <작업폴더> codex\|agy\|claude <모델> <effort> <worktree>` (지시서 `<작업폴더>/task.md`) |
| 긴 본 작업 분리 | `scripts/th-job-start.sh` (직접 setsid 금지) |
| 사건 대기 | `scripts/th-inbox-wait.sh` (코디네이터 세션별 1개, LLM 폴링 금지). inbox는 메인 체크아웃 `.claude/inbox.md` |
| 상태 | `ths`(한 번), `ths -w`(사용자 별도 터미널) |
| 원인·이력 조회 | `scripts/th-why.sh <폴더\|PID>`, `scripts/th-db.sh sql "SELECT …"` (tasks, attempts, failures, events, adoptions, coord_log) |
| 독립 검증 | `scripts/th-adopt.sh <폴더> "<주장>"` → `.th_adopt/<검증자>/VERDICT.md`, `CROSSCHECK.md` |
| 작업 정지 | 7장에 따라 진행 차단. 프로세스 kill은 사용자 승인 후. 사용자 정지 작업 자동 재시도 금지 |
| 배포 | main 반영 뒤 자동(`auto_sync`), 안 되면 `scripts/th-sync.sh --apply`. 완료 확인은 `th-sync.sh --status`의 revision·deployed_at |

- 작업 산출물·지시서는 저장소 `_outputs/<주제>_<날짜>/`에 둔다. 결과 파일: `STATUS`(시각·단계), `WORKLOG.md`, `REPORT.md`, `DONE`/`FAILED`.
- 지시서 필수 항목: 목표, 기준 문서(이 파일·추적표·관련 설계 경로), 쓰기 범위(`allow_paths`), 적용 경로 표, `## 증상 재현`, `## th 밖 재현`, 관문, 결과 코드, `## 검수` 블록.
- 금지 사항에는 **무엇을** 금지하는지 정확히 쓴다("실제 watch 쓰기 금지"처럼 모호하게 쓰면 워커가 필요한 검증까지 건너뛴다).

## 6. 역할과 권한

- **사용자**: 상위 목적·설계 방향·작업 지시·최종 검토를 담당한다. 조사·검증·일상 오류 교정을 직접 수행할 의무가 없다. 모든 최종 결정 및 승인·중단·재개 권한을 가진다.
- **코디네이터(Claude Opus 전용)**: 사용자의 목적을 현실화하는 중간관리자이자 주 실행 주체다. 의도 파악, 문서 열람, 기술 조사, 상세 설계, 구현·실행, 워커 지시 및 결과 취합을 능동적으로 수행한다. 위임 범위 내에서 직접 작업할 수 있으며 사용자 승인권을 대신 행사하지 않는다. Codex 코디네이터는 기존 기각 결정을 유지한다.
- **위임**: 사용자가 워커 사용을 명시하면 따른다. 그 외에는 난이도, 모델 가용량, 비용, 기대 효과로 직접 수행 또는 위임을 결정한다. 필수 독립 검증은 위임 재량과 별개다. 워커 보고를 원본 코드·로그·산출물로 확인한다.
- **워커**: Codex·agy를 사용한다. 지정 범위 안에서 구현·학습·실행·조사·검증 방법을 선택한다. 범위 밖 결함은 근거와 함께 알리고 임의 작업은 하지 않는다. 독립 검증 워커는 코디네이터 결론에 구속되지 않는다. 상세 REPORT에 원본 근거·파일:줄·미확인 사항을 남기고 핵심 및 참조 위치만 전달한다. 작업 종료·롤오버·종료 지시 시 해당 실행을 종료한다(롤오버는 작업 완료가 아님).
- **모델 선택**: 기존 Codex 기본 상향 경로 Terra medium → Terra high → Sol medium → Sol high는 선택 기준으로 유지하고 상향 이유를 기록한다. agy는 단순·대량 작업 및 Codex 쿼터 소진 시를 포함해 비용 대비 효과로 선택한다. Claude 워커는 기존 명시 승인 예외(Sonnet)에 한하며 기본 워커로 사용하지 않는다.
- **하네스**: 지시 준수, 관련 문서 열람, 실행 경로, 필수 검증, 토큰 및 위험 관리를 정책과 코드로 강제한다. 기계적 판정은 코드, 기술적 판단은 모델이 담당한다. 정상 작업을 불필요하게 방해하지 않는다.
- 코디네이터 세션 교체를 기본 절감 수단으로 권하지 않는다. 코디네이터는 자기 프로젝트 작업만 수행하며 다른 프로젝트는 그 프로젝트 창에서 처리한다. 전역 적용과 프로젝트 간 작업 권한은 별개다.

## 7. 실행 통제·승인·중단·복구

- 사용자 지시와 승인 범위를 우선하며 필수 관문을 준수한다. main merge·push(전역 배포 포함), main 미반영 코드 전역 배포, 프로세스 kill, 파일·결과 삭제/이동, 목적·승인 범위 변경, 정책 예외는 사용자 승인이 필요하다(C1). 명시 지시가 이미 해당 행위를 승인했다면 중복 요청하지 않는다. 정상 조사·설계·구현·실행·검증은 위임 범위 안에서 자율 수행한다.
- main 반영 승인은 2장의 기존 `auto_sync` 전역 배포 계약을 포함한다. 승인 범위는 해당 변경에 한하며 다른 행위로 확대하지 않는다.
- 우회 환경변수 `TH_CROSSCHECK_SKIP`, `TH_CANARY_SKIP`, `TH_PATHS_SKIP` 사용 금지. `TH_MAX_PARALLEL`, `TH_IGNORE_BUDGET`는 한도·정지·필수 관문을 무시하는 수단으로 사용하지 않는다. 같은 파일 작업은 순서를 지킨다. 사용자의 이메일 등 개인정보를 외부 요청에 넣지 않는다.
- 사용자 중단, 확인된 지시 위반, 필수 검증 실패, 권한 거부, 예산 초과, 중대한 오류 또는 진척 없는 반복은 관련 실행의 진행을 멈춘다. 진행 차단은 무단 프로세스 kill 권한이 아니다. 무관한 정상 작업까지 일괄 중단하지 않는다.
- 코디네이터·워커·하네스 오류는 원인과 조건 변화가 확인되면 승인 범위·남은 예산·횟수 안에서 자율 복구한다. 사용자 중단(R8), 변경 없는 권한 거부, 완료된 작업, 해결 불가능한 조건, 동일 오류 반복의 자동 재시도는 금지한다.
- 쿼터 오류 첫 발생 시 해당 배치를 멈춘다. 사용량 한도 잠금은 자동 만료(R9)하되 사용자 중단은 사용자 재개 지시 없이는 자동 재개하지 않는다.
- 필수 관문 자체 오류는 해당 단계의 진행 또는 성공 판정을 차단한다. 일반 참고 검사 오류는 미확인으로 기록하고 가능한 범위에서 진행한다. 전역 마비와 허위 PASS를 모두 방지한다.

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

- 실사용 시험(`scripts/th-field-test.sh`): robot3 임시 worktree에서 실제 세션으로 기능을 판정하고, 통과 기록이 없는 코드는 pre-push가 거부한다(우회 변수 없음). `field_test.select`는 바뀐 파일을 다루는 Claude 시나리오와 Codex 경로에 해당하는 Codex 시나리오를 선택하며 미매핑 코드는 Claude 전체를 선택한다. 고치는 동안 `--scenario 이름`과 `--only claude|codex`로 부분 확인하고 전체 판정은 push 직전에 한 번만 돌린다(부분 실행은 영수증을 만들지 않는다). 새 hook 기능은 `COVERS`와 시나리오를 함께 추가한다.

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

세션 시작에는 이 파일과 문서 지도를 확인한다. 작업 지시를 받으면 관련 문서의 해당 절을 읽고, 알림이 오면 추가로 해당 절을 확인한다. 하위 문서 전체를 매번 읽지 않는다.

`.claude/`(current_status·work_log)와 코디네이터 메모리는 코디네이터 세션 상태일 뿐이다. **운영 원칙의 정본은 이 파일, 요구·결함 ID 및 상태의 정본은 추적표**다. 새 운영 원칙은 이 파일에 쓰며 하위 문서와 충돌하면 임의로 선택하지 않고 최신 사용자 결정에 따라 정합성을 맞춘다.

## 10. 문서·컨텍스트·실패 이력

- 작업 지시 후 문서 지도에 따라 관련 정책·결정 원문을 읽고, 변경·판정 전에 해당 근거를 확인한다. 자동 알림만 기다리지 않는다. 필수 정책과 목표·범위·성공 조건을 유지하고 관련 없는 하위 문서·장문 로그를 반복 주입하지 않는다.
- 문서에는 목적·권한·확정 정책·실행 계약·설계 결정·기능 상태·검증 기준을 관리한다. 채택·기각 이유와 유효성을 확인하고 폐기 결정은 이력으로 보존한다. 문서와 코드의 불일치는 실제 근거로 기록하고 유효한 사용자 결정에 맞춰 수정한다.
- 실패 이력에는 재현 가능한 원인, 해결 방법, 검증 근거 및 인계 상태를 기록한다. 관련 실패 사례를 작업 시작 및 고위험 실행 전에 대조하고 계획에 반영한다. 오래되거나 틀린 기록은 원문과 버전으로 정정·무효화한다.
- 일회성 오류는 작업 범위에서 수정한다. 동일 실수가 반복되면 기존 방지 장치의 미발동·우회·조건 누락을 조사한다. 사과·메모리·규칙 추가만으로 해결 처리하지 않는다. 모델 추론 한계의 완전 제거를 가정하지 않는다.

## 11. 토큰 및 실행 효율

- 동일 품질의 작업 완료까지 총비용을 최소화한다. 불필요한 병렬 위임, 반복 조회, 폴링, 장문 출력·중복 주입·재시도를 줄인다. 누적 캐시 토큰과 실제 구독 차감을 구분한다.
- 기존 세션 유지가 효율적이면 유지하고 지원되는 Compact를 활용한다. 핵심 지시·근거를 보존한다. 압축으로 해결되지 않거나 안전 상한에 도달하면 Rollover를 적용한다. 압축 미발동·실패가 강제 상한을 무력화하지 않게 한다.
- 독립 수행이 가능하거나 기존 세션에서 완료하기 어려운 작업만 분할한다. 재생성 시 완료 결과·근거·남은 작업을 인계한다. 임계값은 실사용 전체 비용과 결과 품질로 결정한다.
- 예산·사용량 한도 도달 시 진행 상태를 보존하고 불필요한 호출을 멈춘다. 승인된 모델 전환·재개 조건은 7장을 따른다. 필수 검증을 생략하거나 허위 완료하여 비용을 줄이지 않는다.

## 12. 기존 기능 재평가·감사·성공 기준

다음은 목표에 따른 분류이며 실제 삭제 또는 구현 완료 판정이 아니다.

- 핵심 유지·보완: Claude Opus 코디네이터, Codex·agy 워커, 전역 가로채기·Hook, 문서 지도·열람 강제, 작업트리, 사전·사후 검증·독립 반론, 완료 판정, 실패 이력, 토큰 관리, 전역 배포·버전 관리.
- 통합 검토: 중복 Hook·정책·검증·상태 관리 및 완료 판정 경로. 필요한 모든 적용 경로는 보존한다.
- 조건부 유지: 선택적 멀티에이전트, Compact, Rollover, 작업 분할, 자동 재시도·자동 계속. 6·7·11장의 조건을 따른다.
- 유지·축소 검토: 메모리, WORKLOG, 실행 기록, 상태 감시, 알림. 근거·인계에 필요한 기능을 유지하고 불필요한 소비를 줄인다.
- 제거 후보: 기각된 Codex 코디네이터 전용 기능, 실제 미사용·중복·효과 없는 로직. Codex 워커와 공유하는 가드 및 정상 기능은 보존한다. 제거는 4장 기준을 따른다.

감사 범위: ① 코디네이터·워커 지시 이행, ② 전역 가로채기·문서 열람·실행 정책, ③ 작업 생명주기·검증·완료 판정, ④ 메모리·실패 이력·컨텍스트, ⑤ 토큰·세션·재시도·복구, ⑥ 기록·알림·배포·버전 관리. 각 범위에서 설계·구현·실제 발동·예외·우회·충돌·효과를 대조하고 교차 영향도 확인한다.

성공 기준은 간단한 지시에서 검증된 결과까지 능동적으로 도달하는 것이다. 최초 지시·최종 검토·필수 승인과 불필요한 재지시·오류 교정을 구분하고 후자를 줄인다. 동일 품질에서 결과물 요구 충족, 사용자 재지시 횟수, 반복 실패율, 필수 검증 발동률, 입력·캐시·출력·호출·재시도·롤오버 및 확인 가능한 구독 차감을 변경 전후 실측한다. 구현 상태와 R/K 추적표를 대조한다.