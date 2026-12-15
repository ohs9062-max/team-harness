# 아키텍처 결정 로그 (Architecture Decision Log)

team-harness를 구축하고 검토하는 과정에서 내린 결정들을 기록한 문서입니다. 미래의 독자(인간 또는 **이 결정을 내린 대화의 기억이 전혀 없는 에이전트**)가 맥락 없이도 각각의 결정을 이해할 수 있도록 배경과 근거를 담았습니다.

관련 문서:
- `CLAUDE.md` — 개발자 참고서 (명령어, 아키텍처 맵, 릴리스 프로세스).
- `design/designs/` — 구속력 있는 자체 완결형 공식 설계 문서 (결정들의 상세 형태).
- `design/analysis/` — 작업 메모 (정리되지 않았거나 대체되었을 수 있음).
- `README.md` — 사용자 관점의 프레이밍.

각 항목은 **결정 (Decision)**(명확한 결론), **맥락 (Context)**(어떤 문제를 해결하는지, 왜 질문이 제기되었는지), 그리고 **결과 (Consequences)**를 기술합니다.

> **이들 중 일부는 코드를 대충 훑어보는 사람에게는 결함(버그)처럼 보이는 의도된 선택입니다.** 미래의 에이전트가 실수로 이를 "수정"하지 않도록 여기에 명확히 기록해 두었습니다. team-harness는 다른 프로젝트들이 의존하는 라이브러리입니다. 아래의 동작을 변경하기 전에 반드시 해당 항목을 읽고 소비자에게 미칠 영향을 고려하십시오.

---

## TH-D1. 조율자는 오케스트레이션(계획/위임)을 담당하고, 작업자가 구현을 담당한다

**결정.** **조율자(Coordinator)**는 도구 호출을 생성하여 계획을 세우고 위임하는 LLM이며, 결코 스스로 작업을 구현하지 않습니다. 실제 작업은 서브프로세스로 실행되는 **작업자(Workers)**(Codex, Gemini, Claude Code, opencode, pi, OpenHands 등의 외부 코딩 CLI)가 수행합니다. 조율자의 도구는 작업자 생성, 파일 읽기/쓰기, 셸 실행, 작업 목록(todo) 관리 등을 수행하지만, "변경 작업 수행"은 항상 "작업자에게 위임"함을 의미합니다.

**맥락.** 단일 에이전트에서 계획과 구현을 혼합하면 장기 작업 시 초점을 잃고 감독하기 어려워집니다. 얇은 조율 브레인과 교체 가능한 실행 엔진을 분리함으로써 team-harness가 특정 모델이나 CLI에 종속되지 않도록 만들고 책임 소재를 명확히 할 수 있습니다.

**결과.** 조율자 루프(`coordinator/loop.py`)는 LLM이 도구 호출 없이 텍스트 응답을 반환할 때까지 실행됩니다. 작업자는 실제 작업의 단위이자 실패의 단위입니다. 새로운 백엔드를 추가하는 것은 루프를 수정하는 것이 아니라 에이전트 템플릿(`agents/template.py`)을 추가하는 것을 의미합니다.

## TH-D2. 작업자는 재연결 가능한 세션이 아니라, 1회성 배치 서브프로세스이다

**결정.** 각 작업자는 `asyncio.create_subprocess_exec`를 통해 **1회성(one-shot) 배치 프로세스**로 실행됩니다: `stdin=asyncio.subprocess.DEVNULL`, `stdout`/`stderr`는 **파일**로 리다이렉트되며, 제어 TTY가 없습니다(`agents/spawner.py`). 끝까지 실행되고 종료됩니다. 대화형 채널이 없으며 "다시 연결(reattach)"할 대상이 없습니다.

**맥락.** 작업자 CLI는 비대화형/실행(exec) 모드로 호출됩니다: 프롬프트를 주고, 실행하게 두고, 결과를 수집합니다. 이는 대화형 REPL을 제어하는 것보다 훨씬 단순하고 재현 가능하며, 자동화 환경에서 CLI들이 설계된 방식과 일치합니다.

**결과.** 프로세스 제어는 전적으로 부모의 인메모리 `asyncio.subprocess.Process` 핸들(`agents/manager.py`의 `AgentManager`가 보관)에 머뭅니다. **부모가 죽으면 실행 중인 작업자를 다시 입양(re-adopt)할 수 없습니다.** 다시 연결할 stdio가 없고 비동기 트랜스포트를 재구축할 방법이 없습니다. 작업자의 출력은 로그 파일에 남아 있지만 제어 채널은 사라집니다. 따라서 중단 후 작업자의 *작업*을 계속하는 것은 논리적 세션을 재개하는 *새로운* 프로세스를 띄우는 것(TH-D4)이지, 기존 프로세스에 재연결하는 것이 아닙니다. 이것이 TH-D5의 전제입니다.

## TH-D3. `run()`의 정상 반환은 "루프가 깔끔하게 끝났다"를 의미할 뿐, "모든 작업자가 성공했다"를 의미하지 않는다

**결정.** `TeamHarness.run()`은 조율자 루프가 *치명적(terminal)* 오류 없이 끝났을 때 `TeamHarnessResult`를 반환합니다. 치명적 실패(API/재시도 소진 또는 기록된 `run_log.error`) 시에만 `TeamHarnessError`를 발생시킵니다(`harness.py`). **작업자 실패 자체가 실행 전체를 실패시키지는 않습니다.** 실패한 작업자는 `TeamHarnessResult.agents`의 항목으로 보존되며, 조율자는 작업자가 실패한 후에도 합법적으로 작업을 완료할 수 있습니다(답변 종합, 우회 경로 탐색, 충분한 정보 확보 등).

**맥락.** 조율자는 오케스트레이터이지 빌드 시스템이 아닙니다. *작업*이 진정으로 완수되었는지는 조율자(및 호출자)가 작업자의 출력을 바탕으로 내리는 판단이며, "루프가 반환되었다"는 기계적 사실만으로 결정할 수 없습니다.

**결과.** **소비자는 정상 반환을 작업 성공과 동일시해서는 안 됩니다.** 소비자는 `TeamHarnessResult.agents`(상태, 종료 코드)를 검사하고 자체적인 승인 기준을 적용해야 합니다. `loopy-loop`가 정확히 이 계약에 의존합니다(이터레이션의 기계적 완료와 작업의 질적 성공을 구분함). 실패한 작업자가 예외를 발생시키도록 바꾸는 것은 소비자 계약을 깨뜨리는 변경(breaking change)입니다 (AGENTS.md 규칙 3).

## TH-D4. 작업자 연속성은 프로세스 입양이 아니라 캡처된 세션 ID + 재개(Resume)를 통해 이루어진다

**결정.** team-harness는 출력에서 각 작업자의 벤더 **세션 ID**를 캡처하고(`agents/session_capture.py`), 에이전트 유형별 재개 기능을 기록합니다(`tracking/worker_sessions.py`, `WorkerResumeInfo`). 작업자의 작업을 이어가려면 해당 논리 세션을 재개하는 **새로운** 프로세스(CLI의 `--resume`/`continue` 모드)를 생성해야 하며, 실행 중인 프로세스에 재연결하는 방식을 사용하지 않습니다(TH-D2에 의해 불가능함).

동일한 라이브 하네스 실행 내에서 조율자는 `spawn_agent(mode="resume", resume_from_agent_id="<agent id>")`로 재개합니다. 하네스는 해당 에이전트의 캡처된 벤더 세션을 내부적으로 리졸브하며, 소스가 이번 실행에 존재하고, 종료 상태이며, 동일한 에이전트 유형이고, 캡처된 세션 ID를 가지고 있지 않으면 생성 전에 거부합니다. `resume_from_session_id`는 이전 실행을 포함하여 마감된 `worker_sessions.json`에서 얻은 원시 ID를 위한 명시적 인터페이스로 유지됩니다. 두 선택자 모두 `mode="resume"`이 필요하며 상호 배타적입니다. 하네스는 실패한 재개를 조용히 새로운 생성으로 전환하지 않으며, 조율자가 자립형 프롬프트로 명시적 폴백을 수행해야 합니다.

**맥락.** 장기 작업과 크래시 상황에서는 작업자가 중단한 지점부터 다시 시작할 수 있는 방법이 필요합니다. 벤더 CLI들은 이미 자체 세션 상태를 영속화하고 있으므로, ID를 캡처하면 team-harness가 해당 상태로 깔끔하게 다시 진입할 수 있습니다.

**결과.** 프로세스 *식별*(아직 실행 중인가?)과 세션 *연속성*(작업 재개)은 서로 다른 두 가지 관심사이며 서로 다른 두 가지 메커니즘으로 처리됩니다(세션 ID 기반 재개는 이번 결정, PID/PGID 기반 프로세스 수거는 TH-D5). 모든 백엔드가 재개를 지원하지는 않으므로 호출자는 미지원 케이스를 처리해야 합니다.

## TH-D5. 고아 프로세스 수거를 가능하게 하기 위해 작업자 프로세스 식별자를 영속화하고 자체 프로세스 그룹에서 실행한다

**결정.** team-harness는 각 작업자의 프로세스 식별자(`pid`, 프로세스 그룹 ID `pgid`, 프로세스 `starttime`)를 실행별 작업자 세션 매니페스트에 **영속화**하고, 각 작업자를 **자체 프로세스 그룹**(`start_new_session=True`)으로 실행합니다. 또한 이전 실행의 매니페스트가 주어졌을 때 여전히 살아있는 작업자 프로세스 그룹을 종료시키는 **수거(reap)** 작업을 노출하며, `(pgid, starttime)`으로 식별자를 검증하여 재활용된 PID를 절대 종료시키지 않습니다.

**맥락.** team-harness가 작업자를 kill할 수 있게 해주는 `AgentManager` 핸들은 **인메모리에만** 존재하며, 실행이 어떤 OS 프로세스를 시작했는지 영속적으로 기록되지 않았습니다. 작업자는 부모의 프로세스 그룹에 속한 1회성 서브프로세스였으므로(TH-D2), **부모의 비정상 크래시**(OOM, SIGKILL 등) 시 작업자가 init의 자식으로 재할당되어 계속 실행되면서 비용을 쓰고 저장소에 쓰기를 지속하는 문제가 있었습니다. 이들을 다시 입양하는 것은 불가능하므로(TH-D2), 유일하고 지속 가능한 해결책은 *예방 및 수거*입니다.

**결과.**
- 작업자 매니페스트에 `pid`/`pgid`/`starttime`이 추가되고, `start_new_session=True`로 전체 서브트리가 단일 kill 가능 그룹이 됩니다.
- 영속 식별자 + `is_group_alive(pgid, starttime)` 생존 확인을 통해 재시작 결정이 하드코딩된 kill이 아니라 **고아별 정책**으로 바뀝니다: **드레인(drain, 유한 대기)**(타임아웃까지 대기 후 완료된 파일로부터 매니페스트 마감), **수거(reap)**(SIGTERM→유예→SIGKILL), 또는 **무시(ignore)**. `starttime` 검증이 PID 재사용을 방어합니다. 비용 효율적인 git-is-truth 소비자에게는 **유한 드레인**이 권장 기본값입니다.
- 프로세스 *입양*을 추가한 것이 아니라(TH-D2 유지), 죽은 부모가 남긴 프로세스의 *정리(수거)*를 추가한 것입니다.

상세 설계: `design/designs/process-lifecycle-and-reaping.md`.

## TH-D6. 생성별 모델/추론 노력 오버라이드는 명확히 실패를 알리고 감사(audit)되며, 하네스는 선택을 임의로 재단하지 않는다

**결정.** 조율자는 생성 시 작업자의 모델과 추론 노력(reasoning effort)을 오버라이드할 수 있습니다(`spawn_agent(model=…, effort=…)`). 명시적 인자가 항상 에이전트 템플릿의 기본값보다 우선합니다. 두 가지 불변 규칙이 적용됩니다:
1. **절대 조용히 넘어가지 않고 명확히 실패를 알린다(Fail loudly).** 요청대로 적용될 수 없는 오버라이드는 무시되거나 중복 적용되는 대신 `spawn_agent`에서 조율자가 볼 수 있는 ERROR를 반환합니다(노력 값을 전달할 수 없는 템플릿, 빈 레벨 등).
2. **감사 추적은 실제로 일어난 사실만을 기록한다.** 각 생성은 `requested_model`/`requested_effort`(조율자의 명시적 인자)와 `effective_model`/`effective_effort`(리졸브 후 실제로 주입된 값)를 `run.json`에 기록합니다.

**맥락.** loopy-loop의 모델 티어 정책을 위해 구축되었습니다. 강력한 하네스 조율자가 작업별로 더 저렴하거나 강력한 작업자를 선택하고, 외부 리뷰어가 실제로 해당 티어에서 작업이 수행되었는지 검증합니다.

**결과.** 하네스는 *렌더링 가능 여부*만을 검증하며 *정책*을 검증하지 않습니다(모델 허용 목록이나 비용 제한을 강제하지 않음). 선택의 타당성은 감사 필드를 검토하는 소비자의 판단에 맡깁니다.

## TH-D7. 임베디드 호출자는 명시적인 실행 및 위임 계약을 협상한다

**결정.** team-harness는 명명된 호출자 기능(capabilities)과 추가적인 `CallerContext`를 노출합니다. v1 계약을 선택한 호출자는 절대 추적 루트와 부모 시도/세션/할당 식별자를 제공합니다. 하네스는 해당 위치에 독립적인 실행 ID 자식 디렉터리를 생성하고 성공 및 구조화된 실패 시 정본 `run.json`, 세션 출력, 생성된 조율자 입력 경로를 반환합니다. 첫 공급자 호출 전에 생성된 조율자 입력을 영속화하고 모든 직접 생성에 대해 할당 엔벨로프를 자동으로 작성합니다.

구조화된 트레이스는 정확한 조율자 입력, 직접 할당, 작업자 프롬프트, 명령어, stdout/stderr 경로, 공급자 세션 식별자를 보존합니다. JSON 아티팩트는 원자적으로 교체되며, 작업자 스트림은 호출자 소유의 정본 로그 파일에 직접 기록됩니다. 최종 실행 스냅샷은 작업자 감시자 및 세션 캡처 태스크의 완료를 대기합니다.

내장된 `type=harness`의 경우 검증된 `TEAM_HARNESS_CALLER_CONTEXT` 엔벨로프를 자식 환경으로 자동 전파합니다. 중첩 조율자는 외부 세션/깊이/워크플로 식별자를 유지하면서 자체 추적 루트와 부모 실행 ID를 전달받습니다.

추가적인 `capability_roster_context_v1` 기능은 호출자가 동결된 하네스 패밀리/강도 티어 명부의 절대 경로, 다이제스트 및 컴팩트 JSON 요약을 제공할 수 있게 합니다.

**맥락.** loopy-loop와 같은 임베딩 소비자는 영속 세션 트리를 소유하지만, 과거 team-harness는 조율자 `run.json`을 전역 개인 디렉터리에 보관하고 작업자 아티팩트는 호출자 출력 아래에 두어 경로가 분리되는 문제가 있었습니다.

**결과.** 패키지 버전 추측이 아닌 기능 명칭이 호환성 경계가 됩니다. 컨텍스트 인식 실행은 독립적이며 모든 직접 에이전트는 영속 입력과 외부 생태계 내 위치를 갖습니다. 상세 계약: `design/designs/embedded-caller-run-and-spawn-contract.md`.

## TH-D8. 조율자 셸 명령어는 명시적인 전체 명령 데드라인을 갖는다

**결정.** 조율자의 `bash` 도구는 기존의 120초 기본값을 유지하면서 선택적인 양의 정수 `timeout_seconds`를 허용합니다. 이 값은 순차적인 모든 자식 작업을 포함한 전체 포그라운드 셸 명령의 데드라인입니다. 임의의 최대값은 없습니다. 모든 명령은 새 프로세스 그룹에서 시작됩니다. 타임아웃, 도구 취소 또는 기타 실행 실패 시 그룹에 SIGTERM을 보내고, 짧은 유예 기간을 대기한 뒤, 그룹 리더가 남아 있으면 SIGKILL을 보내고 셸을 수거합니다. 리더 검사는 재활용된 프로세스 그룹 ID에 시그널이 전달되는 것을 방지합니다.

**맥락.** 기존의 고정 120초 데드라인은 장시간 실행되는 정당한 포그라운드 도구(예: 여러 검사를 순차 실행하는 `eval-banana`)를 조기에 강제 종료시켜 종합 보고서 생성을 방해했습니다. 백그라운드로 돌리고 PID를 추측하는 것은 프로세스 정리와 오류 추적을 약화시킬 뿐이었습니다.

**결과.** 기존 호출은 기본값에서 바이트 단위 호환성을 유지합니다. 장기 배치를 실행하는 조율자는 전체 포그라운드 작업에 충분한 명시적 데드라인을 전달해야 합니다. 상세 계약: `design/designs/coordinator-shell-command-lifecycle.md`.

## TH-D9. 조율자의 아티팩트 읽기는 경로 기반이며 범위가 제한되고 페이지 조회가 가능하다

**결정.** 호출자 엔벨로프와 프롬프트는 아티팩트 내용이 아니라 절대 아티팩트 경로를 제공합니다. 일반 파일 내용을 반환할 수 있는 두 조율자 도구는 해당 경로 경계에서 크기가 제한됩니다:
- `read_file`은 디코딩된 문자 기준 최대 32,768자, UTF-8 인코딩 후 최대 32KiB와 짧은 메타데이터를 반환합니다. `offset_chars`와 `limit_chars` 인자를 통해 명시적인 임의 접근 페이지 조회를 지원합니다.
- `read_new_file_content`는 실행별 추가 커서로부터 동일한 콘텐츠 한도 내에서 반환합니다. 읽지 않은 잔여분을 FIFO 순서로 보존하며 더 읽을 내용이 있으면 동일 경로로 다시 호출할 것을 안내합니다.

소용량 파일 읽기는 래퍼 없이 정확한 내용을 그대로 반환합니다. 소스 파일 전체는 수정되지 않고 온전히 유지됩니다.

**맥락.** 평가 실행기가 1.9MiB 크기의 보고서를 열었을 때 구버전 도구가 파일 전체를 반환하여 다음 조율자 요청이 모델 컨텍스트 한도를 초과해 실패한 사고가 있었습니다. 파일 도구 자체가 무제한인 상태에서는 경로 전용 프롬프팅만으로 안전을 보장할 수 없었습니다.

**결과.** 조율자는 여전히 자율적입니다. 하네스는 의미 필드를 임의 선택하거나 내용을 사전 요약하지 않으며, 단지 각 읽기 작업이 전송 용량 내에 맞도록 보장할 뿐입니다. 상세 계약: `design/designs/bounded-coordinator-file-reading.md`.

## TH-D10. 작업자의 하드 속도 제한(Rate-limit) 발생 시 실행 범위의 패밀리 서킷을 연다

**결정.** 작업자가 종료된 후, team-harness는 캡처된 stdout JSONL에서 명시적인 하드 공급자 시그널(HTTP 429를 보고하는 실패 결과, 또는 `rejected` 상태의 `rate_limit_event`)을 스캔합니다. 거부 이벤트는 작업자 CLI가 내부 재시도 후 성공할 수 있으므로 잠정적이며, 프로세스 종료 코드 0은 패밀리 차단을 방지하는 두 번째 가드입니다.

활성 상태는 에이전트 템플릿 패밀리(`claude`, `codex`, `gemini` 등)를 키로 사용합니다. 유효 만료 시점까지 동일 패밀리에 대한 `spawn_agent` 호출은 할당, 에이전트 레코드 또는 프로세스를 생성하지 않고 구조화된 거부 응답을 반환합니다.

**맥락.** Claude 계정 7일 제한에 걸렸을 때 프로덕션 조율자가 4턴에 걸쳐 약 9개의 Claude 서브프로세스를 반복 실행하고 잃어버리는 문제가 있었습니다. 이미 몇 시간 뒤로 지정된 리셋 시간이 스트림에 포함되어 있었음에도 반복적인 시작 및 장애 지연 비용을 치렀습니다.

**결과.** 작업자 프로세스는 TH-D2에 따라 1회성으로 유지되고, 실패한 작업자는 TH-D3에 따라 일반 레코드로 남습니다. 새 서킷은 불필요한 중복 실행만 차단합니다. `agent_availability`는 기존 `list_agents`를 깨뜨리지 않고 조율자에게 별도 조회 도구를 제공합니다. 모든 차단 기록은 감사용으로 `run.json`의 `rate_limited_families`에 추가됩니다. 상세 계약: `design/designs/worker-rate-limit-circuit-breaker.md`.

## TH-D11. 작업자의 판단(judgment) 산출물은 코드가 아니므로, 명시적으로 캡처하지 않는 한 git으로 되돌릴 수 없다

**결정.** 조율자가 작업자에게 자연어 프롬프트로 위임한 작업의 결과—판단, 분류, 좌표, 요약 등 코드 diff가 아닌 산출물—은 team-harness가 자동으로 버전 관리해주지 않습니다. `stdout`/`stderr`가 로그 파일로 리다이렉트된다는 사실(TH-D2)은 그 실행의 *기록*을 남길 뿐, *되돌릴 수 있는 상태*를 만들어주지 않습니다. 동일한 프롬프트를 다시 실행해도 동일한 산출물이 나온다는 보장이 없으므로(작업자 모델은 결정적이지 않거나, 호스팅된 모델 자체가 시간이 지나며 교체될 수 있음), "재실행"은 "복원"과 다릅니다. 소비자가 특정 시점의 작업자 판단을 나중에 재구성하거나 이전 판단으로 되돌려야 한다면, 그 판단의 원시 산출물을 **소비자가 직접, 버전 관리되는 아티팩트로 명시적으로 저장**해야 합니다 — team-harness의 로그 파일이나 세션 캡처(TH-D4)에 의존해서는 안 됩니다.

**맥락.** 코드 변경은 결정적이고 diff 가능하므로 `git revert`가 "그 시점 파일 내용"을 정확히 복원합니다. 반면 작업자에게 위임한 판단 작업(예: 이미지를 보고 좌표를 찍거나, 텍스트를 분류하거나, 프롬프트를 개선하는 것)은 결과가 자연어/구조화 텍스트로 나오고, 그 산출물 자체가 별도로 캡처되지 않으면 세션이 끝나는 순간 사실상 증발합니다. 로그 파일이 남아있다 해도, 그걸 소비자가 다음 실행에서 다시 읽어 쓰는 구조로 명시적으로 짜두지 않았다면 "그때 무슨 판단이었는지"는 재구성 불가능합니다. 이는 이론적 우려가 아니라, 반복적인 판단-보정 사이클(같은 이미지에 대해 여러 번 다른 프롬프트로 판단을 재실행하며 그때그때 캐시 파일에 수동으로 저장했던 실제 파이프라인)에서 직접 관찰된 패턴입니다: 코드(파이프라인 로직)는 git으로 언제든 되돌릴 수 있었지만, 작업자의 판단 결과는 파이프라인 밖에서 소비자가 직접 캐시 디렉터리를 만들어 버전 관리하지 않았다면 이전 판단을 복원할 방법이 없었습니다.

**결과.** team-harness를 사용해 재현 가능성/감사(audit)가 중요한 워크플로를 만드는 소비자는, 작업자 산출물 중 "나중에 되돌리거나 재사용해야 할 수 있는 것"을 하네스의 로그/세션 메커니즘과는 별개로 **자체적으로 캐싱/버전관리**해야 합니다(예: 프레임 ID나 요청 키로 색인된 결과 파일을 커밋). team-harness 자체는 이 캐싱 계층을 강제하거나 대신 제공하지 않습니다 — 조율자는 오케스트레이션만 담당하고(TH-D1) 산출물의 영속성 정책은 소비자의 책임입니다. 구체적인 실천 패턴(코드 변경 없이 지금 바로 적용 가능): `design/designs/worker-judgment-durability-guide.md`.

## TH-D12. tmux 워커 뷰는 순수 관찰용 레이어이며, 작업자의 재연결 가능한 세션이 되어서는 안 된다

**결정.** `TeamHarnessAgentRunner`(및 이를 통해 Harness Protocol MODE A/B/C, `th protocol run|resume|relay` CLI)는 선택적으로 `tmux_session`을 받아 각 worker가 spawn될 때마다 그 worker의 stdout 로그 파일을 `tail -F`하는 tmux 창을 하나씩 엽니다(`agents/tmux_view.py`). 이 창은 순전히 읽기 전용 관찰(observability) 도구입니다: worker의 stdin에는 어떤 방식으로도 연결되지 않으며, worker 프로세스 자체에 attach하지도 않습니다. `tmux`가 설치되어 있지 않거나 창 생성이 실패해도 예외를 던지지 않고 조용히 view 없이 진행합니다 — 관찰 레이어의 실패가 실행 자체를 실패시켜서는 안 됩니다.

**맥락.** 사용자가 여러 worker(codex/claude/antigravity 등)를 병렬로 실행할 때 "각 worker가 무엇을 하고 있는지 실시간으로 지켜보다가, 이상하면 사람이 직접 끊고 싶다"는 요구가 있었습니다. 기존에는 worker의 stdout/stderr가 로그 파일에만 기록되어(TH-D2), 사용자가 그 파일을 직접 `tail -f`하지 않는 한 진행 상황을 볼 방법이 없었습니다. tmux는 이 문제를 "한 화면 안에 worker별 창을 여러 개 띄우고 `Ctrl+b`+숫자로 전환"하는 형태로 해결합니다. 다만 TH-D2는 "작업자는 재연결 가능한 세션이 아니라 1회성 배치 서브프로세스"라고 못박고 있으므로, tmux 창을 worker의 실제 controlling terminal로 만들어(예: worker 프로세스 자체를 tmux 창 안에서 직접 실행) 그 경계를 흐리지 않도록 의도적으로 별도의 `tail -F` 프로세스만 그 창에서 실행하는 설계를 택했습니다. worker 프로세스 자체는 지금까지와 동일하게 `spawner.spawn()`으로, stdin은 `DEVNULL`인 채로 완전히 분리되어 실행됩니다.

**결과.** tmux 창은 순수한 부가 기능이며 team-harness의 핵심 실행/복구 경로(TH-D5의 프로세스 신원 추적, `read_agent_output`의 로그 파일 읽기 등)에 어떤 영향도 주지 않습니다. `tmux_session`을 넘기지 않거나 `tmux`가 없는 환경(CI 등)에서는 지금까지와 완전히 동일하게 headless로 동작합니다. 사람이 직접 worker를 끊고 싶을 때는 이 tmux 창으로 상태를 지켜보다가 REPL의 `/kill <agent_id>` 명령(coordinator LLM이 아니라 사람이 직접 트리거하며, `kill_agent` 도구의 "너무 성급하게 끄지 말라"는 휴리스틱을 우회함)을 사용합니다.

## TH-D13. MODE A의 세 worker 단계는 결과 처리가 아니라 에이전트 호출만 동시에 실행한다

**결정.** `run_mode_a`의 INDEPENDENT_WORK, CROSS_REVIEW, RESPONSE 세 단계는 각각 두 worker에 대해 `agent_runner.run_agent(...)`를 `asyncio.gather`로 동시에 실행합니다. 다만 병렬화 대상은 **에이전트 호출 그 자체뿐**입니다 — 두 호출의 결과를 `state`에 반영하는 로직(성공/실패 판정, `_block()`으로 조기 중단, 체크 실행, 체크포인트 생성, `state.handoffs`/`state.cross_reviews`/`state.responses` 기록)은 `asyncio.gather`가 끝난 뒤 기존과 동일하게 worker 순서대로 순차 처리됩니다. 즉 "동시에 실행되는 것"과 "상태를 변경하는 것"을 의도적으로 분리했습니다: 두 worker 코루틴은 실행되는 동안 `state`의 서로 다른(disjoint) 키만 읽을 뿐 쓰지 않으므로, 실제 동시 실행 구간에는 공유 가변 상태에 대한 경합(race)이 존재하지 않습니다.

**맥락.** MODE A는 이름 자체가 "PARALLEL COMPETITION"이고 `design/harness_protocol/MODES.md`도 "같은 작업을 Codex/Gemini가 독립 수행"이라고 정의하지만, 실제 구현은 `for worker in workers: await agent_runner.run_agent(...)` 형태의 순차 for문이었습니다 — worker_1이 완전히 끝나야 worker_2가 시작되어, 이름이 약속하는 "경쟁"이 실제로는 벽시계 기준 2배 느린 순차 실행이었습니다(실제로 스크래치 저장소에 대해 돌려서 `protocol_events.jsonl`의 `worker.finished` 타임스탬프로 검증: 수정 전에는 두 worker 완료 시각이 각자의 실행 시간만큼 떨어져 있었고, 수정 후에는 7ms 이내로 겹침). worker_1/worker_2는 이미 서로 다른 git worktree(WORKTREE_SETUP 단계에서 생성)에서 작업하므로 파일 충돌 없이 병렬화가 안전했습니다. 단순히 전체를 `asyncio.gather`로 감싸지 않은 이유는, 기존 코드가 매 worker 처리 직후 `state_mgr.save_state(state)`를 호출하고 실패 시 즉시 `_block()`으로 함수를 종료하는 구조였는데, 두 코루틴이 그 부작용(상태 저장, 조기 반환)을 동시에 일으키게 두면 어느 kwargs 순서로 상태가 저장되는지, 어느 실패가 최종 blocker 메시지로 기록되는지가 실행마다 달라질 수 있었기 때문입니다. "에이전트 호출만 병렬, 상태 반영은 순차"로 나누면 이 결정성을 그대로 유지하면서 실제 병목(모델 응답 대기 시간)만 병렬화할 수 있습니다.

**결과.** MODE A를 통해 만드는 tmux 창 라벨(TH-D12)도 이 병렬 구조를 전제로 설계되었습니다 — worker별 현재 라벨을 `TeamHarnessAgentRunner` 인스턴스에 상태로 저장하는 방식은 두 worker가 동시에 같은 인스턴스로 `run_agent()`를 호출하는 순간 경합이 생기므로 채택하지 않았고, 대신 `label`을 매 `run_agent()` 호출의 명시적 인자로 전달합니다(`AgentRunner` Protocol에 `label: str | None = None`을 추가 — 하위 호환을 위해 항상 선택 인자). MODE C의 DESIGN/IMPLEMENT/REVIEW 단계나 MODE B의 relay처럼 애초에 순차적이어야 하는 단계(다음 단계가 이전 단계의 산출물에 의존)는 이번 변경의 대상이 아니며, 그 단계들은 계속 순차 실행됩니다. COMPARE 단계(WAITING_USER 직전)는 이제 실제로 비교 리포트를 생성해 `state.compare_path`에 기록하며, `resume_mode_a`의 최종 병합 프롬프트도 이 리포트를 읽어 포함시킵니다 — 이전에는 `compare_text=""`로 하드코딩되어 있었습니다.

## TH-D14. MODE B의 CONTINUE 단계는 실제로 다음 에이전트를 호출해야 하며, bookkeeping만으로 DONE을 자칭해서는 안 된다

**결정.** `run_mode_b`의 CONTINUE 단계는 이제 `agent_runner.run_agent()`를 실제로 호출해 다음 에이전트에게 남은 작업을 이어서 시킵니다. 프롬프트(`build_relay_prompt`)는 이전 에이전트가 멈춘 단계, 최근 커밋 로그, 커밋되지 않은 diff/변경 파일 목록을 담아 "여기서부터 이어서 하라"고 명시합니다. 호출이 실패하면 다른 단계들과 동일하게 `_block()`으로 중단하고, 성공하면 MODE A/C와 동일한 패턴으로 CHECK를 실행한 뒤 `checkpoint_worktree()`로 새 체크포인트를 남기고 FINAL로 종료합니다. 부수적으로, `state.relay["remaining_work"]`를 기록하는 시점이 GIT_VERIFY 단계가 `state.stage`를 자신의 값으로 덮어쓴 **이후**였던 기존 버그도 함께 고쳤습니다 — 항상 `"GIT_VERIFY"`라는, 정보량이 0인 값만 기록되고 있었습니다. 이제 함수 진입 직후, 어떤 단계도 `state.stage`를 건드리기 전에 원래 값을 별도 지역 변수(`stage_at_handoff`)로 캡처합니다.

**맥락.** 실제로 MODE A/B/C 구현 상태를 점검하던 중 `run_mode_b`의 CONTINUE 구현부에 이런 주석이 그대로 남아있는 것을 발견했습니다: `# In a full implementation, this would resume the remaining pipeline stages. # For now, we mark the relay as set up and ready.` 즉 코드 스스로 미완성임을 명시하고 있었고, 함수 시그니처에 `agent_runner: AgentRunner`를 필수 인자로 받으면서도 실제로는 단 한 번도 사용하지 않는 상태였습니다. `design/harness_protocol/MODES.md`가 정의하는 MODE B("같은 작업을 다른 AI가 이어받음")는 이 상태에서는 실제로 성립하지 않았습니다 — `th protocol relay`를 실행해도 사람이 보기엔 "완료됐다"고 나오지만 실제로는 어떤 파일도 바뀌지 않고 상태 기록만 갱신됐습니다.

**결과.** MODE B도 이제 MODE A/C와 동일하게 "에이전트 호출 → 결과 처리(성공/실패) → CHECK → 체크포인트 → FINAL"이라는 공통 골격을 따릅니다. `relay_evidence()`의 반환 타입도 이 작업 중 `dict[str, object]`에서 `git_preflight()`의 `GitPreflight`와 짝을 이루는 `RelayEvidence` 데이터클래스로 바꿨습니다 — 느슨한 dict 타입이 `build_relay_prompt()`처럼 정확한 타입을 요구하는 함수에 값을 넘길 때 pyright 오류를 유발했고, 애초에 같은 파일의 `GitPreflight`와 형태를 맞추는 편이 더 일관적이었습니다. `next_agent`로 에이전트 종류만 오버라이드하고 모델은 지정하지 않는 경우(CLI의 `--next-agent`가 정확히 이 형태), 모델은 해당 에이전트 자체의 기본값에 맡깁니다 — `mode_b_default`를 전혀 쓰지 않은 요청에 그 스펙의 모델을 억지로 끼워 넣지 않기 위함입니다.

## TH-D15. MODE A의 resume는 선택된 worker의 worktree/branch를 active_worktree/active_branch에 기록해, MODE B가 이어받을 대상을 갖게 한다

> **TH-D16에서 변경됨:** active_worktree/active_branch는 이제 선택된 worker의 브랜치가 아니라 통합(integration) 브랜치를 가리킵니다. "MODE A 출신 작업도 MODE B로 이어받을 수 있어야 한다"는 이 항목의 목적은 그대로 유지됩니다.

**결정.** `resume_mode_a`는 사용자가 SELECT_WORKER_1/SELECT_WORKER_2/SELECT_HYBRID로 선택을 마치면, 선택된 worker(HYBRID는 첫 번째 worker를 대표로) 의 worktree 경로와 branch를 각각 `state.active_worktree`, `state.active_branch`에 기록합니다. 같은 시점에 `state.logical_agent`/`state.backend_agent`도 그 worker의 실제 agent_type으로 채웁니다(예: `codex`). REWORK/CANCEL 선택은 이 필드를 건드리지 않습니다 — 이어받을 확정된 작업 라인이 없는 상태이기 때문입니다.

**맥락.** MODE A로 시작한 작업을 실제로 `th protocol relay`(MODE B)로 넘기려 시도했더니 `run_mode_b`의 GIT_VERIFY 단계가 항상 `"No active worktree in state"`로 막혔습니다. 원인은 `state.active_worktree`/`active_branch`(및 `logical_agent`)를 지금까지 **MODE C만** 채우고 있었기 때문입니다 — MODE A는 `state.worktrees`(worker별 딕셔너리)라는 별도 구조를 쓰고, 어느 코드 경로에서도 이 두 필드에 값을 넣지 않았습니다. `design/harness_protocol/MODES.md`가 정의하는 MODE B("현재 작업의 Git branch, worktree, checkpoint, diff, state를 유지한 채 다음 Agent가 이어받는 방식")는 "현재 작업"이 어느 MODE에서 왔는지 가리지 않아야 하는데, 실제 구현은 MODE C에서 시작한 작업만 이어받을 수 있었습니다. TH-D14로 MODE B의 CONTINUE 단계를 실제로 동작하게 고친 뒤에야, 그 앞단인 GIT_VERIFY가 MODE A 출신 상태를 애초에 통과시키지 못한다는 사실이 실제 A→B 연쇄 테스트에서 드러났습니다.

**결과.** 최종 병합(`CODEX_MERGE`) 이후 base_repo에 통합된 결과 자체가 아니라, 선택된 worker의 (병합 전) worktree/branch가 "이어받을 대상"이 됩니다 — MODE B는 `active_worktree == base_repo`를 명시적으로 거부하므로(사용자 저장소에 worktree 없이 직접 쓰지 않기 위한 기존 가드), base_repo를 active_worktree로 삼을 수는 없었습니다. 따라서 MODE A→B로 이어받은 다음 에이전트의 작업은 그 worker 브랜치 위에서 계속되며, base_repo에 다시 합치려면 별도의 병합 절차(사람이 직접, 또는 또 다른 MODE A/C 실행)가 필요합니다 — MODE B는 그 재병합을 자동으로 하지 않습니다. SELECT_HYBRID처럼 두 worker가 모두 선택된 경우에도 MODE B는 한 번에 하나의 branch만 이어받을 수 있으므로 첫 번째 worker를 대표로 삼습니다.

## TH-D16. Protocol 실행은 base 저장소의 작업 트리를 절대 수정하지 않는다 — 결과는 task 브랜치에 커밋되고, base 반영은 사람이 merge한다

**결정.** MODE A/B/C 모두 최종 결과를 `task/<task-id>/...` 브랜치에 커밋으로 남기고, 사용자가 지정한 base 저장소(`--repo`)의 작업 트리와 HEAD는 건드리지 않습니다. MODE A의 최종 통합(CODEX_MERGE)은 이제 base 작업 트리가 아니라, 동결된 base commit에서 새로 딴 `task/<task-id>/integration` worktree에서 실행되고, 하네스가 그 결과를 체크포인트 커밋합니다. 통합 에이전트가 지시와 달리 직접 커밋한 경우(예: `git merge`)에는 그 HEAD를 결과로 인정하고, 통합 브랜치가 base commit에서 한 커밋도 나아가지 않았다면 INTEGRATED가 아니라 BLOCKED로 끝냅니다(TH-D3: 정상 반환 ≠ 성공). 통합 브랜치는 `active_worktree`/`active_branch`가 되어 MODE B 릴레이의 출발점이 됩니다(TH-D15 갱신). 실행이 DONE으로 끝나면 CLI가 결과 브랜치와 `git -C <repo> merge <branch>` 명령을 출력합니다.

**맥락.** 실제 A→B→C 연속 테스트에서 두 모드가 서로 다르게 동작하는 것이 드러났습니다. MODE A는 통합 에이전트가 base 작업 트리를 직접 수정하되 커밋은 하지 말라는 지시를 받아, 결과가 uncommitted 변경으로 남았고 — 그 직후 같은 저장소로 시작한 MODE C가 GIT_PREFLIGHT에서 "Repository has uncommitted changes"로 막혔습니다. 반대로 MODE C는 결과를 pipeline 브랜치에만 커밋하고 base를 건드리지 않아, FINAL/DONE이라고 표시되는데 사용자는 결과가 어느 브랜치에 있는지 찾아야 했습니다. 사람이 검토하기 전에 base 브랜치를 바꾸지 않는다는 원칙은 두 방식에 공통이지만, 그 원칙을 지키는 방법이 달랐고 MODE A 쪽 방법은 다음 실행을 막는 부작용이 있었습니다.

**결과.** base 저장소는 protocol 실행 전후로 항상 깨끗하게 유지되므로 연속 실행이 막히지 않습니다. 결과를 base 브랜치에 반영할지, 언제 반영할지는 사람이 `git merge`로 결정합니다 — protocol은 자동 병합하지 않습니다. MODE A의 worker worktree와 통합 worktree는 서로 다른 브랜치이므로, 통합 에이전트는 공유된 git 객체 DB를 통해 선택된 worker의 체크포인트를 가져옵니다(프롬프트에 브랜치·체크포인트·worktree 경로가 모두 제공됨).


## TH-D17. Protocol의 role별 기본 모델은 값싼(simple) 티어를 쓰며, effort를 실제로 worker에 전달한다

**결정.** `ProtocolConfig`의 7개 role(`mode_a_worker_1`, `mode_a_worker_2`, `mode_a_final`, `mode_b_default`, `mode_c_design`, `mode_c_implement`, `mode_c_review`) 기본값이 이제 명시적인 모델(과 codex 역할은 `effort`)을 가집니다: codex 역할은 `gpt-5.6-terra`/`effort="high"`, antigravity 역할은 `Gemini 3.8 Flash (High)`(effort 없음), claude 역할(mode_c_design)은 `claude-sonnet-5`. `ProtocolAgentSpec`에 `effort` 필드가 추가됐고, `AgentRunner.run_agent()`(및 `TeamHarnessAgentRunner`, `spawner.spawn()` 호출)가 이제 `effort`를 실제로 worker에 전달합니다 — 지금까지 Protocol 코드는 `effort`를 어디에도 넘긴 적이 없었습니다. 각 role은 기존 `HARNESS_MODE_*_MODEL`과 대칭인 `HARNESS_MODE_*_EFFORT` 환경변수로, 또는 런타임 `ProtocolAgentSpec(model=..., effort=...)`로 여전히 오버라이드할 수 있습니다.

**맥락.** 사용자가 실제로 codex 토큰 할당량을 단순 작업에서 소진한 사례를 보고했습니다. 원인을 추적해보니: `ProtocolAgentSpec`의 기본 `model`이 `None`이었고, `run_agent()`가 `model=None`으로 worker를 spawn하면 `agents/template.py`의 codex 템플릿 자체 기본값인 `gpt-5.6-sol`(사용자 자신이 정의한 티어링 정책에서 "복잡한 작업용" 티어)이 조용히 적용됐습니다 — Protocol이 작업의 난이도를 판단하는 로직을 전혀 갖고 있지 않은데도, "판단하지 않음"의 결과가 항상 "비싼 쪽"으로 떨어졌던 것입니다. 사용자는 이미 `~/.team-harness/config.toml`의 코디네이터 시스템 프롬프트에 "애매하면 단순(저렴한) 티어를 기본값으로 하라"는 정책을 직접 적어두었지만, 이는 일반 코디네이터(LLM)의 자체 판단에만 적용되고 Protocol의 정적 설정에는 전혀 관여하지 않았습니다.

**결과.** 이 변경은 `design/harness_protocol/`이 아직 이 저장소 전용의 비교적 새 기능이고(AGENTS.md 규칙 3이 우려하는 `DEFAULT_AGENT_TEMPLATES`나 `Config.model` 같은 오래 정착된 공개 계약과는 다름), 사용자 자신이 이 저장소의 소유자로서 명시적으로 요청한 방향이라는 점에서 `ProtocolConfig`의 기본값만 바꾸는 선택을 했습니다. **`agents/template.py`의 `DEFAULT_AGENT_TEMPLATES["codex"].default_model`이나 `Config.model`(코디네이터 자신의 모델) 자체는 건드리지 않았습니다** — 이들은 team-harness 전체와 다른 소비자(`loopy-loop` 등)에 영향을 미치는 훨씬 넓은 범위의 계약이라, 이번 변경 범위 밖으로 뒀습니다. 정말로 복잡한 작업에는 여전히 `HARNESS_MODE_*_MODEL`/`_EFFORT` 환경변수나 CLI 오버라이드로 `gpt-5.6-sol`/`effort=medium` 등을 명시적으로 선택할 수 있습니다 — 실패 모드가 "판단 안 된 쉬운 작업에 비싼 티어를 쓴다"에서 "판단 안 된 어려운 작업에 조금 약한 티어를 쓴다"로 바뀌었을 뿐입니다.

## TH-D18. Protocol 실행은 worker 실패의 원인을 분류해 기록하고, 하드 rate-limit 패밀리에 대한 낭비성 재실행을 차단한다 — 단 role의 백엔드를 임의로 바꾸지는 않는다

**결정.** `TeamHarnessAgentRunner`(MODE A/B/C가 공유하는 단 하나의 worker 실행기)가 이제 두 가지 일을 추가로 합니다.

1. **분류(classify).** worker가 실패하면(0이 아닌 종료 코드 또는 타임아웃) 실패 원인을 구조화해 `AgentResult.failure_classification`에 담고, 이를 `protocol_state.json`의 `handoffs` 항목과 `protocol_events.jsonl`에 남깁니다. 분류는 두 단계입니다. 먼저 TH-D10의 엄격한 stdout JSONL 스캔(`detect_rate_limit_from_path`)으로 **명시적인 공급자 거부**(429 결과 또는 `rejected` 상태의 `rate_limit_event`)만을 찾습니다. 여기에 걸리면 `category="rate_limit"`과 함께 `family`·`resets_at`·`suggested_action`을 기록합니다. 걸리지 않으면 `agents/api_error_classifier.py`의 정규식 스캔으로 `rate_limit`/`overloaded`/`auth`/`quota`/`server_error`/`model_unavailable` 중 하나를 **참고용으로만** 붙입니다. 어느 쪽에도 걸리지 않으면 분류는 `None`입니다 — 테스트 실패나 코드 버그처럼 "worker가 제 일을 하고 나쁜 소식을 보고한" 경우이며, 이를 공급자 장애로 오인해서는 안 됩니다.

2. **차단(block).** 엄격한 스캔이 하드 거부를 찾은 경우에만 실행 범위(run-scoped) `RateLimitCircuitBreaker`의 해당 **패밀리** 서킷을 엽니다. 서킷이 열려 있는 동안 같은 패밀리로 들어오는 stage 요청은 프로세스·에이전트 레코드·로그 파일을 만들지 않고 즉시 실패 `AgentResult`(`spawned=False`, `exit_code=None`)로 거부됩니다. 참고용 정규식 분류는 **절대 서킷을 열지 않습니다**: 테스트 로그에 "rate limit"이라는 문자열이 있다는 사실은 이 계정이 실제로 스로틀링되었다는 증거가 아닙니다.

**하지 않는 것.** 서킷이 열렸을 때 하네스가 그 role을 다른 에이전트 패밀리로 자동 교체하지 않습니다. TH-D6에 따라 하네스는 *렌더링 가능 여부*만 검증하고 *정책*은 소비자 판단에 맡기며, 사용자가 role에 지정한 백엔드를 조용히 재단하지 않습니다. 대신 `suggested_action`으로 "리셋 이후 재실행하거나 role을 다른 패밀리로 설정하라"고 사람에게 알립니다. 자동 폴백이 필요하다면 그것은 별도의 명시적 opt-in 기능이어야 하며, 이 항목은 그 기능이 아닙니다.

**맥락.** protocol 실행은 소수의 에이전트 패밀리에 여러 worker를 부채꼴로 펼칩니다. MODE A 하나만 해도 `INDEPENDENT_WORK`·`CROSS_REVIEW`·`RESPONSE`에서 worker마다 한 번씩, 그리고 `CODEX_MERGE`에서 한 번 더 spawn합니다. 이 변경 전까지 `protocol/`에는 rate-limit·재시도·오류 분류 코드가 **한 줄도 없었습니다**(`grep -rn 'rate_limit\|retry\|classify' src/team_harness/protocol/` 결과 0건). 즉 TH-D10의 서킷 브레이커는 코디네이터 경로(`tools/agent_tools.py`)에만 연결되어 있었고, protocol 경로는 `returncode == 0`인지만 보고 있었습니다. 그 결과 첫 worker가 하드 429를 맞아도 남은 stage들이 같은 패밀리로 계속 spawn되어 매번 프로세스 시작 비용과 타임아웃(기본 `agent_timeout_sec=600`)을 다시 지불했고, 최종 상태에 남는 설명은 `"Agent process exited with code 1"` 뿐이라 사람이 로그를 직접 뒤져야 원인을 알 수 있었습니다. TH-D10의 맥락에 기록된 "Claude 7일 제한에 걸린 조율자가 9개 서브프로세스를 반복 실행해 잃어버린" 문제가 protocol 경로에서 그대로 재현될 수 있는 상태였습니다.

**결과.** worker는 TH-D2대로 1회성으로 유지되고, 실패한 stage는 TH-D3대로 일반 레코드로 남습니다. 새 서킷은 이미 실패가 확정된 중복 실행만 막습니다. `Config.rate_limit_circuit_breaker = false`로 끄면 TH-D18 이전과 정확히 동일하게 동작합니다(분류도 차단도 하지 않음). `AgentResult`에 `spawned: bool = True`와 `failure_classification: dict | None = None` 두 필드가 **추가**되었고 기존 필드는 그대로이므로, `AgentRunner` 프로토콜을 자체 구현한 소비자도 두 필드의 기본값을 그대로 받아 깨지지 않습니다. 감사 정합성을 위해 `AgentResult.resolve_effective_model()` 헬퍼가 추가되었습니다 — `spawned=False`인 stage는 실제로 아무 모델도 쓰지 않았으므로 role에 설정된 모델을 `effective_model`로 보고하지 않고 `None`을 보고합니다(TH-D6의 "감사 추적은 실제로 일어난 사실만 기록한다"). 이 헬퍼는 MODE A에 4번, MODE C에 1번 중복돼 있던 동일 로직을 한곳으로 합친 것이기도 합니다.

## TH-D19. Protocol의 role 설정은 `config.toml` 계층을 따르고, 실행별 오버라이드는 하나의 반복 가능한 CLI 플래그로 받는다

**결정.** Harness Protocol의 7개 role(`mode_a_worker_1`, `mode_a_worker_2`, `mode_a_final`, `mode_b_default`, `mode_c_design`, `mode_c_implement`, `mode_c_review`)에 대한 `agent`/`model`/`effort` 설정이 이제 다음 우선순위로 해석됩니다(각 필드는 독립적으로 해석됩니다).

1. `load_protocol_config`의 명시적 런타임 인자(`mode_c_design=ProtocolAgentSpec(...)` 등), 그다음 `runtime_roles={역할: {필드: 값}}`
2. `HARNESS_MODE_<ROLE>_{AGENT,MODEL,EFFORT}` 환경변수(`os.environ`이 `.env`보다 우선)
3. 프로젝트 `.team-harness/config.toml`, 그다음 전역 `~/.team-harness/config.toml`의 `[protocol.roles.<역할>]` 테이블
4. `ProtocolConfig`의 내장 기본값(TH-D17의 값싼 티어)

3번이 새로 추가된 계층입니다. CLI에서는 `th protocol run|resume|relay --set-role <역할>.<필드>=<값>`(반복 가능)이 1번 계층으로, `--agent-timeout`/`--check-timeout`이 각각 `agent_timeout_sec`/`check_timeout_sec`로 전달됩니다. 잘못된 role 이름이나 필드 이름은 `config.toml`에서든 `--set-role`에서든 **조용히 무시되지 않고 오류로 거부**됩니다.

**맥락.** CLAUDE.md는 이 프로젝트의 설정 우선순위를 "CLI 플래그 → 환경변수 → 로컬 `config.toml` → 전역 `config.toml` → 내장 기본값"으로 문서화하고 있지만, protocol의 role 설정만 이 사슬에서 빠져 있었습니다. `load_protocol_config`는 런타임 인자 → `HARNESS_MODE_*` 환경변수 → `.env` → 기본값만 보았고, `config.toml`의 두 계층은 아예 읽지 않았으며 CLI 플래그도 존재하지 않았습니다. 그 결과 TH-D17의 맥락에 기록된 상황 — 사용자가 이미 `~/.team-harness/config.toml`에 자신의 모델 티어 정책을 적어두었는데 그것이 protocol에는 전혀 관여하지 못하는 상황 — 이 설정 측면에서도 그대로 남아 있었습니다. 티어를 바꾸려면 매번 환경변수를 export해야 했고, `agent_timeout_sec=600`/`check_timeout_sec=300`은 함수 기본값으로만 존재해 CLI에서는 도달할 방법이 아예 없었습니다.

**결과.** role 오버라이드를 전용 키워드 인자 21개(7 role × 3 필드)로 노출하는 대신 `runtime_roles`라는 중첩 dict 하나로 받기로 했습니다 — CLI가 `--set-role` 하나로 모든 조합을 전달할 수 있고, 새 role이나 필드가 추가될 때 시그니처가 늘어나지 않습니다. `--set-role`을 3번(config.toml) 계층이 아니라 1번(런타임) 계층에 넣은 것은 의도적입니다: 이번 실행을 위해 타이핑한 플래그가 셸에 남아 있는 오래된 `HARNESS_MODE_*` 변수에 밀리면 안 됩니다. `config.toml`은 `--repo`로 지정한 대상 저장소를 기준으로 탐색하므로, 저장소별 `.team-harness/config.toml`이 그 저장소에 대한 작업에 적용됩니다. 기존 `HARNESS_MODE_*` 환경변수 사용법은 그대로 동작하며, 새 계층은 그 아래에만 추가되었으므로 하위 호환입니다. `load_protocol_config(role_tables=...)`로 3번 계층을 직접 주입할 수 있어 테스트와 임베디드 호출자는 디스크를 읽지 않습니다.

## TH-D20. MODE C는 이미 지불한 stage를 다시 실행하지 않고 재개할 수 있고, 저장된 실행 상태는 조회 전용 명령으로 읽는다

**결정.** 두 가지를 추가했습니다.

1. **`resume_mode_c` / `th protocol resume`의 MODE C 경로.** 저장된 `protocol_state.json`을 읽어 `DESIGN`/`IMPLEMENT`/`REVIEW` 중 한 stage부터 파이프라인을 다시 진행합니다. 기존 task worktree와 동결된 base commit을 그대로 재사용하며, git preflight도 worktree 생성도 다시 하지 않습니다. `--from-stage`를 생략하면 `DONE`이 아닌 가장 이른 stage에서 재개하는데, 막힌 직후라면 그것이 곧 막힌 stage입니다. `run_mode_c`와 `resume_mode_c`는 `_run_pipeline`이라는 **하나의** 파이프라인 구현을 공유합니다 — 전자는 worktree를 만든 뒤 `DESIGN`부터, 후자는 이미 존재하는 worktree 위에서 지정된 stage부터 들어갑니다.

   `CHECK`/`TEST`/`FIX`는 재개 지점이 아닙니다. 이들은 리뷰 루프 내부의 단계라서, 루프 중간에서 멈춘 실행을 이어가는 정직한 방법은 `REVIEW`로 재진입해 **지금 코드 상태**를 다시 읽는 것입니다. 오래된 리뷰 지적 목록을 다시 `FIX`에 먹이는 것은 그 사이 코드가 바뀌었을 수 있으므로 재개가 아니라 재생(replay)입니다.

   `resume`은 CLI 플래그가 아니라 **저장된 상태의 `mode` 필드**로 분기합니다. MODE A에는 `--selection`이, MODE C에는 `--from-stage`가 유효하며 서로 바꿔 주면 오류로 거부됩니다.

2. **`th protocol status`.** `--run-dir`를 주면 한 실행의 stage별 기록(어떤 agent/model이 실행했는지, 성공/실패, TH-D18의 실패 분류와 리셋 시각, CHECK 결과, blocker)을 출력하고, 생략하면 최근 protocol 실행 목록을 출력합니다. 워커를 띄우거나 상태를 수정하지 않는 순수 조회 명령입니다.

**맥락.** MODE C는 최대 7단계(DESIGN → IMPLEMENT → TEST → CHECK → REVIEW → FIX → FINAL)이고 각 stage가 실제 워커 서브프로세스 한 번입니다. 이 변경 전까지 `th protocol resume`은 MODE A의 사용자 선택 전용이었고 MODE C에는 재개 경로가 아예 없었으므로, 5번째 stage에서 막힌 파이프라인을 이어가려면 `th protocol run`으로 DESIGN부터 전부 다시 실행해야 했습니다 — 이미 정상적으로 끝난 DESIGN과 IMPLEMENT의 워커 비용을 새 정보 없이 다시 지불하는 것입니다. 또한 실행이 끝난 뒤 그 실행이 무엇을 했는지 확인할 방법은 `protocol_state.json`을 직접 열어보는 것뿐이었습니다. `protocol run`은 시작할 때 `run_dir`만 출력하므로, 터미널 출력이 스크롤되어 사라지면 어떤 stage가 어떤 모델로 실행됐는지 확인할 경로가 없었습니다.

**결과.** 재개는 base 저장소를 여전히 건드리지 않습니다(TH-D16). worktree가 사라진 경우 조용히 다시 만들지 않고 그 이유로 `BLOCKED` 처리합니다 — 커밋되지 않은 워커 산출물은 재구성할 수 없으므로(TH-D11) "새로 만들어 이어가는 것"은 재개가 아니라 다른 실행입니다. 재개 시 `DESIGN` 출력은 `protocol_outputs/design/<agent>.md`에서 다시 읽어 `IMPLEMENT`/`REVIEW` 프롬프트에 넣습니다. 그 파일이 비어 있으면 `IMPLEMENT`로 재개할 수 없고 `DESIGN`부터 다시 하라고 거부합니다. `--selection`은 MODE A에서만 필수가 되었으므로 기존 MODE A 사용법은 그대로 동작합니다.

## TH-D21. 실행 비용은 "측정한 것"과 "워커가 보고한 것"을 구분해 집계하고, 불완전한 합계는 불완전하다고 밝힌다

**결정.** `protocol/usage.py`가 두 가지를 집계합니다.

1. **하네스가 직접 측정한 것 — 벽시계 시간.** `AgentResult.duration_sec`는 이전에도 계산됐지만 어디에도 기록되지 않고 버려졌습니다. 이제 모든 mode의 stage별 `handoffs` 항목에 `duration_sec`로 남고, `summarize_usage()`가 총합과 agent별·model별 분해를 제공합니다. 이 값은 하네스가 직접 재므로 실행된 stage에 대해 **항상 완전**합니다.

2. **워커가 스스로 보고한 것 — 토큰 수와 비용.** `extract_usage()`가 worker의 stdout 이벤트 스트림에서 카운터를 읽습니다. claude stream-json은 `usage` 블록과 최상위 `total_cost_usd`, gemini/antigravity stream-json은 `stats` 블록, codex는 `token_count`/`token_usage` 형태를 씁니다. 컨테이너 이름과 키 별칭(`input_tokens`/`inputTokens`/`prompt_tokens` 등)을 모두 받되, 마지막으로 값을 보고한 이벤트가 이깁니다 — 이 스트림들은 누적 총량을 보고하므로 종단 이벤트가 완전한 값입니다.

**두 가지 정직성 규칙.**

- **없는 것은 0이 아닙니다.** 아무 카운터도 보고하지 않은 워커는 `None`을 내놓으며, 0으로 채운 레코드를 만들지 않습니다. antigravity는 평문을 출력하고 카운터를 전혀 보고하지 않으므로, antigravity가 포함된 실행은 원리적으로 토큰 수가 완전할 수 없습니다. 음수·문자열·불리언 같은 쓸 수 없는 값도 0으로 강제하지 않고 거부합니다.
- **합계는 자신이 얼마나 완전한지 함께 말합니다.** `ProtocolUsageTotals`는 `stages_run`과 나란히 `stages_reporting_usage`를 세고 `usage_is_complete`를 노출합니다. `th protocol status`는 불완전한 경우 "실행된 N개 stage 중 M개만 반영합니다"를 명시적으로 경고합니다. 5개 stage 중 3개만 반영한 비용 총액이 전체 비용처럼 읽히는 것이 이 기능에서 가장 위험한 실패 모드이기 때문입니다.

**하지 않는 것.** 하네스는 모델 가격표를 갖지 않고 토큰을 돈으로 환산하지 않습니다. `cost_usd`는 워커 CLI가 스스로 보고한 값을 그대로 합산한 것일 뿐입니다. 가격은 공급자·플랜·시점에 따라 달라지므로, 하네스가 추정 비용을 만들어내면 그것이 곧 틀린 숫자가 됩니다. TH-D6의 "감사 추적은 실제로 일어난 사실만 기록한다"와 같은 원칙입니다. 또한 TH-D18로 실행이 거부된 stage(`spawned=False`)는 `stages_refused`로 따로 세며, 시간도 토큰도 쓰지 않았으므로 agent별 분해에서 아예 제외됩니다.

**맥락.** MODE A는 worker 최대 7회, MODE C는 stage 최대 7회를 각각 별도의 유료 모델 CLI 서브프로세스로 실행합니다. 사용자가 실제로 codex 토큰 할당량을 단순 작업에서 소진한 사례(TH-D17의 맥락)가 있었는데도, "그 실행이 얼마를 썼는가"를 하네스 안에서 답할 방법이 전혀 없었습니다. 시간은 재고 버렸고 토큰은 보지 않았으므로, 공급자 대시보드를 직접 열어보는 것이 유일한 수단이었습니다.

**결과.** `AgentResult`에 `usage: dict | None` 필드가 **추가**되었고 기본값이 있으므로 `AgentRunner`를 자체 구현한 소비자는 그대로 동작합니다. 구현 중 `protocol/state.py`의 비밀정보 마스킹이 `input_tokens`의 "token" 부분에 매칭되어 모든 토큰 수를 `[MASKED]`로 저장하던 문제를 발견해 고쳤습니다 — 이제 sensitive 키 패턴에 걸리더라도 **값이 실제 숫자면 마스킹하지 않습니다**(자격증명은 결코 맨 숫자가 아닙니다). 문자열·dict·리스트는 이전과 똑같이 마스킹되므로 비밀정보 보호는 약화되지 않았습니다.

## TH-D22. 작업자용 코드 그래프는 선택 기능이며, 하네스가 작업 디렉터리마다 한 번 빌드하고 작업 트리 밖에 저장한다

**결정.** `[context_graph] enabled = true`(또는 `TEAM_HARNESS_CONTEXT_GRAPH=1`)이면, 하네스는 워커를 띄우기 직전에 그 워커의 `cwd`에 대해 외부 도구 [graft](https://github.com/trailhq/Graft)(`npx -y @nanonets/graft`)로 **구조적 코드 그래프**를 빌드하고, 새로 시작하는 워커 프롬프트의 맨 앞에 그래프를 조회하는 명령 몇 줄(`ask`/`callers`/`skeleton`/`grep`)을 붙입니다. 구현은 `agents/context_graph.py`의 `ContextGraph.prepare_spawn()` 하나이며, 워커를 띄우는 세 경로 — `tools/agent_tools.py`의 두 `spawn_agent`(`th run`/`th repl`/SDK)와 `protocol/mode_c.py`의 `TeamHarnessAgentRunner.run_agent`(MODE A/B/C) — 가 모두 이 함수를 거칩니다. 기본값은 꺼짐입니다.

"구조적 코드 그래프"란 tree-sitter로 소스를 파싱해 얻은 심볼(함수·클래스·메서드) 정의, import, 호출 관계의 색인입니다. LLM을 호출하지 않고 API 키도 필요 없으며, 이 저장소(파일 121개) 기준으로 약 2초에 빌드됩니다. 워커는 예를 들어 `graft ... callers create_worktree <root>`를 실행해 파일 5개를 통째로 읽는 대신 호출 위치 4곳의 `파일:줄`만 받습니다.

**세 가지 규칙.**

1. **실행당 디렉터리당 한 번만 빌드합니다.** `ContextGraph`는 실행 범위 객체로, 준비한 디렉터리를 기억하고 디렉터리별 lock으로 동시 spawn(MODE A의 병렬 워커)도 한 번의 빌드로 합칩니다. 이후 워커가 파일을 고쳐도 다시 빌드하지 않습니다 — graft의 조회 명령이 매번 변경분만 증분 반영하기 때문입니다. **실패한 빌드도 기억**하므로, graft가 없거나 깨진 환경은 워커마다가 아니라 디렉터리당 한 번만 비용(최대 `build_timeout_s`)을 치릅니다.
2. **작업 트리를 건드리지 않습니다(TH-D16).** 그래프는 `graft --dir`로 작업 트리 밖(기본 `~/.team-harness/graft/<디렉터리이름>-<경로해시>`)에 저장하고, graft가 기본으로 하는 `.gitignore`/`.ignore` 쓰기는 `--no-gitignore --no-ignore`와 `GRAFT_NO_GITIGNORE=1`/`GRAFT_NO_IGNORE=1`로 끕니다. 따라서 protocol이 task 브랜치에 커밋하는 내용에 그래프 파일이 섞이지 않고, `th run`이 사용자의 실제 작업 디렉터리에 파일을 만들지도 않습니다. 저장 위치가 경로 해시로 고정되므로 같은 디렉터리의 다음 실행은 graft의 내용 해시 캐시를 재사용합니다.
3. **언제나 최선 노력(best-effort)입니다.** `npx`가 PATH에 없거나, 빌드가 실패·타임아웃되거나, `cwd`가 디렉터리가 아니면 경고 로그만 남기고 프롬프트와 환경을 그대로 둔 채 워커를 띄웁니다. 기능을 켰다는 이유로 실행이 실패하는 일은 없습니다.

**의도된 세부 선택(버그처럼 보일 수 있는 것).**

- 힌트의 모든 명령에 `--dir <그래프>`와 **루트 절대경로 인자**를 둘 다 넣습니다. 그래프가 트리 밖에 있으면 graft는 루트를 현재 디렉터리로 추정하므로, 워커가 하위 디렉터리에서 루트 인자 없이 조회하면 graft가 그 하위 디렉터리를 저장소로 보고 그래프를 통째로 다시 빌드합니다(실측: 파일 178개 재빌드). 명령이 길어 보이는 것은 이 때문입니다.
- 힌트는 프롬프트 **앞**에 붙습니다. 실행 내내 바뀌지 않는 부분을 앞에, 작업별 내용을 뒤에 두어야 공급자 프롬프트 캐시가 공통 접두부를 재사용할 수 있습니다.
- `mode="resume"`인 워커는 첫 턴에서 이미 힌트를 받았으므로 다시 붙이지 않습니다(환경 변수는 줍니다). `harness` 유형 워커는 그 자체가 조율자이므로 힌트를 받지 않고, 자신의 설정에 따라 자기 워커에 대해 같은 일을 합니다.
- 워커 환경에 `DO_NOT_TRACK=1`을 넣습니다. graft는 익명 사용 통계를 기본으로 전송합니다.
- 하네스는 AGENTS.md나 `.claude/` 같은 에이전트 설정 파일을 쓰는 `graft init`을 실행하지 않습니다. 그것은 base 작업 트리 수정이므로 사람이 저장소에서 직접 결정할 일입니다.

**맥락.** 작업자는 1회성 서브프로세스(TH-D2)라 매번 빈 컨텍스트로 시작해 grep/find와 파일 전체 읽기로 저장소를 다시 탐색합니다. MODE A는 워커를 최대 7번, MODE C는 stage를 최대 7번 띄우므로 이 탐색 비용이 실행마다 반복됩니다. graft의 공개 벤치마크(자체 측정)는 SWE-bench Verified 50건에서 토큰 23%, 툴 호출 25% 감소를 보고합니다. 효과는 저장소와 작업에 따라 다르므로 이 결정은 기능을 **켤 수 있게** 할 뿐 기본값으로 켜지 않습니다. 실제 절감은 같은 작업을 켜고/끄고 실행해 TH-D21의 사용량 집계(`th protocol status`)로 비교해야 합니다. 조율자(LLM)에게 "graft를 빌드하라"고 지시하는 방식은 택하지 않았습니다. 판단이 필요 없는 결정적 준비 작업을 LLM에 맡기면 매 턴 지시문 토큰을 쓰고, 빠뜨릴 수 있으며, 워커마다 빌드를 반복하게 됩니다(TH-D1: 조율자는 계획과 위임만 합니다).

**결과.** `Config`에 기본값이 있는 `context_graph: ContextGraphSettings` 필드가 **추가**되었고, `TeamHarnessAgentRunner.__init__`에 기본값이 있는 `context_graph` 인자가 **추가**되었습니다. 기능이 꺼져 있으면 모든 경로의 동작은 이전과 바이트 단위로 같습니다. 켜면 워커 프롬프트가 힌트만큼(경로 길이에 따라 약 250~300토큰) 길어지고, 실행 로그의 `full_prompt`에도 그대로 기록됩니다(워커가 실제로 받은 것을 기록한다는 원칙). protocol CLI는 `load_config`를 거치지 않으므로 `load_context_graph_settings()`가 대상 저장소 기준으로 config.toml 계층을 따로 읽습니다(`load_protocol_role_tables`와 같은 방식). 그래프 디렉터리는 자동으로 지우지 않습니다. `~/.team-harness/graft/`는 언제 지워도 안전하며 다음 실행이 다시 빌드합니다.

## TH-D23. Orca의 첫 대화형 진입점은 Protocol Runner를 감싸고, 실행 백엔드 교체는 분리한다

**결정.** `skills/orca-harness-protocol/SKILL.md`는 Orca IDE의 Codex·Claude·Agy
프롬프트에서 `th cord`를 받으면 현재 에이전트 세션을 Entry AI로 전환합니다. 이어지는
`A`, `B`, `C`, `상태`, `토큰`, `종료`를 인식해 기존 `th protocol` 명령으로 변환하는
대화형 진입점입니다. `th cord`는 이미 실행 중인 에이전트를 대화 맥락 안에서 전환하는
명령이므로 raw shell의 CLI subcommand로 추가하지 않습니다. 이 단계에서는 Orca가 worker
process를 직접 소유하지 않습니다. 코디네이터는 현재 Orca 작업 트리를 `--repo`로 넘기고
tmux 관찰 창이 Orca UI와 중복되지 않도록 `--no-visible`을 사용합니다. MODE 상태, Git
기준점, worker 결과, 사용량은 기존 `protocol_state.json`과 `protocol_events.jsonl`이 계속
정본입니다.

**맥락.** 자연어 명령 해석, MODE 상태 머신, worker 배치는 서로 다른 변경 축입니다. 세
가지를 한 번에 Orca 전용 구현으로 복제하면 MODE A 선택 Gate, MODE B 재개, MODE C FIX
loop와 TH-D21 사용량 집계가 기존 CLI 경로와 쉽게 달라집니다. 먼저 대화형 진입점을 기존
Runner에 연결하면 사용자가 원하는 프롬프트 UX를 바로 검증하면서 프로토콜 의미를 하나로
유지할 수 있습니다. 다음 단계의 Orca 실행 adapter는 이 저장 형식을 유지한 채
`TeamHarnessAgentRunner`에 대응하는 worker 실행 경계만 교체할 수 있습니다.

**결과.** 1단계만 설치한 환경에서도 자연어 MODE 실행, WAITING_USER 선택, 중단된 MODE C
재개, MODE B 인계, graft 활성화와 토큰 조회를 사용할 수 있습니다. worker는 기존처럼
일회성 배치 subprocess이므로 Orca의 개별 agent 창이나 Dispatch 목록에는 나타나지
않습니다. 이 제한을 스킬과 사용자 안내에 명시해, 대화형 창이 생겼다는 이유로 실행
소유권까지 Orca로 이동했다고 오해하지 않게 합니다.

## TH-D24. Jev는 선택형 보조 계층으로만 쓰고 첫 적용은 coordinator 도구 스키마 축소로 제한한다

**결정.** 선택적 `DecisionRouter`가 TypeSafe Jev의 `choice` 응답과 confidence를 받아
코디네이터의 다음 턴에 전달할 도구 프로필을 고릅니다. 기본값은 꺼짐이며, 설정한 임계값
미만의 confidence, API 오류·타임아웃, 응답 검증 실패, API key 부재는 모두 `FULL` 프로필로
복귀합니다. `th run`/SDK와 `th repl`이 같은 경로를 사용합니다. 각 판단과 도구 스키마의
전후 문자 수, 추정 절감 토큰은 `run.json.decisions`에 기록합니다. 자세한 데이터 흐름과
설정은 `design/designs/jev-decision-router.md`가 정의합니다.

**맥락.** Jev는 미리 정한 선택지에서 빠르게 고르는 모델이며 코드 생성이나 긴 계획을
대체하지 않습니다. 현재 코디네이터는 매 턴 모든 도구 JSON schema를 생성 모델에 보내므로,
다음 행동이 worker 대기처럼 좁아도 반복 입력 비용을 냅니다. 이 부분은 닫힌 선택으로 줄일 수
있고 실제 절감량도 직접 기록할 수 있습니다. 반면 worker 실패 뒤 agent를 자동 교체하면
TH-D18의 backend 비대체 결정과 protocol role 감사 계약이 바뀌며, review 생략은 MODE C의
필수 Gate를 약화합니다. 따라서 `worker_failure`, `review_escalation`, `agent_selection`을
Router의 타입으로 예약하되 이번 자동 실행 경로에서는 호출하지 않습니다.

**결과.** Jev가 정상이고 충분히 확신할 때만 coordinator 입력 도구 schema가 줄어듭니다.
Jev 요청 자체의 입력 비용과 지연이 추가되므로 `run.json.decisions`와 coordinator provider의
실제 usage를 함께 비교해야 합니다. 기능을 켜면 최근 메시지의 제한된 부분이 설정한 외부
endpoint로 전송됩니다. MODE A의 사용자 선택, MODE C의 CHECK/REVIEW, TH-D18의 agent family
고정, TH-D2의 one-shot worker 수명은 유지됩니다.

## TH-D25. 워커 기본 템플릿의 MCP·설정 상속 차단과 preamble 격리

**결정.**
워커 에이전트 서브프로세스가 부모 환경의 불필요한 MCP 서버, 외부 도구 스키마, 사용자 전역 설정을 무분별하게 상속하여 preamble 토큰을 낭비하는 것을 막기 위해, 내장 기본 템플릿(`DEFAULT_AGENT_TEMPLATES`)에 CLI별 격리 옵션을 기본 활성화합니다.
- Claude Code 워커: `--strict-mcp-config` (외부 전역/프로젝트 MCP 설정을 무시하고 격리)
- Codex 워커: `-c mcp_servers={}` (외부 MCP 서버 상속 차단)
- 이 격리 동작은 `Config.worker_isolate_mcp` (또는 `worker_strict_preamble`, 기본값: `True`) 설정을 통해 `config.toml`이나 환경 변수(`TEAM_HARNESS_WORKER_ISOLATE_MCP=false`)로 언제든 옵트아웃(비활성화)할 수 있습니다.

**맥락.**
워커 서브프로세스는 독립적인 일회성 작업(TH-D2)을 수행하지만, 기본적으로 사용자 환경(`~/.claude/`, `~/.codex/config.toml` 등)에 등록된 모든 전역 MCP 도구 정의를 그대로 시스템 프롬프트/도구 스키마로 로드합니다. 이는 워커 호출마다 수천~수만 토큰의 preamble 비용을 누적시키며, 불필요한 도구 스키마로 인해 모델 환각 및 컨텍스트 낭비를 유발합니다. 실제로 team-harness 워커는 파일 조작과 쉘 실행 등 기본 제공 도구 또는 CLI 고유 기능만 필요로 하므로, 외부 MCP 서버를 상속받지 않도록 차단하는 것이 토큰 절감과 실행 안정성 모두에 유리합니다.

**결과.**
- 워커 호출 시 불필요한 MCP 서버 도구 스키마가 주입되지 않아 워커당 첫 턴 및 후속 턴의 입력 토큰이 크게 절감됩니다.
- 기존 외부 MCP 도구가 필요한 특수 워커의 경우 `config.toml`에서 `worker_isolate_mcp = false`로 옵트아웃하거나, 해당 에이전트 블록의 `shared_flags`를 오버라이드하여 명시적으로 MCP를 활성화할 수 있습니다.
- `resolve_template`은 옵트아웃 시 자동으로 해당 격리 플래그를 제거하므로 공개 API 및 템플릿 계약(`AgentTemplate`, `Config`)의 하위 호환성은 완벽히 유지됩니다.

## TH-D26. 상시 감시 데몬과 보조 검수, 그리고 순수 관찰용 Jev 판단 레이어

**결정.**
1. **상시 감시 데몬(`th-watchd.sh`)**: 작업 등록부(`tasks.txt`)를 계속 감시하며 사건(완료, 실패, 쿼터, 중단, 멈춤) 발생 시마다 (1) 소유 작업 공간 `.claude/inbox.md`에 한 줄 기록, (2) `notify-send` 데스크톱 알림, (3) `events.log` 기록을 수행합니다. 코디네이터 깨우기용 `th-watch.sh`와 사건 표시가 상호 소모되지 않도록 마커 파일을 분리(`.th_notified.*` vs `.th_daemon.*`)하고, 사건 판정 로직은 `scripts/th-watch-lib.sh` 단일 정본 라이브러리로 공유합니다.
   DONE 후 워커가 살아 있으면 출력이 60초간 멈춘 뒤 워커 그룹만 종료하고 완료를 알리며, 분리 job이 살아 있으면 기존 인계 규칙을 유지한다.
2. **보조 검수(Verification)**: `task.md`의 `## 검수` 블록을 `verify.sh`로 추출하여 DONE 시 자동 실행하고, 공통 검사(작업 트리 내 `pyproject.toml` 변경 실패, `uv.lock` 변경 경고, 저장소 루트 새 `*.md`/`RESULTS.md`/`WORKLOG.md` 금지)를 수행하여 `VERIFIED`/`VERIFY_FAILED`를 기록하고 알림 문구에 "검수 통과/실패/없음"을 첨부합니다. **코디네이터를 깨우는 완료 판정 동작 자체는 변경하지 않습니다.**
3. **순수 관찰용 Jev 판단(`watch_cli.py`)**: 완료+검수통과(`{ACCEPT,SUSPECT,NOTIFY}`), 멈춤(`{WAIT_MORE,KILL,NOTIFY}`), 쿼터(`{LOCK_AND_WAIT,NOTIFY}`) 사건에 대해 TypeSafe Jev의 선택 결과를 `jev_decisions.log`에만 기록합니다. 이는 순수 감사/관찰용이며 알림·실행 제어에 영향을 주지 않고, 장애 시에도 감시를 방해하지 않습니다.

**맥락.**
코디네이터 세션이 LLM 폴링을 수행하지 않으면서도 알림 누락을 방지하고 작업 완료 시점의 검증 상태를 즉시 파악할 수 있는 메커니즘이 필요했습니다. 이전에는 `th-watch.sh`가 사건 1회 후 종료되어 데스크톱 알림이나 작업 공간 inbox 연동이 없었고, 워커가 DONE을 선언하더라도 실제로 테스트나 정적 검사를 통과했는지 확인하려면 코디네이터가 턴을 소모해야 했습니다. 또한 Jev의 저비용 분류 성능을 실제 워커 사건 맥락에서 안전하게 관찰하고 데이터를 축적할 필요가 있었습니다.

**결과.**
- 코디네이터는 LLM 토큰 소모 없이 상시 감시 데몬과 데스크톱 알림, inbox를 통해 완료·실패 상태와 검수 결과를 즉시 확인합니다.
- 검수 실패 시에도 완료 알림이 차단되지 않아 코디네이터가 즉시 개입할 수 있습니다(TH-D3: 정상 반환 ≠ 작업 성공 원칙과 일관성 유지).
- Jev 관찰은 `TH_JEV_WATCH=off`로 언제든 비활성화할 수 있으며, 실패 시에도 감시 프로세스는 안전하게 지속됩니다.


## TH-D27. Codex 기본 모델을 gpt-6.1-sol medium으로 통일한다

> TH-D29로 대체됨.

**결정.** 기존 gpt-5.6-terra·gpt-5.6-sol 라우팅과 기본값을 모두 gpt-6.1-sol
medium으로 대체한다. 일반 코드, 중요 로직 설계·구현, A/B/C의 Codex 역할,
`th run`/`th repl` 조율자 기본 모델이 해당한다. 고난도 또는 medium 실패 때만
high를 선택한다. Claude `th cord` 코디네이터의 Opus 5.5와 단순·대량·비코드용
agy Gemini 3.8 Flash (High), 기존 Claude/agy protocol 역할은 유지한다.

**맥락.** 사용자는 토큰 소모가 동등하다고 판단하여 기존 TH-D17의 terra 기본값을
대체하기로 최종 결정했다. 이는 벤치마크로 측정한 결론이 아닌 사용자 판단이다.
2026-10-14 codex-cli 0.162.1의 medium/high 호출 성공은 사용자가 확인했다.
로컬 models_cache.json의 기본 reasoning은 low이므로 템플릿의 reasoning_effort를
medium으로 설정해 실제 CLI argv에 전달한다(`agents/template.py`, `agents/registry.py`).
조율자 effort 설정 경로는 없으므로 두 coordinator client가 이 기본 모델 요청에만
medium을 전달한다. 역할 해석은 `protocol/config.py`, 모델 생략 launch는
`scripts/th-launch.sh`에서 같은 기본값을 사용한다.

**결과.** 설정 키·함수명·명시적 모델/effort 오버라이드 우선순위는 유지하지만,
모델을 생략한 소비자는 모델과 effort가 바뀐다. legacy 모델의 context lookup은
명시적 요청 호환성을 위해 유지한다. 새 모델 context는 로컬 캐시의 context_window
500,000과 effective_context_window_percent 95에 근거하며 Codex 유효 한도는
475,000이다. max_context_window 872,000은 기본 창으로 사용하지 않는다. 출력 한도는
캐시에 없어 기존 unknown-model 처리를 따른다. Codex 계정 쿼터 잠금 시 코디네이터가
Claude/agy로 대체하는 규칙과 사용자 지정 모델 우선 규칙은 유지한다. TH-D18의
protocol backend 자동 교체 금지는 바꾸지 않는다.

## TH-D29. Codex 워커는 등급제로 선택하고 기본값은 Terra medium으로 한다

**결정.** Codex 워커의 기본 등급은 `gpt-5.6-terra`/medium(일반 코딩·구현)이다. 복잡한 구현·디버깅은 Terra/high, 핵심 로직·실험 분석은 `gpt-6.1-sol`/medium, 어려운 오류·중요 설계는 Sol/high를 쓴다. 하위 등급이 실패했거나 용도가 명확할 때만 기본→중간→고난도→최고난도 순으로 올린다. agy(Gemini 3.8 Flash (High), effort 인자 없음)는 단순 반복·대량·비코드 작업만 맡는다. 명시적 사용자 모델과 Codex 쿼터 잠금 시 대체 규칙은 유지한다.

**맥락.** Sol 6.1은 Codex 5시간 쿼터를 크게 소모한다. TH-D27의 "항상 Sol" 기본값은 일반 구현까지 고비용 모델로 고정해, 난이도에 맞춘 비용 통제를 막았다.

**결과.** `scripts/th-launch.sh`, Codex agent template, Protocol 역할 기본값은 Terra/medium으로 맞춘다. 명시적 `--set-role`·환경변수·TOML 오버라이드는 그대로 우선하며, Terra와 Sol의 context registry도 유지한다. coordinator LLM 기본값은 이 결정의 대상이 아니므로 바꾸지 않는다. 모델을 생략한 워커 소비자는 실행 모델이 바뀌지만 설정 스키마와 명시적 호출 계약은 호환된다. TH-D27을 대체한다.

**개정(2026-10-27).** 기본 Terra 모델을 gpt-6.1-terra로 교체. 등급 구조·effort는 동일, gpt-5.6-terra 명시는 계속 허용.

## TH-D28. Worker digest의 판정은 스크립트가 보존하고 LLM은 사건별 요약만 쓴다

**결정.** `scripts/th-watch-lib.sh`의 기존 사건 감지를 확장하고 `th-watchd.sh`에서 `th-digest.sh`를 백그라운드 요청한다. `worker_digest.py::verify`가 상태·산출물·수치·기존 verify.sh·프로젝트 hook을 PASS/WARN/FAIL/SKIP으로 판정하고 최악 항목을 전체 판정으로 저장한다. LLM은 읽기 전용 격리 아래 한 번 요약하며 제목과 검수 원문을 수정할 수 없다. 쿼터 잠금·실패·최대 10분 시간 초과 시 검수만 기록한다. 새 감시 데몬이나 감시용 LLM은 만들지 않는다.

**맥락.** 코디네이터가 모든 워커 로그와 보고서를 직접 읽으면 비용이 늘고 주장한 수치를 사실로 오인할 수 있다. 예를 들어 보고서의 0.812가 results.json에 없으면 스크립트가 WARN을 기록하고 LLM이 이를 누락해도 동일한 WARN 줄이 workers.md에 남는다. 프로젝트별 데이터 규칙은 verify_hooks.py에서 검사하며 하네스에 하드코딩하지 않는다. 상세 메커니즘은 [worker digest 설계](designs/worker_digest.md)에 둔다.

**결과.** 기본 agy 요약은 사건마다 한 번이며 flock으로 동시 한 개만 실행한다. 코디네이터는 workers.md를 보고 FAIL/WARN이나 이상이 있을 때만 원본을 연다. TH-D26의 inbox·알림·깨우기는 유지하되 데몬의 검수는 비동기로 완료되어 최초 알림에서 `대기`일 수 있다. ths는 새 검수 결과가 있는 작업을 VERIFIED/VERIFY_FAILED로 표시한다. TH-D2/TH-D3의 세션·정상 반환 계약과 SDK/Protocol API는 유지한다.

## TH-D30. Claude는 기본 코디네이터 전용으로 두고 Claude 워커는 사용자 명령 때만 실행한다

**결정.** Claude는 기본적으로 코디네이터만 수행한다. Protocol 역할 기본값, 코디네이터의 자동 워커 선택, Codex 쿼터 잠금 fallback, 조사 병렬 구성 어디에서도 Claude 워커를 스스로 고르지 않는다. MODE C 설계 기본 역할은 Codex `gpt-5.6-terra`/high로 둔다. 사용자가 Claude 워커를 명시적으로 요청한 경우에만 `claude-sonnet-5`를 기본 모델로 실행하고, 사용자가 다른 모델을 지정하면 그 모델을 보존한다. `scripts/th-launch.sh`는 이 명시 요청을 코디네이터가 전달한 `TH_USER_REQUESTED_CLAUDE=1`로 확인하며, 없으면 exit 4로 실행 전 거부한다. Codex 쿼터 잠금 시 대체는 agy만 허용하고 코드 작업 결과는 반드시 검증한다. 코디네이터는 지시서 작성·결과 검증·보고만 하고 문서 작성·수정, 병합, 커밋, push를 포함한 실제 작업은 Codex 워커에 일임한다.

**맥락.** Claude를 편리한 일반 워커 또는 fallback으로 남겨 두면 사용자가 Claude 작업을 요청하지 않은 경우에도 비용·역할 경계가 흐려지고, 조사 병렬 구성에서 의도치 않게 기본 참가자가 될 수 있다. 기존 TH-D29의 Codex 등급표는 일반 구현의 Terra/medium을 유지하지만 설계·검수 판단에는 Terra/high가 적합하다. 명시적 `--set-role`, 환경 변수, TOML의 Claude 설정은 기존 소비자 설정 계약이므로 제거하지 않고, 실제 launcher에서 사용자 명시 신호를 요구해 자동 경로와 구분한다.

**결과.** 명시적 Claude role/model override의 우선순위와 Claude CLI 템플릿은 호환되지만, 그 역할을 실행하려면 사용자 요청 표지가 필요하다. Claude를 자동 허용하던 전역 `allowed_agents` 기본값은 Codex·agy만으로 제한한다. coordinator prompt, 설정 템플릿, 운영 문서와 설치 스킬은 같은 정책을 안내한다. 이 변경은 worker 선택·실행 계약의 변경이므로 소비자는 자동 Claude fallback이 더 이상 발생하지 않는 것을 전제로 해야 한다.

## TH-D31. `ths` 기본 조회를 짧게 하고 프롬프트 에코의 쿼터 오탐을 막는다

**2026-11-06 변경.** 기본 및 watch 조회의 주의와 24시간 내 완료는 각각 최신 5건만 표시하며 전체 건수를 별도로 출력한다. 같은 시각은 작업 경로 순으로 결정한다. th-launch가 호출 조상에서 식별한 코디네이터 프로세스의 PID, Linux 시작 시각과 부팅 ID, 세션 키, 명시된 모델 인자를 기록한다. ths는 세 값이 일치하고 좀비가 아닌 프로세스만 생존으로 판단하며 waiter는 생존 근거로 쓰지 않는다. 모델 인자가 없으면 미확인이다. 메타데이터가 없거나 죽은 코디네이터의 실행 작업은 별도 미확인으로 보이며 다른 세션에 귀속하지 않는다.

**2026-11-06 추가 변경.** `ths`는 등록 워커가 없어도 `/proc`에서 세션이 확인되는 살아 있는 CLI 코디네이터를 먼저 찾아 빈 헤더를 표시한다. 워커 역할과 중첩 CLI는 제외하고 PID·시작 틱·부팅 ID를 검증한다. 동일 pane은 하나로 표시하며 중복 신원이면 옛 작업을 귀속하지 않는다. 코디네이터 기록이 없는 기존 작업은 `.th_session`과 실제 `ORCA_PANE_KEY`가 정확히 같고 코디네이터 시작이 세션 파일 기록 이전인 경우에만 복원한다. 신원 기록이 있으나 죽었거나 PID가 재사용된 경우 복원하지 않는다. 모델은 실제 CLI 인자 또는 기존 검증된 런타임 기록만 사용한다. 시작 시각 또는 소유가 불확실하면 미확인이다. 외부 앱과 watcher는 생존 근거가 아니다.

| 경로 | 적용 지점 및 검증 |
|---|---|
| th-launch (사람이 수동 호출 포함) | `scripts/th-coordinator.py`가 호출 조상을 기록; 조상 CLI를 찾지 못하면 미확인. `test_status_coordinator_groups.py` |
| ths 기본 및 -w | 공통 identity 프로세스 검색과 보수적 기존 세션 복원; `test_status_coordinator_groups.py` |
| th-watchd/th-watch | 기존 등록/감시 유지, 코디네이터 기록을 생성하지 않음 |
| th run/repl, SDK, protocol A/B/C | 공통 워커 할당 디렉터리에 프로세스 식별 및 실제 설정 모델을 기록한다. 별도 관찰 등록부에 워커를 등록한다. `test_sdk_assignment_records_coordinator_identity` |

수동 CLI 워커를 th-launch 없이 실행하는 경우 기존 tasks 등록과 PID 추적으로 상태를 볼 수 있으나 소유 코디네이터는 미확인이다. 외부 세션 API나 워커 모델로 소유 모델을 추정하지 않는다. SDK와 protocol 워커는 관찰 등록부를 통해 표시한다. 사건 정렬은 해당 마커 시각을 우선하고 STATUS만 있는 경우 STATUS 시각을 쓴다. 쿼터는 감지된 로그의 마지막 수정 시각으로 근사한다.

**결정.** `scripts/th-status.sh`의 기본 조회는 실행 중 작업과 최근 24시간 안의
실패·검수 실패만 최대 10줄로 표시하고, 전체 표는 명시적 `-a`에서만 보인다. `-w`는
별도 터미널 패널을 위한 반복 화면 갱신이다. 기본·전체 조회 끝에는 표를 에이전트가
재출력하거나 요약하지 말라는 안내를 붙인다. `th-watch-lib.sh::quota_error_line`은
실제 CLI 오류 형식만 잠금 원인으로 인식하고 worker prompt/suffix와 마크다운 지시문에
에코된 한도 문구는 무시한다. 쿼터 사건은 비종단 사건이므로 이후의 DONE/FAILED 감시는
계속한다.

**맥락.** 사용자는 이미 Orca 터미널에서 `ths` 표를 볼 수 있는데, 대화창 `! ths`의
긴 표가 모델 맥락으로 다시 들어가 매 턴 토큰을 늘렸다. 또한 worker가 받은 지시문 속
`usage limit reached`, `rate limit exceeded`, `FAILED` 같은 표현이 `codex.log`에
에코되어 실제 한도 오류 없이 `quota_lock.codex`를 만들었다.

**결과.** 상태 확인의 정상 경로는 한 줄 요약 또는 매우 짧은 목록이며, 코디네이터는
이상이 없으면 `확인했습니다.`만 응답한다. 기존 전체 표 형식과 인자 호환성은 `-a`로
유지한다. 실제 `ERROR: ... usage limit reached`, `stream error: ... rate limit
exceeded`, `RESOURCE_EXHAUSTED` 등은 여전히 전역 잠금과 알림을 만든다. 완료/실패
소비자 계약(TH-D3)은 바뀌지 않는다.

## TH-D34. 워커 역할을 코디네이터 일지와 프로젝트 지시문에서 격리한다

**결정.** `th-launch`와 공통 Python spawner가 만드는 모든 worker에는 `TH_ROLE=worker`를
명시한다. 글로벌 일지 규칙은 이 환경과 th-launch/th protocol worker에서 완전히 무시하도록
하며 `.claude/` 아래를 읽거나 쓰지 않는다. Codex worker 명령은
`-c project_doc_max_bytes=0`으로 프로젝트 `AGENTS.md` 자동 로드를 끄고, worker prompt 앞에
`--`를 넣어 YAML front matter가 CLI 옵션으로 해석되지 않게 한다. agy는 prompt가
`--print=<value>`에 포함되므로 별도 종료 토큰이 필요 없다.

**맥락.** 코디네이터용 전역 일지 블록과 큰 프로젝트 `AGENTS.md`가 one-shot worker에도
재전송되어 작업 하나당 수십만 토큰을 소비했고, 실제 s1 실행은 178,735 토큰을 사용했다.
역할 경계 없이 global hook까지 실행되면 worker가 코디네이터 상태를 읽고 쓰는 부작용도 생긴다.

**결과.** 일지 설치기는 기존 marker block을 최신 템플릿으로 교체하되 그 밖의 사용자 지시를
보존하고, Claude SessionStart hook은 worker에서 no-op 한다. 전역 규칙은 coordinator에게만
계속 적용된다. Protocol, SDK, shell launcher가 같은 환경 변수를 설정하므로 일부 실행 경로만
수정한 채 재실행하지 않는다. `project_doc_max_bytes=0`이 전역 `~/.codex/AGENTS.md`까지
차단하는지는 격리된 실측 결과로 기록하며, 전역 규칙 자체는 `TH_ROLE` 분기로 안전하게 남는다.


## TH-D33. 이미지 모델 입력은 사용자 명시 요청이 있는 현재 턴으로 제한한다

**2026-11-06 변경 — 맥락.** Bash 명령에 실행어와 이미지 확장자가 함께 있다는 이유만으로 실제 읽기가 아닌 명령도 차단됐다.

**결정.** 이미지 바이트 읽기 명령과 인라인 코드의 읽기를 판정하고 출력 경로 및 스크립트 작성은 허용한다.

**결과와 한계.** 불필요한 차단을 줄이지만 `python3 script.py`가 스크립트 안에서 이미지를 출력하는 경우와 `xargs base64`는 막지 못한다.

**결정.** 이미지 파일(`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.bmp`, `.tif`,
`.tiff`)은 코디네이터와 모든 worker에서 기본 차단한다. Claude Code에는 전역
`~/.claude/settings.json`의 `UserPromptSubmit`·`PreToolUse(Read/Bash)`·`Stop` 훅을
설치한다. 사용자의 메시지를 휴리스틱으로 검사해 명시 요청이면 세션별 허락 파일을 만들고,
경로가 있으면 그 경로만, 없으면 아직 읽지 않은 이미지 최대 다섯 장만 한 턴에 허용한다.
`Stop`은 허락을 삭제한다. 읽은 경로는 별도 세션 상태에 남겨 압축·resume 뒤에는 새 명시
요청 없이는 다시 통과하지 못하게 한다. `scripts/th-launch.sh`와 공통
`agents/spawner.py`는 기본 `TH_ALLOW_IMAGES=0`을 명시해 Codex·agy·Claude worker가 부모
환경의 허락을 우연히 상속하지 못하게 하며, 코디네이터가 현재 사용자 요청을 확인한 경우에만
per-spawn `TH_ALLOW_IMAGES=1`을 전달할 수 있다. `th run`/`th repl` 및 protocol MODE
A/B/C는 모두 이 공통 spawner를 지나므로 같은 기본값을 받는다.

**맥락.** 이미지 한 장은 약 1천 토큰으로 대화 맥락에 남고, 이후 모든 호출에 다시 실릴 수
있다. 2026-10-14에는 누적 이미지 때문에 토큰 예산이 소진됐다. Claude는 hooks가 실제
`Read`/일부 바이트 읽기 Bash 호출을 막을 수 있지만, 확인한 Codex CLI와 agy CLI 도움말에는
`view_image` 또는 동등한 이미지 도구만 끄는 검증된 옵션이 없었다. 따라서 그 두 CLI에는
환경 기본값과 worker 규칙을 함께 적용한다. 메시지에서 "이미지/사진/스크린샷"과
"읽어/봐/확인" 같은 표현을 찾는 것은 자연어 허락을 기계적으로 전달하기 위한 휴리스틱이며,
모든 언어 표현을 완전하게 판별한다고 주장하지 않는다.

**결과.** 이미지가 필요하지 않은 작업은 이미지 바이트를 모델에 넣지 않고 CSV·통계·텍스트
메타데이터로 판단한다. 허락 없는 worker는 `FAILED`에 이유를 기록해 코디네이터에 넘긴다.
글로벌 Claude 설정은 설치 스크립트가 기존 hooks를 보존하고 중복 없이 합치며,
`settings.json.bak_20261015d`를 한 번 만든다. Codex·agy의 CLI 자체 강제 차단 한계는
worker 규칙으로 보완하며, 향후 해당 CLI가 공식 tool-disable 옵션을 제공하면 그 옵션을
추가할 수 있다.


## TH-D32. 워커는 현재 입력 맥락에 따라 문서로 인계하고, 짧은 동일 작업만 세션을 재개한다

**개정(2026-12-15, Codex 압축).** Codex 워커는 같은 세션을 유지하면서 작업 상한(cap, 기본 60k)에서 자동 압축을 우선 적용하고 도구 출력 크기를 제한한다. watchd는 압축이 발동하지 않았거나 압축 후에도 문맥이 상한의 1.5배(기본 90k)를 넘으면 단계 경계에서 롤오버하고, 2배(기본 120k)를 넘으면 압축 여부와 관계없이 안전한 시점에 강제 롤오버한 뒤 기존 재탐색·분할 규칙을 적용한다(순서: cap 압축 → 1.5배 롤오버 → 2배 강제 롤오버 → 분할). 압축 직후의 재탐색 판정은 한 번 보류한다. 기존 실행 중 세션은 새 설정이 적용될 때까지 기다린다.

실행 중 Codex 텍스트 헤더에서 실제 세션 ID를 확인하고 작업별 예산으로 판정하며 측정 불가 이유를 감시 이벤트에 기록한다.

**맥락.** 2026-10-15 실측에서 최대 세션은 호출 75회 × 평균 맥락 약 102k로
입력 약 7.7M, 출력 56k를 사용했고 맥락은 시작 26k에서 끝 144k까지 커졌다.
이 수치는 사용자 제공 실측이며 이번 설계 작업에서 로그를 재측정하지 않았다.
누적 입력 비용을 줄이되 짧은 수정 때 문서를 다시 읽는 비용도 피해야 한다.
주요 셸 실행뿐 아니라 run/repl과 protocol에도 같은 기준이 필요하다.

**결정.** 워커는 작업서의 `context_budget`(기본 60000 soft cap, 큰 단위 120000 등;
생략 시 `soft_cap_tokens`)까지 사용하고 초과 시 임의 중단 없이 진행 단계 경계(WORKLOG 갱신 직후)에서
단계마다 갱신하는 WORKLOG.md로 새 워커에게 넘긴다. 직전 워커가 진척 없이 상한에 걸렸으면
같은 상한으로 재시작하지 않고 작업을 더 쪼개라는 사건을 코디네이터에 낸다.
후속 세션 resume은 같은 작업 키, 작업서의 `follow_up: short`, 현재 맥락 ≤90k를 모두 만족할 때만 허용한다.
대기 세션은 프로세스 없이 작업 키별 최근 2개, parked 후 24시간까지 보관한다.
공유 Python 판정·등록부와 `th worker-ctx` CLI를 세 실행 경로가 함께 사용한다.
Codex resume은 지원하지 않는 `-C` 대신 작업 디렉터리에서 실행한다.
재시작은 최초 정책 우회 설정을 복원하고 기존 워커 종료 전에 정책을 검사한다. 재시도 상한 우회는 복원하지 않는다.
TH-D2/4대로 워커가 경계에서 판정하고 종료하며 하네스는 실행 중 stdin에 지시하지 않는다.
기존 WORKLOG 60줄 규칙을 확장하고, 실험 맥락은 실험별 EXPERIMENT.md에 모은다.
긴 job을 분리한 워커는 대기하지 않고 인계·종료하며 완료 후 새 워커가 결과를 분석한다.
상세 정책·상태·실패·구현 분할은 [공식 설계](designs/worker_context_rollover.md)를 따른다.

**결과.** 현재 맥락과 누적 비용을 분리하고 Codex/Claude의 검증 가능한 입력값만 사용한다.
감시기는 Codex rollout의 `last_token_usage.input_tokens`(현재 입력 맥락)만 상한과 비교해
`context_exit_requested.json`을 한 번 기록하며, 누적 "tokens used"는 비용 보고로만 남긴다.
인계는 같은 키의 미완료 parked/active 세션 또는 그 요청에서만 만들고, DONE/FAILED의 남은
WORKLOG·다른 키 문서는 새 작업에 주입하지 않는다. EXPERIMENT 인계는 80줄로 제한한다.
Agy는 토큰 정보가 없어 초기 자동 롤오버에서 제외한다. 기존 stage handoffs·비용 집계·
manifest·정상 반환 의미를 보존하고 별도 context 상태를 추가한다. TH-D16에 따라 base의
WIP 커밋 없이 인계한다. TH-D28 digest와 ths에 한 줄만 더하며 새 감시 LLM은 만들지 않는다.
구현은 2단계(측정·판정·등록부·CLI), 3단계(세 경로 연결·문서)로 나누고 일부 경로만
바꿔 재실행하지 않는다. 이 커밋은 설계만 추가하며 실행 동작이나 설정은 변경하지 않는다.

**개정(2026-10-29).** 제공된 실측에서 기본 상한 60,000을 넘긴 세 세션의 입력은
96,783, 113,090, 64,761 토큰이었고 롤오버는 없었다. 실행 중 감시는 등록된 임시
세션 ID로 측정할 수 있고, 상한 초과 시 요청 파일만 기록하므로 워커가 응답하지 않으면
재실행되지 않는다. 세션별 실제 ID와 감시기 실행 여부는 실측 자료만으로 확인되지 않았다.
감시는 캡처 로그의 실제 세션 ID로 등록부를 갱신하고 측정한다. 단계 경계에서 감시기가
강제 종료하고 요약을 이어받아 재실행하는 정책은 watchd, run/repl, protocol 경로에 구현됨.

| 경로 | 붙는 지점 |
| --- | --- |
| watchd | 작업 경계 감시 및 worker_relaunch |
| run/repl | agent_tools의 manager 대기 및 자동 계속 재호출 |
| protocol mode A/B/C | mode_c 공통 러너 대기 및 재호출 |

**개정(2026-12-15, 사용자 지시).** 세션 상한만으로는 작업 비용이 통제되지 않았다. 한 작업(doc-explore)이 세션 6개에서 입력 약 2,000만 토큰을 썼고, 롤오버로 새로 뜬 세션마다 같은 1,960줄 모듈을 다시 읽어 직전 세션과 겹친 줄이 34%→75%로 늘었다. 세 번째 롤오버 뒤의 분할 요청은 알림뿐이라 워커가 상한 없이 계속 돌아 한 세션이 770만을 썼고(위 10-15 사례와 같은 수치), 그 옆에 후속 워커가 떠 같은 worktree를 동시에 고쳤다. 사용자 판단: 세션 단위 상한과 논리적 작업 단위 상한을 구분하고, 분할해도 최초 작업의 누적 사용량을 이어받는다. 원인 고리는 "결함 → 강제 로직 추가 → 코드 증가 → 워커가 읽을 코드 증가 → 상한 도달 → 롤오버 → 재탐색 → 과소비 → 사용량 한도 → 미완료"다.
- 분할 필요는 워커를 실제로 멈춘다: watchd는 워커를 끝내고 FAILED에 이유를 남기며(`watch_inspect.stop_for_split`), run/repl·protocol은 같은 판정에서 워커를 죽이고 분할 분류를 남긴다(`rollover_paths.wait_with_rollover`).
- 작업 예산: 단계 경계마다 Codex rollout의 누적 입력(`total_token_usage.input_tokens`, 캐시 포함)을 `rollover_state.json`에 쌓는다. 롤오버·자동 계속·수동 재실행으로 세션이 바뀌어도 이어진다. `task.md`의 `parent_task`로 나눈 작업은 부모(재귀 5단계)의 사용량을 이어받는다. 합이 `task_budget`(기본 6,000,000, `TH_TASK_BUDGET_TOKENS`)을 넘으면 분할로 멈춘다. 위 결정의 "누적은 비용 보고로만"을 이 범위에서 바꾼다.
- 경계 보강(같은 날 실측): 조사 워커 3개가 WORKLOG를 끝에만 써서 13분 동안 경계가 없었고 문맥이 상한 6만의 3배(17만~21만)까지 자라 세션당 입력 430만~590만을 썼다. STATUS의 `END step=` 줄도 경계로 보고, 문맥이 상한의 2배를 넘으면 경계가 없어도 지금을 경계로 삼는다. 단 진행 중 단계가 `replay=never`면 기다린다(`task_budget.status_boundary`).
- 인계: 롤오버 때 이전 세션이 읽은 파일 범위와 큰 출력 목록을 `HANDOFF_READS.md`로 남기고 th-launch가 재실행 지시문에 붙인다.
- 재탐색 감지와 유연한 상한: 롤오버 뒤 세션이 직전 세션과 같은 줄을 50% 이상 다시 읽고 상한에 닿으면, 첫 번째는 롤오버하지 않고 그 작업의 상한을 1.5배(최대 150,000)로 한 번 넓혀 이어 가게 하고, 두 번째는 분할로 멈춘다. 줄은 `sed -n a,bp`·`head` 같은 범위 읽기만 센다(통째로 읽은 작은 로그가 비율을 덮기 때문).
- 큰 로그: `th-log-summary.sh`로 결과 줄·개수·끝부분만 본다. 워커 공통 지시(`worker_suffix.md`)에 규칙을 넣었다. 직접 읽는 것을 막는 검사는 없고 인계문에 큰 출력을 표시한다.
- 알려진 한계: Codex 워커만 측정한다(agy·Claude 워커는 rollout 없음). 기본 작업 예산 600만은 12-15 실측(작업당 140만~2,000만)에서 정한 값이며 조정 대상이다. 변수·스크립트 안에서 읽은 파일은 세지 못한다. 거대 모듈 분리(`doc_triggers.py` 등)는 후속 검토.

| 경로 | 붙는 지점 |
| --- | --- |
| watchd | `watch_inspect.py` 경계 판정(작업 예산·재탐색·분할 종료), `th-launch.sh` 인계문 |
| run/repl, protocol | `rollover_paths.wait_with_rollover` 분할 시 종료(작업 예산·재탐색은 미연결) |
| th 밖 직접 실행 | 없음 — 감시 대상 워커가 아님 |

## TH-D35. STATUS 단계 기록과 replay 정책으로 재시작을 요약한다

**결정.** STATUS에 `START step=… replay=safe|never|inspect`와 `END step=… rc=… out=…`를
append-only로 기록하고, relaunch 때 완료·실패·열린 단계를 결정적으로 요약한다.

**이유.** FAILED 없이 죽은 작업과 재시도로 인한 토큰·GPU 중복 소비를 구분한다.

**하지 않는 것.** 세션 복원, 자동 재실행, 별도 장부 파일은 추가하지 않는다.

**출처.** vercel-labs/durable-harness의 intent/outcome·replay 아이디어만 참고했고 코드는 복사하지 않았다.

## TH-D36. safe 단계의 사망만 제한적으로 자동 재시도한다

**결정.** 같은 작업 폴더는 첫 실행 뒤 재시도 최대 2회(기본 총 3회)로 제한한다. 데몬은
워커·job이 모두 죽고 DONE/FAILED가 없으며 열린 단계가 `replay=safe`인 경우만, 쿼터 잠금·상한·
10분 재시도 간격을 모두 확인해 같은 worker/model/effort로 자동 재시도한다.

**이유.** 사용자 요구에 맞춰 토큰·GPU의 무의미한 반복 소비를 막고, STATUS의 재실행 안전성 표기를
실제 좁은 정책으로 연결한다.

**하지 않는 것.** FAILED, `never`/`inspect`, 단계 기록 없음은 자동 재시도하지 않으며, 모델·추론
노력을 올리거나 다른 모델로 바꾸지 않는다.

## TH-D37. 분리 job 인계 대기를 거르고, 인계 없는 워커 중단만 알린다

**결정.** `job_completed`는 inbox 대신 events.log에만 기록한다. worker와 job이 모두 죽고
DONE/FAILED가 없으면 pid별 마커로 `TH_HANDOFF_STALL_MIN`(기본 5분)을 기다린 뒤에만
`워커 중단(인계 없음)`을 한 번 알리며 STATUS 마지막 줄과 열린 단계를 포함한다. 분리 실행은
단일 `setsid nohup` runner가 train→evaluate→plots→report→DONE/FAILED를 끝까지 기록한다.

**이유.** 2026-10-23 robot_vision3_autolabel에서 정상 인계와 실제 종료가 같은 알림으로 네 번
반복되어 코디네이터 토큰을 소비하고 실제 중단은 19분 늦었다.

**하지 않는 것.** LLM 폴링이나 기존 DONE/FAILED·쿼터·프로세스 소실·10분 멈춤 알림을 제거하지
않는다. TH-D36 safe 단계 자동 재시도는 인계 없음 통지보다 먼저 유지한다.

## TH-D38. 분리 작업은 자신의 PID를 기록하고 생존을 다각도로 확인한다

분리 작업 프로세스가 자신의 PID를 job.pid에 기록한다. 생존은 PID, 환경 태그, 세션 리더 추정 순으로 판정한다.
개정: 워커는 상속된 job 태그를 제거하며 태그 프로세스의 워커 출력 폴더가 다르면 생존으로 세지 않는다.


## TH-D39. 기능은 모든 실행 경로에서 동작해야 한다

**결정.** AGENTS.md 규칙 4에 따라 th run/repl, th-launch(Orca), protocol MODE A/B/C,
th-watchd/th-watch/ths, SDK TeamHarness.run을 적용 경로 표(경로·붙는 지점·테스트)로 검토한다.
TH-D32처럼 공통 판정 함수 하나를 경로별로 연결하며 한 경로만 변경하면 미완료다.
기존 기능의 제한된 적용 범위는 설계에 명시한다.

**맥락.** Jev 라우터가 내장 조율자에만 있어 일상적인 Orca + th-launch 흐름에는 적용되지 않았다.
watchd 관찰은 시스템 Python import 실패를 숨겨 실제 로그가 없었다.

**결과.** 설계와 검수에서 모든 실행 경로를 확인하며 경로별 구현이 서로 어긋나지 않게 한다.


## TH-D40. Jev 판단을 모든 실행 경로에 권고 전용으로 적용한다

**결정.** TH-D24 범위를 확장하여 공통 advisor가 Codex 등급과 실패 원인을 권고한다.
th-launch, run/repl/SDK의 두 spawn 바인딩, protocol MODE A/B/C 공통 역할 실행기,
watchd 실패 사건에 연결한다. 모델·effort·재시도·Gate는 바꾸지 않는다.
watchd/th-watch/ths는 공통 감시와 추가 컬럼을 통해 같은 권고를 관찰한다.
설정·secrets·Jev backend를 재사용하고 1.5초 기본 제한 및 실패 시 None을 지킨다.
TEAM_HARNESS_JEV=0은 호출과 disabled 기록을 모두 생략한다.
경로별 붙는 지점과 검수는 [설계](designs/jev-all-paths.md)에 정의한다.

**맥락.** TH-D39의 Jev 사례를 해소하려면 내장 조율자 밖의 일상 실행 경로도 필요하다.
셸은 저장소 Python 헬퍼를 사용하고 기존 watch_cli의 숨겨진 import 실패도 진단한다.

**결과.** JSON 감사 로그와 run.json decisions, 셸 권고 및 inbox 끝 컬럼으로 근거가 남는다.
외부 TypeSafe 전송은 사용자 승인되었다. 1~2주 기록 후 인간 판단과의 일치율을 보고하고
자동 적용 여부를 별도 결정한다. 기존 도구 선택 라우터와 실행 계약은 유지한다.

## TH-D41. inbox 사건을 작업을 띄운 코디네이터 세션으로 라우팅한다

**결정.** watchd는 기존 inbox 줄을 유지하면서 오프셋별 대상 세션을 사이드카에 기록한다.
세션별 커서와 waiter 등록으로 대상 세션의 읽음 여부를 판정하고, 대상 waiter 부재는 즉시 알린다.
Codex 코디네이터는 백그라운드 waiter 대신 사용자 요청 시 읽기 전용 peek를 사용한다.
세션 없는 기존 작업은 전체 대상이며 공유 커서는 키 없는 세션에 남긴다.

**맥락.** 9dab2b1의 공유 커서 설계는 여러 waiter 중 하나가 사건을 소비한다. 동일 inbox를 쓰는
Claude와 Codex가 함께 실행될 때 Codex waiter가 Claude가 띄운 작업의 실패를 소비하고 깨우지 못해
2026-10-27 사건 대응이 27분 지연되었다.

**결과.** 작업을 띄운 세션이 사건을 받는다. watchd에 등록하지 않는 th run 및 protocol 경로는
기존 run 상태로 진행·완료를 확인한다. 상세 계약과 적용 경로는 `design/designs/inbox-session-routing.md`에 둔다.


2026-12-09 보완(robot3 실측: 11-25 이후 워커 실행 70회 중 51회가 대기 없이 실행): th-launch가 이미 출력하는 "코디네이터 inbox 대기 없음" 경고를 Claude·Codex PostToolUse hook이 도구 출력에서 찾으면 `decision: block`으로 되돌려 `cd <작업공간> && th-inbox-wait.sh`를 백그라운드로 실행하게 한다. 대기 판정은 th-launch의 기존 판정을 그대로 쓴다. 알려진 한계: 경고는 Codex 세션과 agy에서는 내지 않으며, 공백이 든 작업공간 경로는 첫 공백까지만 안내한다. 코디네이터가 안내를 무시하면 다음 실행 때 다시 안내할 뿐 막지는 않는다.

## TH-D42 — Destructive-command guard and worker failure rule

A Claude Code PreToolUse Bash hook guards destructive coordinator commands, while workers bypass it. It fails open on errors and records detections in the watch directory. Registration and testing in Claude settings are performed separately by the coordinator. Worker instructions distinguish correctable mechanical errors and known fixes from genuine failure conditions, and require conservative decisions.

2026-11-06: ask 제거, 창 없는 명령 단위 승인. **맥락:** 승인 창이 작업을 지연하고 긴 명령을 가렸다. **결정:** 위험 명령은 거부하고 사용자가 이번 대화에서 승인한 내용은 명령 첫 `TH_GUARD_APPROVED` 대입과 로그에 기록한다. **결과:** 창 없이 재실행할 수 있지만 이 기록은 사용자 승인을 강제하지 않으며 모델이 접두를 스스로 붙일 수 있다.

2026-10-29 revision: Worker context grew from 19,000 to 65,000–113,000 tokens, with 65–77% of the increase from tool output; one call returned 32,000 characters and one file was reread seven times. Of 98 robot3 failures, 51 were INCOMPLETE self-stops; three on October 29 followed guard denials that could have been retried with smaller commands. Limit reads and output, remove self-stop exits, and retry guard denials using a different approach before reporting repeated denial.

The coordinator-zone denial directs workers to proceed without the blocked path and report FAILED only after another approach is also blocked.

| Execution path | Application | Reason |
| --- | --- | --- |
| Claude Code coordinator | `scripts/hooks/th-guard-destructive.py` PreToolUse hook (manual registration) | Claude Code supports Bash hooks. |
| Codex/agy workers | `design/user_config/worker_suffix.md` | Worker instructions govern their own tasks; the hook exempts workers. |
| Codex coordinator | Document rules only; no hook | Codex does not support Claude hooks. |

## TH-D43. Codex 코디네이터 폴링과 권한 거부 재시도 차단

명령의 경로 끝 문장부호와 조사를 정리하되 원본과 정리된 경로 중 허용되는 경로가 있으면 허용한다.

2026-10-28 Codex 코디네이터는 235회 모델 호출과 2,590만 캐시 읽기를 사용했다. sleep 22회, 상태 확인 31회, 내장 서브에이전트 우회와 거부 후 재시도가 원인이었다. Codex에는 백그라운드 완료 자동 깨움이 없어 워커 실행 후 턴을 끝내고 watchd가 사용자에게 완료를 알린다. 1차 작업에서는 printf의 리터럴 이스케이프가 워커 영역 경로에 붙는 오탐도 확인되어 경로 추출을 수정했다.

Codex의 sleep_tool과 multi_agent 기능을 끄고 PreToolUse/PostToolUse 가드는 sleep, 반복 상태 확인 및 권한 거부 재시도를 제한한다. 가드는 오류 시 통과하며 워커와 코디네이터의 sleep 기준은 다르다.

| 적용 경로 | 조치 | 이유 |
| --- | --- | --- |
| Claude 코디네이터 | Claude Code 자체 sleep 차단 + TH-D42 가드 | 백그라운드 자동 깨움 지원 |
| Codex 코디네이터 | features 끔 + th-codex-guard | 자동 깨움이 없어 폴링 방지 |
| Codex 워커 | 같은 hook, 워커 기준치 | 긴 sleep을 제한하며 상태 확인 허용 |
| agy | 해당 없음 | Codex hook을 실행하지 않음 |

**개정(2026-10-29).** `timeout` 상한 자체는 차단하지 않고 내부 sleep과 watch는 기존 기준을 적용한다. 사용자 메시지마다 해당 세션의 상태 확인 및 권한 거부 기록을 초기화한다. 작업 실행 시 대상 창 종류를 기록하여 Codex 창의 미확인은 일반 알림과 ℹ 표시로 구분하고 기존 작업과 Claude 창의 경고는 유지한다.
영역 가드는 heredoc과 패치의 문서 본문에 있는 코디네이터 기록 폴더 표현을 경로로 판정하지 않으며 실행 본문과 실제 대상 경로는 계속 검사한다.

검색 명령의 명확한 패턴 인자는 코디네이터 기록 폴더 경로 검사에서 제외하고 파일 인자는 계속 검사한다.

## TH-D44. 자기 중단 자동 계속

2026-10-29 Codex 워커 medium·high가 큰 작업에서 약 4분, 3~5만 토큰 사용 후 한 단계만 처리하고 미완료 FAILED 또는 남은 항목이 있는 DONE으로 끝나는 사례가 반복됐다. 워커 지시 문구만으로는 이를 막지 못했다. 공통 `classify_stop`으로 판정하고 같은 작업을 이어서 실행한다.

| 표지와 내용 | 판정 |
| --- | --- |
| DONE 및 검수 실패, 또는 DONE에 남은 작업 표지 | self_stop |
| FAILED에 허용되지 않은 이유, INCOMPLETE 포함 | self_stop |
| 쿼터·rate limit·용량, 실제 권한·인증·라이선스 오류, 시간 제한 | allowed_fail |
| 같은 수정 2회 실패, 설정 수정 3회 실패, 다른 방식 2회 가드 거부 | allowed_fail |
| 정상 DONE | ok |

모호하면 self_stop으로 판정한다. 사용자 kill과 쿼터 잠금, 검수가 없는 research 작업의 FAILED는 계속하지 않는다. 자동 계속은 작업당 최대 2회이며 일반 재시도 상한에 산입하지 않는다. 매번 기존 사유와 검수 실패 시 출력 마지막 20줄을 task.md에 덧붙이고 inbox에 통지한다. 소진 시 작업 분할을 요청한다. TH-D32에 따라 입력 맥락이 90,000 이하인 동일 작업의 세션은 재개하고, 그 외에는 요약을 사용해 새로 실행한다.

2026-10-29 개정: 만료 시각이 지난 쿼터 잠금은 자동 계속을 막지 않으며 불명확한 잠금은 유지한다.

| 경로 | 적용 지점 |
| --- | --- |
| th-launch / th-watchd | 완료·실패 사건과 검수 결과 처리 |
| run / repl | 워커 프로세스 종료 처리 |
| protocol mode A/B/C | 공통 mode C 워커 러너 종료 처리 |

2026-10-29 TH-D44 사고 개정: 17:43:39~49에 watchd가 오래된 작업 15건의 자동 계속을 시도했고 그중 1건이 실제 재실행됐다. watchd의 자동 계속은 FAILED 또는 DONE 마커가 감지 시점부터 30분 이내이며 미래가 아니고, 해당 작업의 마지막 launch 이후이며, 마지막 launch가 2026-10-29 10:33 (Asia/Seoul) 이후인 경우에만 허용한다. launch 시각은 usage.jsonl과 STATUS에서 확인하며 근거가 불명확하면 중단한다. 잠금 안에서 처리 마커의 종류·mtime·크기 서명을 기록해 watchd 재시작이나 통지 마커 삭제 후 중복 실행을 막는다. run/repl과 protocol은 실행한 워커 종료 직후 결과를 판정하므로 이 watchd 이력 필터를 적용하지 않는다.

2026-10-30 개정: DONE의 작업서 검수 명령이 통과하면 보조 검수 실패로 자동 계속하지 않으며, 생존 PID에 따른 일시적 상태 실패는 종료 후 재검수하고, 동일 DONE과 산출물의 중복 재실행을 막으며 검수 실패 근거를 사건에 남긴다.

2026-12-09 개정(robot3 실측): 코디네이터(TH_ROLE=worker·TH_JOB_TASK·TH_WORKER_OUTPUT_DIR가 없는 호출)가 FAILED·DONE 뒤에 `th-why.sh <작업폴더>`를 실행하면 작업 폴더에 `.th_taken_over`를 남기고, 그 시각이 마지막 FAILED·DONE보다 늦으면 자동 계속하지 않고 "자동 계속 중지 — 코디네이터가 실패를 조회해 이어받음" 사건을 한 번 남긴다. robot3 disk_audit·disk_audit2는 코디네이터가 조회하고 대체 작업을 시작한 뒤에도 각각 2회 재실행됐다. 과거 재실행 53회 대입에서 바뀌는 것은 이 2회뿐이다. th-why는 셸 스크립트라 Claude·Codex·agy·터미널 어디서 불러도 같은 경로를 지난다. 알려진 한계: th-why 없이 STATUS·FAILED를 직접 읽고 이어받은 경우는 알 수 없다.

## TH-D45. 워크스페이스 문서 이관

오래된 작업 기록은 삭제하지 않고 이관한다. 불확실한 커서, 작업 상태 또는 워크트리는 보존한다.

| 대상 | 기준 | 이관 위치 |
| --- | --- | --- |
| inbox와 경로 정보 | 3일 경과, 모든 세션 커서 통과 | 소유 workspace의 보관 디렉터리, 월별 파일 |
| 등록된 작업 폴더 | 7일 경과, DONE·VERIFIED, 실패 없음, 워커 종료, 워크트리 깨끗함 | 같은 부모의 `_archive/YYYYMM/` |
| 날짜별 work log 및 workers archive | 7일 경과 | 소유 workspace의 보관 디렉터리 |
| watch events | 5MB 초과 | watch 디렉터리의 월별 파일 |

| 실행 경로 | 실행 지점 |
| --- | --- |
| watchd | 하루 한 번 등록된 모든 소유 workspace |
| run, repl, SDK | TeamHarness.run 시작 시 공유 시각 파일 기준 24시간마다 |
| protocol A, B, C | 각 모드 시작 시 같은 공유 시각 파일 기준 24시간마다 |
| `th archive` | 수동 실행, `--dry-run`과 `--owner` 지원 |

공유 잠금 아래 커서와 경로 오프셋을 보정하고 이관 내역을 기록한다. 충돌하는 이름은 시간 접미사를 붙인다.

2026-10-29 개정: watchd는 통지·검수·자동 계속 판정이 끝난 작업을 빠르게 건너뛰고 24시간 후 보관 등록부로 옮기며, 작업 폴더 이관은 두 등록부를 모두 확인한다. 완료된 판정의 파일 서명이 유지되는 동안만 건너뛰며 변경·새 실행·롤오버 요청은 다시 검사한다.

- 개정(2026-11-10): 규칙 문서 작성·자동 이관은 `design/designs/workspace_docs_policy.md`를 따른다.

## TH-D47. 지시서 자동 점검

워커 실행 전에 지시서의 위험한 경로와 검수 명령을 검사한다. 불확실한 품질 문제는 경고한다.

2026-10-29 개정: 외부 경로는 읽기 지시만 오류로 처리하고 설명은 경고하며 셸 문법과 내장 명령은 누락 명령에서 제외한다.
2026-10-29 개정: 외부 경로 오류는 접두어로 구분한 읽을 문서 절과 할 일 절의 읽기 지시에 한정하고 다른 절은 경고한다.

| 규칙 | 수준 | 내용 |
| --- | --- | --- |
| foreign_path | error/warn | 외부 경로 읽기 지시는 오류, 기타 언급은 경고 |
| missing_command | error | 검수 명령이 PATH에 없음 |
| weak_acceptance | warn | 커밋 로그만 검사 |
| escape_phrase | warn | 부분 완료를 허용하는 표현 |
| allow_paths_ambiguous | warn | 기본 쓰기 범위 미명시 |
| missing_acceptance | warn | 코드 작업의 검수 절 누락 |

| 실행 경로 | 실행 지점 |
| --- | --- |
| th-launch | 실행 전 오류 거부, TH_BRIEF_OK 사유로 우회 기록 |
| run/repl spawn_agent | 프롬프트 점검 후 로그만 기록 |
| protocol | 워커 프롬프트 점검 후 로그만 기록 |
## TH-D46. 하루 손실 리포트

발사와 재실행 및 실패 사건을 날짜와 owner별로 집계해 손실 추이를 확인한다. 날짜는 로컬 시간이다.

| 지표 | 정의 |
|---|---|
| launch / 재실행 | usage 기록 수 / attempt > 1 수 |
| 롤오버 / 자동 계속 | usage 플래그 또는 inbox 롤오버 / inbox 자동 계속 |
| 실패 원인 | 가드, 쿼터, 인계 없음, 멈춤, 스스로 멈춤 순으로 분류, 나머지 기타 |
| 토큰 | 작업 codex.log의 tokens used 다음 숫자 합 (남아 있는 기록만) |
| 완료 시간 | 첫 launch부터 inbox 완료까지 초 |

| 실행 지점 | 동작 |
|---|---|
| th report | 지정 날짜 범위와 owner 집계, 표 또는 JSON |
| watchd | report.last 기준 24시간마다 전날 보고서와 inbox 요약 |

## TH-D48. 병합 전 실환경 시험

실제 출력과 실행 환경을 반영한 canary를 병합 전에 실행한다.

| 기능 | 기존 테스트와 실제 실패의 차이 |
|---|---|
| 세션 측정 | JSON만 검사해 텍스트 codex 로그의 세션 ID를 놓침 |
| 손실 리포트 | 실제 events.log의 깨진 UTF-8 바이트로 예외 발생 |
| watchd 속도 | 500개 가짜 등록과 달리 실제 503개 한 바퀴 74초 |
| 자동 계속 | 단위 테스트 통과 후 실제 FAILED watch 루프에서 미발동 |
| 지시서 검사 | 실제 지시서의 정상 사례 오탐 |
| 테스트 워커 | setsid 잔류 프로세스가 생존 판정을 오염 |

| 시나리오 | 판정 |
|---|---|
| DONE | 다음 watchd 바퀴의 완료 사건과 멈춤 사건 부재 |
| 세션·budget | 텍스트 세션 ID, token_count와 WORKLOG 갱신 후 롤오버 |
| FAILED INCOMPLETE | 자동 계속 사건과 실제 재실행 |
| 500개 등록 | 한 바퀴 30초 미만 |
| 손상 events.log | th report 예외 없이 출력 |
| 정상 지시서 | good fixture의 오류 0개 |
| 정리 | 합성 워커 프로세스 잔류 0개 |

scripts 또는 src/team_harness 변경이 포함된 push는 pre-push 훅이 후보 worktree의 canary 통과를 요구한다. 명시적 사유가 있는 TH_CANARY_SKIP은 events.log에 기록한다. 실제 watch 데이터는 읽기 전용으로 측정하고 저장소에 복사하지 않는다.

### ths 관찰 등록부

`status_tasks.jsonl`은 화면 관찰 전용이며 watchd의 자동 재실행 등록부가 아니다. spawn 시 PID·시작 시각·boot ID, 작업·로그·모델·코디네이터 신원을 기록하고 종료 시 종료 코드를 덧붙인다. 같은 작업은 최신 spawn을 사용하며 이전 프로세스의 늦은 종료 기록은 새 spawn을 덮어쓰지 않는다. 외부에서 수동 실행한 워커는 기존 tasks.txt 및 PID 파일로 표시할 수 있으며, 신원 기록이 없거나 코디네이터가 종료된 경우 아래의 제한된 예외를 적용한다.


**맥락.** 워커를 시작한 창이 종료된 뒤 같은 저장소의 다른 worktree에서 코디네이터가 계속 실행될 수 있다.
**결정.** ths는 기록된 신원이 죽었거나 없을 때만 `.th_owner`와 코디네이터 cwd의 Git 공통 디렉터리를 비교하고, 살아 있는 후보가 정확히 하나일 때 인수 표시와 함께 묶는다. 후보가 없거나 여러 개면 사실만 표시한다. 대기 프로세스로 소유를 추측하지 않는 원칙은 유지한다.
**결과.** 이 예외는 ths 표시 전용이며 기록이나 실행 소유권을 바꾸지 않는다. Claude 모델은 PID와 시작 틱이 일치하는 세션 파일을 우선한다.

| 적용 경로 | 붙는 지점 및 검증 |
|---|---|
| ths | 공통 identity 탐색과 저장소 비교; `test_status_coordinator_groups.py` |
| th-launch | 기존 기록 유지; ths에서 소비 |
| th run/repl, SDK, protocol | 기존 관찰 등록부의 신원 유지; ths 표시에서 동일 처리 |
| th-watchd/th-watch | 소유 표시를 하지 않아 해당 없음 |


## TH-D49. Claude 전용 코디네이터와 Codex 워커 유지 (2026-11-06)

**맥락.** ths 상태 표시와 세션별 inbox 대기 개선을 분리하는 과정에서 Codex 코디네이터, Orca 사건 전송, Codex 자동 압축 상한 변경이 함께 제안되었다. 사용자는 운영 복잡도를 줄이기 위해 코디네이터를 Claude로 한정하기로 결정했다.

**결정.** 코디네이터는 Claude 전용으로 운영하고 Codex 워커 실행 경로는 유지한다. Codex 코디네이터용 추가 코드, Orca 사건 전송, Codex 자동 압축 6만 설정은 채택하지 않는다. 작업자의 맥락 상한 처리는 기존 TH-D32 롤오버로 일원화한다. Claude waiter는 세션별 하나로 제한하고 워커 시작 전에 inbox 커서를 준비한다.

**결과.** 기존 Codex waiter 차단과 SDK 반환 계약은 유지된다. ths와 관찰 등록부는 워커 종류와 무관하게 상태를 보여준다. 이 결정은 실행 중 프로세스나 사용자 전역 설정을 변경하지 않는다.

개정(2026-12-15): Codex 자동 압축 불채택을 철회한다. 롤오버만으로는 같은 세션의 호출마다 문맥 재전송(캐시 읽기)을 줄이지 못한다. 순서는 cap 압축 → 1.5배 롤오버 → 2배 강제 롤오버 → 분할(TH-D32).

## TH-D50. 채택 직전 독립 반증 검증 (2026-11-06)

- 맥락: 코디네이터가 원인을 성급히 확정한 사례에서 두 독립 모델이 반례를 찾았다. 선별된 증거와 검증자 추론을 사실로 오인할 위험도 있다.
- 결정: 중요한 결론을 채택하기 직전 두 검증자가 원본에 접근해 독립적으로 반증하며, 둘 다 PASS일 때만 채택 가능으로 표시한다. 최종 결정은 코디네이터가 기록한다. 새 TH-D 제목을 push하려면 채택 기록 또는 기록되는 예외 사유가 필요하다.
- 결과: 기존 th-launch의 예산과 동시 실행 제한을 유지하고 증거 해시와 판정을 보존한다. 코디네이터는 PASS 근거도 원본과 대조한다. 세부 절차와 적용 경로는 `design/designs/independent_crosscheck.md`에 있다.
- 개정(2026-11-10): 채택 검증은 기본 한 명으로 제한하고 기준은 검증자가 세우며 결과를 자동 전달한다. 검증 재료가 없으면 WARN으로 표시한다.

## TH-D51. 편집·검수·채택의 근거를 고정하고 검증한 기능을 전역 배포한다 (2026-11-10)

**맥락.** 코드 검토에서 문서 이관 실패의 원문 덮어쓰기, CLAUDE 단독 이관 거부, 변경된 검사 입력에 대한 이전 PASS 재사용, 과거 채택으로 새 결정 push 통과를 재현했다. 실행 제한의 확인과 생성도 서로 다른 작업 사이에서 원자적이지 않았으며 전역 정책 사본은 서로 달랐다. 사용자는 전체 수정과 검증·push 후 전역 및 각 워크트리 반영을 지시했다.

**결정.** 문서 이관은 독립 worktree에서 제안하고 원본 변경이 없을 때만 적용하며 실패 시 현재 파일을 덮어쓰지 않는다. 임의 셸 검수는 기본 재실행하고 명시한 입력 파일의 내용이 같을 때만 캐시한다. 프로세스 종료는 공통 시작 신원 확인 함수를 사용한다. 모든 워커 생성 경로의 자원 제한은 공유 잠금 아래 예약한다. 새 TH-D의 승인은 커밋별 검토 대상과 최신 채택 기록에 연결한다.

공통 운영 정책은 `design/designs/operating_policy.md` 하나에서 관리한다. 유지보수는 사건 감시와 별도 프로세스에서 수행한다. 검증하고 push한 정본은 전역 명령·설정·스킬·hook과 워크트리에 배포한다. 사용자 수정과 분기 이력은 강제로 덮어쓰지 않고 미반영을 기록한다. 기존 세션에는 변경 정책을 다음 입력에서 한 번 전달하며 진행 중 실행은 유지한다.

**결과.** SDK 결과 및 기존 provider/template 계약은 유지하지만 생성 전 자원 거부, 검수 재실행, 신원 불명 종료 보류와 승인 관문 강화가 적용된다. 상세 메커니즘·한계·적용 경로·테스트는 [공식 설계](designs/reliability-and-global-deployment.md)에 기록한다. 과거 포괄적 읽기·위임 금지는 작업 크기와 기존 권한에 따른 공통 정책으로 대체한다.

**개정(2026-11-11).** 후속 검토에서 셸 호출부의 신원 인자 누락, 늦은 슬롯 예약으로 인한 상태 손상, 조회에 의한 채택 보고서 변경을 확인했다. 실행 슬롯은 작업 상태 변경 전에 예약하고 생성 전 실패는 컨텍스트 등록을 되돌린다. 사전 확인도 SDK와 공유하는 예약을 보되 실제 실행 권한은 잠금 안의 예약으로 확정한다. 채택 이후의 결과 조회·알림은 현재 유효성을 다시 판단하되 결정 당시 보고서를 덮어쓰지 않는다. 새 결정만 보고서와 채택 기록을 함께 갱신한다.

문서 이관 산출물용 worktree는 전역 배포 대상으로 갱신하지 않는다. 일일 보고는 유지보수 소유자 등록부와 실행 중·완료 작업 등록부를 함께 사용한다. 전역 설치는 실제로 바뀌는 자산을 백업하고 설치 결과의 해시를 추적하며 사용자 규칙의 관리 블록 밖 문장을 보존한다. 줄 수가 같아도 원래 내용을 옮긴 문서는 보관 경로를 남겨야 한다. 이 개정은 기존 보존·검증 계약의 누락 경로를 보완하며 SDK 결과·세션 형식·provider/template 계약을 바꾸지 않는다. 정책 통합에서 빠졌던 실험 기준선·중복 실행 방지·테스트 격리 기준은 공통 운영 정책으로 복원한다.

독립 반증에서 clear 이벤트 누락과 hook 이름을 출력하는 사용자 명령의 오삭제도 발견했다. 세 설치기는 공통 명령 파서로 알려진 관리 스크립트의 실제 호출만 교체하고 사용자 명령을 보존한다. 재결정 저장 실패는 이전 증거를 복원하며, 강제 종료 등 복원이 보장되지 않는 경우 승인 해시 불일치로 거부한다.

## TH-D52. 파일 장부의 현재 이후 상태를 SQLite 사본으로 색인한다 (2026-11-12)

**결정.** 유지보수와 ths가 감시 디렉터리의 SQLite WAL DB를 증분 갱신한다. 등록 작업과 실행 후 관찰한 프로세스·출처, 코디네이터 기록을 수집하며 기존 파일이 정본이다. 사건과 일지는 최초 생성 시각 이후만 수집한다. 사본 삭제는 안전하고 조회는 읽기 전용이다. 상세 범위와 누락은 [설계](designs/state_index_db.md)에 기록한다.

**이유.** 파일 장부를 유지하면서 작업 간 실패와 시도 이력을 SQL로 비교할 수 있고 별도 서버 없이 운영할 수 있다.

**대안.** 서버형 DB는 운영과 장애 부담이 크다. DuckDB는 추가 의존성이 필요하고 이 소규모 동시 갱신에 표준 라이브러리 SQLite면 충분하다. JSON만 유지하면 작업 간 조건과 집계 조회를 매번 구현해야 한다.

**최종 범위.** 직접 실행 shim은 판정을 별도 제한 시간 프로세스로 격리한다. 유지보수는 등록되지 않은 코디네이터 유래 관찰 작업의 종료를 알리고 세션별 차단기 기준을 DB와 inbox에 기록한다. 관찰은 실행을 차단하거나 재실행하지 않는다. 누락 가능한 귀속과 강제 모드 전환 조건은 [전역 자동 적용 설계](designs/global_apply.md)에 기록한다.

## TH-D53. 기능 적용 범위에 th 밖 직접 실행을 포함한다 (2026-11-16)

**결정.** 모든 기능은 기존 th 실행 경로와 사용자의 Claude/Codex/agy 직접 실행, th-launch 없는 코디네이터 수행, 다른 도구의 워커 실행에도 적용한다. 행동 규칙은 역할 무관 전역 지시 블록에, 강제·관찰은 전역 hook과 명령에 두고, 공통 로직은 저장소의 파이썬 함수 하나를 th 경로와 전역 hook/명령에서 호출한다. 적용 수단은 th-sync로 배포한다. 설계의 적용 경로 표에 th 밖 직접 실행 열을 포함하고 th 전용인 경우 이유와 직접 실행 대체 수단 또는 없음을 기록한다.

**이유.** 직접 실행이 일상적인 작업 경로이며 원인 오판 안전망도 th 경로에만 넣으려던 일이 있어 기존 범위만으로는 기능이 누락된다.

**대안.** th 경로 전용 유지는 일상 흐름에 적용되지 않아 기각한다. 모든 실행을 th로 강제하는 방안은 사용자가 직접 실행하는 흐름을 막으므로 기각한다.

**결과.** 코디네이터와 워커는 기능 설계와 검증에서 직접 실행 경로와 배포를 함께 다루며, 기존에 일부 경로에만 적용된 기능의 누락을 명시한다. 이 결정 자체는 기존 실행 동작이나 전역 설치를 변경하지 않는다.

직접 실행 shim에 Claude를 추가하며 관찰 검수는 PASS=2, FAIL=0, WARN·검수 없음·판독 불가=1(보류)로 전달한다.

## TH-D54. 검수 실패 증거 보존과 전달 (2026-11-18)

**배경.** 워커 종료 후 자동 검수가 실패할 때 종료 코드만 전달되면 워커와 코디네이터가 원인을 판단하기 어렵다. watchd 자손에서 실행된 pytest의 실패도 실제 원인은 조상 프로세스 문제였다. 최초 검수 실패는 그대로 유지한다(TH-D3).

**결정.** 공통 검수는 실행 방식은 바꾸지 않는다. stdout과 stderr를 main과 같은 텍스트 캡처(디코딩 불가 바이트는 대체 문자)로 작업 폴더의 verify_output.log에 기록한다(바이트 원문은 보존하지 않음). stdin 프롬프트 인코딩에도 같은 대체가 적용된다(main은 인코딩 오류). 실패 사유에는 한 줄로 정규화한 로그 경로와 마지막 최대 5줄의 출력(최대 600자)을 포함한다. 출력을 해석하지 않는다. 사유는 inbox와 자동 계속 프롬프트에 전달하며 판정이나 자동 계속 여부에는 영향을 주지 않는다. 셸 실행, run/repl, protocol과 th 밖 관찰이 공통 검수를 사용한다.

### 적용 경로

**적용 경로.**

| 경로 | 진입점 | 적용 |
| --- | --- | --- |
| 셸 th-launch 종료 후 검수 | `scripts/th-verify.sh`, th-watchd | verify 또는 digest를 거쳐 공통 `check_script` 실행 |
| run·repl | `tools/agent_tools.py` | 종료 분류에서 조건부로 stop policy의 verify를 거침; 모든 종료에서 실행하지는 않음 |
| protocol | `protocol/mode_c.py` | 종료 분류에서 조건부로 stop policy의 verify를 거침; 별도 시스템 CHECK는 공통 `check_script`가 아님 |
| th 밖 직접 실행 관찰 종료 | `observed_verify.py` | 관찰된 검수 명령이 있으면 verify를 거쳐 공통 `check_script` 실행; 신선한 VERIFIED 또는 verify_result.json이 있으면 재사용하고 검수를 다시 실행하지 않음(기존 동작) |
| 자동 계속 프롬프트 | `stop_policy.py` | 종료 분류 시 조건부 verify로 공통 `check_script` 실행; 프롬프트는 저장된 검수 사유 전달 |

**대안.** 자동 불안정 분류(실패 ID 재실행, 전체 재실행+최종 명령 조건)는 셸 해석 반례 세 건(export 누락, 무시된 pytest 뒤 다른 실패, `! pytest` 반전)으로 기각한다. 출력에서 실패 테스트 id 파싱은 경계 반례(공백 매개변수, 스트림 결합)로 기각한다. 원문을 넘기고 해석은 받는 쪽이 한다. 판단은 증거를 받은 코디네이터와 워커가 한다.

**영향.** 검수를 자동 재실행하지 않으며 최초 결과와 출력으로 후속 판단을 지원한다.

## TH-D55. 공통 실행 파이프라인의 PATH shim 연결

`exec_pipeline.py`에 실행 사건과 단계 등록 API를 두고 PATH shim 관찰과 관찰 종료 검수에서 호출한다. 기존 단계의 관찰 모드 및 비동기 검수를 유지한다. PID와 시작 토큰으로 관찰 종료를 원래 사건과 결합한다. 그 밖의 진입점은 후속 단위이며 직접 exec의 종료 코드는 수집하지 못한다. 상세 범위는 `design/designs/exec_pipeline.md`를 따른다.

### 적용 경로

| 경로 | 붙는 지점 | 시험 |
| --- | --- | --- |
| th-launch | 없음: P1 (후속 단위 예정) | 해당 없음 |
| watchd | `observation_events.py` 관찰 종료 `exec_pipeline.run_post` | `src/tests/test_exec_pipeline.py`, `src/tests/test_observed_verify.py` |
| run/repl · protocol · SDK · Codex hook | 없음: 후속 단위 | 해당 없음 |
| PATH shim | codex/agy/claude: `shim/<tool>` → `launch_shim.py` → `exec_pipeline.run_pre` (관찰 종료 시 `observation_events.py` → `exec_pipeline.run_post`) | `src/tests/test_exec_pipeline.py`, `src/tests/test_launch_shim.py` |
| th 밖(직접 실행) | 사용자·코디가 th 없이 codex/agy/claude 직접 실행 = PATH shim(`launch_shim.py` `run_pre`) 및 관찰 종료(`observation_events.py` `run_post`) 경유 | `src/tests/test_exec_pipeline.py` |
| Claude hook | 없음: P1 (예정) | 해당 없음 |
| git hook | 없음: P2 (현 단위 없음) | 해당 없음 |

## TH-D56. Claude Bash 실행의 공통 실행기 연결

매핑된 비대화형 명령에 공통 pre/post 단계를 적용하고 동기 job-start로 출력과 종료 코드를 전달한다. th 하위는 중복 포장을 피하며 PATH shim의 실행기 연결은 P2에서 처리한다.

### 적용 경로

| 경로 | 붙는 지점 | 시험 |
| --- | --- | --- |
| th-launch | worker 환경 건너뜀 (`scripts/th-launch.sh`, `scripts/hooks/th-exec-pipeline.py`) | `after.log` (`TH_ROLE=worker` 건너뜀) |
| watchd | 작업 등록(`scripts/hooks/th-exec-pipeline.py` `execute`) 및 감시(`scripts/th-watchd.sh`); 실제 완료 사건은 별도 검증하지 못함 | 임시 registry 등록만 확인 (`REPORT.md` 알려진 한계) |
| run/repl | 없음: 내장 코디 별도 | 해당 없음 |
| protocol | th 하위 건너뜀 (`scripts/hooks/th-exec-pipeline.py` `ancestor_is_th`) | 해당 없음 |
| SDK | 없음 | 해당 없음 |
| PATH shim | `src/team_harness/launch_shim.py` 기존 pre만 유지, 실행기 연결 P2 | 해당 없음 |
| Claude hook | `scripts/hooks/th-exec-pipeline.py` (`PreToolUse`·`PostToolUse`·`execute` 동기 `scripts/th-job-start.sh --wait`, 복합 셸 명령 제외) | `src/tests/test_exec_map.py`, `src/tests/test_deployment.py`, `after.log` |
| Codex hook | 없음: 후속 | 해당 없음 |
| git hook | 없음 | 해당 없음 |
| th 밖(직접 실행) | 사용자·코디가 th-launch 없이 Claude에서 직접 실행하는 매핑 대상 Bash 명령 = Claude 전역 `PreToolUse`·`PostToolUse` hook(`scripts/hooks/th-exec-pipeline.py`)이 `run_pre`·동기 `scripts/th-job-start.sh --wait`·`run_post` 경유 (PATH shim 실행기 연결은 P2) | `direct-repro.sh`, `src/tests/test_exec_map.py` |

## TH-D57. 결과 코드 방향을 종료 코드 관례에 맞춤

**결정.** `REPORT.md` 첫 줄 `결과: N`의 결과 코드 방향(R3)을 종료 코드 관례에 맞춰 `0` = 성공(요구 전부 완료·관문 통과), `1` = 애매·대기·멈춤·일부 미완·판정 보류(변경 없음), `2` = 실패류(실패·미달·구현 안 됨·효과 없음·기각)로 바꾼다. 자동 독립 검증이 발동하는 실패 결과 조건도 `결과 2`로 바꾼다.

**맥락(왜).** 2026-11-24 원안(`2`=정상, `0`=실패)은 유닉스·셸 종료 코드(`0`=성공, non-zero=실패), ROS2(`RCL_RET_OK=0`), Nagios 상태 코드(`0` OK / `1` WARNING / `2` CRITICAL)와 반대 방향이어서 사용자가 결과 의미를 읽을 때 헷갈렸다. 표준 종료 코드 관례와 방향을 일치시켜 혼동을 없앤다.

**적용 시점과 옛 REPORT 해석 규칙.** 이 결정 커밋이 `main`에 반영된 시각(2026-11-26)부터 새로 작성하는 `REPORT.md`에 적용한다. 이 결정 이전 날짜·시각에 작성된 기존 `REPORT.md`는 수정하지 않으며 옛 규칙(`2`=정상, `1`=애매·보류, `0`=실패)으로 해석한다. 현재 `main`에는 `REPORT.md` 첫 줄 `결과:`를 파싱하는 코드가 없으며, 미반영 `result_guard.py`(A07) 및 TH-D53 당시 기록된 관찰 검수 알림 문구(`observed_verify.py`)는 해당 코드 반영·수정 단위에서 새 방향으로 전환한다.

### 적용 경로

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | git hook |
|---|---|---|---|---|---|---|---|---|
| 지시서·REPORT 규칙(AGENTS.md) | 파싱 코드 없음(미반영 A07이 반영 시 새 방향) | 같음 | 같음 | 같음 | 없음 | 전역 CLAUDE.md 블록(th-sync 배포 후) = th 밖 Claude 직접 실행 | AGENTS.md(Codex 자동 읽음) | 없음(pre-commit은 CLAUDE.md=AGENTS.md 동일만 확인) |


## TH-D58. PATH shim 비대화 실행을 공통 실행기로 감싼다

셸에서 직접 실행한 비대화형 codex·agy·claude에 공통 작업 준비와 동기 실행을 적용한다. 실행 상태·감시와 종료 기록을 Claude Bash 경로와 통일하면서 stdin, 출력 및 신호와 종료 코드를 호출자에게 전달한다. 기존 th 실행 하위와 워커는 중첩하지 않는다. `shim/*`, `src/team_harness/launch_shim.py`, `src/team_harness/exec_wrap.py`, `scripts/th-job-start.sh`와 Claude hook이 구현한다.

PATH shim은 백그라운드 실행기 대신 같은 세션의 자식 프로세스를 실행하고 기다린다.
두 반례에서 백그라운드 실행기는 각각 출력 TTY와 제어 터미널을 잃었다.

### 적용 경로

| 구분 | th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | git hook |
|---|---|---|---|---|---|---|---|---|---|
| th 밖(직접 실행) | 상위 실행 시 중첩 방지 | 등록 작업 감시 | 없음: 실행기 진입점 아님 | 없음: 직접 셸 실행 아님 | 없음: 직접 셸 실행 아님 | 비대화 실행 → 공통 실행기 | P1 공통 실행기 | 후속 P4 | 후속 P4 |

## TH-D59. Codex Bash hook을 공통 실행기로 연결한다

Codex PreToolUse는 분류 대상 Bash에 사전 정책을 적용하고 `permission_mode == "bypassPermissions"`일 때 `allow`와 `updatedInput`으로 공통 실행기 명령을 적용한다. 확인된 승인 요구 `default` 모드에서는 원래 명령을 거부하고 감싼 명령을 재요청하도록 안내한다. 재요청은 Codex 승인 정책을 따르며 알 수 없는 모드는 원래대로 둔다.
분류기는 실행기 명령을 재분류하지 않으며 작업 폴더와 재요청 사건은 실제 실행 시 만든다. 배포기는 기존 Codex hook을 보존하고 같은 hook을 중복 등록하지 않는다. TH-D57은 기존 결과 코드 결정이므로 번호 충돌을 피했다.

배포 시 th가 설치한 Codex hook의 현재 위치와 정규화된 선언 해시를 `hooks.state`에 신뢰 등록한다.
다른 hook의 신뢰 설정과 기존 TOML 내용은 보존하고 변경된 설정은 기존 배포 백업 규칙을 따른다.

### 적용 경로:

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | agy hook | git hook | th 밖(직접 실행) |
|---|---|---|---|---|---|---|---|---|---|---|
| 없음 | 없음 | 없음 | 없음 | 없음 | 없음 | 분류기 재귀 방지 공유(회귀 테스트) | 승인 요구 모드 재요청 | 분류기 공유(회귀 테스트) | 없음 | 사용자가 터미널에서 연 대화형 Codex(기본 승인 모드)의 Bash |

## TH-D60. agy run_command hook을 공통 실행기에 연결한다

agy `PreToolUse`에서 분류 대상 `run_command`의 `CommandLine`을 공통 파이프라인과 동기 th 실행기로 바꾸고 `PostToolUse`에서 실행 사건을 마무리한다. 배포기는 `~/.gemini/config/hooks.json`의 다른 이름의 hook을 보존하며 `team-harness-exec`을 등록한다. 워커와 th 하위 실행은 건너뛴다.

Claude와 agy 변환 명령은 호출마다 고유한 환경 변수 할당으로 시작하며 작업 폴더는 승인 후 실행 시 만든다. 접두사 저장 방식이 이 값을 보존하면 영구 허용도 해당 호출에만 적용되어 반복 명령에서 재승인이 필요하다. agy에서 감싼 명령은 `env TH_EXEC_ID=<호출별 값>`으로 시작해 승인 화면에 “항상 허용” 선택지가 나오지 않는다(실측 `/home/hs/rang/team-harness/_outputs/k34b_perm_scope_20261127/agy_after_tty.log:248-260`).

### 적용 경로:

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | agy hook | git hook | th 밖(직접 실행) |
|---|---|---|---|---|---|---|---|---|---|---|
| th agy 워커의 셸 도구도 이 hook(단 TH_ROLE=worker 건너뜀 — 기존 정책 유지) | 없음 | 없음 | 없음 | 없음 | 변경 없음 | 공통 어댑터(회귀 테스트) | 공통 어댑터(회귀 테스트) | 새 분기 + 배포 | 없음 | 셸에서 직접 연 agy가 run_command를 쓰면 `~/.gemini/config/hooks.json` → 공통 어댑터 |

## TH-D61. 셸 진입점의 공통 실행 사건 관찰

`th-launch`와 `th-job-start`는 기존 명령을 시작하기 전에 공통 실행 파이프라인을 fail-open으로 호출한다. 감시 데몬의 워커 종료 사건, 분리 job 종료 관찰 및 job의 `--wait` 종료 지점은 같은 사건의 후처리를 한 번 호출한다. hook에서 이미 `TH_EXEC_ID`를 전달한 경우 중복 사건을 만들지 않는다. 사전 단계의 차단 판정은 기록만 하고 실행에는 적용하지 않는다.

분리 job은 명령을 `exec`하고 호출 셸이 즉시 반환한다. 감시 데몬은 job 종료를 관찰하면 실행 잠금과 사건 잠금을 사용하여 비동기로 시간 제한된 post를 호출한다. 감시 데몬이 꺼져 있으면 post가 없다. 종료 코드는 exit_code 파일이 있을 때만 기록하며 없으면 추정하지 않는다.

### 적용 경로:

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | agy hook | git hook | th 밖(직접 실행) |
|---|---|---|---|---|---|---|---|---|---|---|
| pre | 워커 완료·실패 및 분리 job 종료 시 post | P7b | P7b | P7b | 기존 유지 | 기존 사건 표시로 중복 방지 | 기존 사건 표시로 중복 방지 | 기존 사건 표시로 중복 방지 | P7c | 셸에서 직접 호출한 분리 job은 감시 등록을 시도하고 등록 시 watchd가 post; `--wait`는 직접 post |


## TH-D62. Git merge와 push를 공통 실행 사건으로 기록한다

전역 Git hook은 push 시작과 성공한 merge를 공통 파이프라인에 기록하고 기존 저장소 hook을 연결한다. 그 밖의 Git 표준 hook도 인자와 표준 입력을 보존하여 저장소 hook에 연결한다. merge는 이미 성공한 시점이므로 pre/post를 함께 기록한다. pre-push hook은 최종 push 결과를 알 수 없다. 다른 전역 hooksPath 설정은 덮어쓰지 않으며 로컬 hooksPath가 있는 저장소는 전역 hook을 우회한다. team-harness의 로컬 hook은 별도로 기록한다.

### 적용 경로:

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | agy hook | git hook | th 밖(직접 실행) |
|---|---|---|---|---|---|---|---|---|---|---|
| 없음(git 실행 안 함) | 없음 | 없음 | protocol 통합 단계가 git merge/push를 쓰면 전역 hook이 같이 동작 | 없음 | 없음 | 에이전트가 Bash로 친 git push/merge도 git hook에서 기록 | 동일 | 동일 | 전역 `~/.team-harness/githooks/{pre-push,post-merge}` + team-harness `.githooks` | 사용자가 셸에서 직접 친 `git merge`·`git push` |

## TH-D63. 워커 생성에도 공통 실행 사건을 기록한다

run/repl 도구, protocol 역할 실행기와 SDK에서 공통으로 사용하는 `spawner.spawn`이 실행 전과 종료 후 파이프라인을 호출한다. 이미 상위 실행 사건 표시가 있으면 새 사건을 만들지 않고, 새 사건의 표시는 자식에게 전달한다. 기존 PATH shim의 관찰 중복은 표시가 있는 자식에서 비활성화한다. 기존 워커 슬롯 예약을 재사용하며 파이프라인 실패나 pre 차단 판정은 워커 실행을 막지 않는다. 이벤트 루프가 워커 종료 직후 닫히면 백그라운드 post가 누락될 수 있다.

### 적용 경로:

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | agy hook | git hook | th 밖(직접 실행) |
|---|---|---|---|---|---|---|---|---|---|---|
| 변경 없음(P7) | 변경 없음 | 도구의 spawner pre/post | 역할 실행기의 spawner pre/post | spawner pre/post | 사건 표시가 있으면 중복 관찰 방지 | 상위 표시 승계 | 상위 표시 승계 | 상위 표시 승계 | 변경 없음(P7c) | 셸에서 직접 실행한 `th run`, `th protocol run`, SDK 스크립트의 워커 생성 |

## TH-D64. 문서 지도에 따라 필요한 시점에 읽기를 알린다 (R17, K59)

프로젝트 `AGENTS.md`(없으면 `CLAUDE.md`) 문서 지도에 트리거를 기록한다. 코디네이터가 지시서를 작성하거나 실행하고, push·merge·실험·지정 경로 수정·protocol 실행을 할 때 관련 문서를 세션당 한 번 알린다. 세션 시작에는 지도만 출력하고 압축 후에는 알림 기록을 초기화한다. 문서 누락을 줄이면서 매 세션에 모든 문서 본문을 읽는 비용을 피한다. 읽기 기록이 있으면 변경되지 않은 문서는 생략하며 오류는 작업을 차단하지 않는다.

2026-12-08 사용자 지시로 보완: 문서 지도에 `실험` 문서가 없으면 `.claude/current_status.md`와 `AGENTS.md`/`CLAUDE.md`를 기본으로 쓰고, 지도 자체가 없으면 경고한다. `th-job-start`·`nohup`·`setsid`·`&`·백그라운드 도구 호출은 스크립트 이름과 무관하게 긴 작업으로 보고, 이 세션에서 해당 문서를 열지 않았으면 전역 hook이 시작을 거부하며 읽을 명령을 알려 준다. 한 번 열면 압축 전까지 다시 막지 않는다. CLI가 실제로 자동으로 읽는 규칙 문서만 읽은 것으로 본다. Claude는 `CLAUDE.md`가 있으면 그것만 읽고(`@AGENTS.md` 가져오기 포함), 없으면 `AGENTS.md`를 읽는다. Codex는 `AGENTS.md`를 `project_doc_max_bytes`(기본 32KiB, `~/.codex/config.toml`)까지만 읽으므로 더 크면 읽은 것으로 보지 않는다(12-09 보완: robot3는 두 파일이 달라 Claude가 `AGENTS.md`를 열지 않아도 통과했다). `th-job-start.sh` 안에서는 막지 않는다. 이미 돌고 있는 작업이 다음 단계를 시작하다 거부되기 때문이다. 앞에서 도는 실험 명령은 알리기만 한다(`python experiments/plot.py` 같은 짧은 분석이 robot3 하루 기록에서 15건). 끄기: `TH_DOC_GATE=0`.

2026-12-14 보완: 검색만 하고 작업하는 누락을 막기 위해 UserPromptSubmit의 새 지시마다 적용 규칙 기록을 요구한다. 승인만 한 답·자동 알림은 지시 번호를 올리지 않는다.
지도 대상 문서의 1~3단계 제목과 역할·읽을 때만 최대 6,000자로 보여 주고, 필요한 줄을 읽어 `th-rule.sh '파일:시작-끝 | 원문 인용 | 적용할 점'`으로 기록하게 한다.
120줄 이하의 실제 범위·본문 인용·세션 열람 겹침·적용 설명을 검사하고, 해당 없음은 실제 제목 2개와 이유를 jsonl 장부에 남긴다. `task.md`의 `## 적용 규칙`도 같은 검사를 받는다.
기록 전 Claude Write/Edit와 Claude·Codex의 th-launch·protocol·긴 작업·git commit/merge/push를 거부한다. 읽기·짧은 조회·임시 경로 쓰기는 허용한다. 지도 `문서#제목`은 해당 행동에서 그 절의 기록도 요구한다.
문서 변경·압축 때 제목 목록을 다시 보여 주고, 압축 때 열람·적용 기록을 초기화한다. 긴 작업은 새 지시 기록과 관계없이 기존 긴 작업 문서 열람 검사도 통과해야 한다. 워커·`TH_DOC_GATE=0`·세션 없음·오류는 제외한다.
알려진 한계: 적용 설명의 실제 준수는 판정하지 않는다. Codex apply_patch·agy·hook을 거치지 않는 직접 실행은 새 지시 게이트 대상이 아니다. 변수·복잡한 셸 확장으로만 된 실행과 열람은 인식하지 못한다.

판정과 상태는 `src/team_harness/doc_triggers.py`, 실행 전 연결은 `scripts/hooks/th-exec-pipeline.py`, 세션 시작은 `scripts/journal-hook.sh`, 전역 훅 설치는 `src/team_harness/deployment.py`에 둔다. 워커는 지시서에 지정된 문서를 따르므로 제외한다.

### 적용 경로:

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | agy hook | git hook | th 밖(직접 실행) |
|---|---|---|---|---|---|---|---|---|---|---|
| 없음(워커 제외, 코디의 실행은 hook) | 없음(감시) | 없음(전용 journal 후속) | 없음(워커) | 없음(라이브러리) | 없음(비대화 워커) | PreToolUse Bash/Write/Edit와 SessionStart | PreToolUse Bash | run_command | 없음(실행 전 hook 담당) | 직접 연 Claude/Codex/agy 세션의 전역 hook |

## TH-D65. 작업 종료 결론의 독립 검증을 공통 함수로 자동 발동한다 (K55)

watchd의 등록 작업 종료 사건(직접 등록 job-only 종료 포함)과 exec_pipeline에서 `git_hook`, `path_shim`, `claude_hook`, `th_launch`, `th_job_start`가 아닌 route의 작업 post(관찰 검수 단계 뒤, 예: `spawner` 및 관찰 이벤트의 session 또는 빈 route)는 `auto_adopt.launch`를 호출한다(작업 경로가 있을 때; `src/team_harness/exec_pipeline.py:129`, `:396`; `src/team_harness/observation_events.py:302`; `src/team_harness/agents/spawner.py:215`). REPORT가 있고 result_guard.task_code가 2이거나 task.md front matter가 experiment이고 결과가 0/2이면, task_key·판정 코드·REPORT 첫 5줄을 한 줄 주장으로 만들어 기존 crosscheck.adopt 기본 codex terra 1명을 별도 프로세스에서 시작한다. 등록 경로의 post는 watchd에 위임하여 조기 실행을 피하며, 배타 생성 `.th_auto_adopt` 표식은 같은 작업의 자동 시작을 한 번으로 제한한다. 기존 `.th_adopt`, STOPPED_BY_USER, 관찰 검수 비활성화, 검증자 하위 작업과 ship_ 작업은 제외하고 TH_AUTO_ADOPT=0으로 끈다. codex 쿼터 잠금은 시작 표식을 소비하지 않고 별도 표식으로 대기 알림을 한 번 남긴다(정기 재시도는 이 단위 밖). 자식 시작 직후 중단·쿼터도 재확인하며, 시작 실패는 inbox에 알리고 자동 재실행하지 않는다. 시작 알림은 소유 inbox에 한 줄 추가하며 세션이 없으면 명시적 broadcast를 사용한다. 검증 결과는 기존 watchd 채택 검증 알림을 재사용한다.

### 적용 경로:

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | git hook | th 밖(직접 실행) |
|---|---|---|---|---|---|---|---|---|---|
| `th_launch` 등록 작업 → watchd 종료 처리에서 공통 launch (`scripts/th-watchd.sh:169`, `:238`; `scripts/th-watch-lib.sh:484`) | 종료 사건 및 직접 등록 job-only 종료 → 공통 launch (`scripts/th-watchd.sh:238`; `scripts/th-watch-lib.sh:484`, `:603`) | `spawner` 작업 post → 공통 launch (`src/team_harness/agents/spawner.py:215`, `:331`; `src/team_harness/exec_pipeline.py:129`, `:396`) | `spawner` 작업 post → 공통 launch (`src/team_harness/protocol/mode_c.py:437`; `src/team_harness/agents/spawner.py:215`, `:331`) | `spawner` 작업 post → 공통 launch (`src/team_harness/tools/agent_tools.py:1477`; `src/team_harness/agents/spawner.py:215`, `:331`) | `path_shim` 등록 작업 → watchd 종료 처리에서 공통 launch (`src/team_harness/launch_shim.py:205`, `:226`; `scripts/th-watchd.sh:238`; `scripts/th-watch-lib.sh:484`) | `claude_hook` 등록 작업 → watchd 종료 처리에서 공통 launch (`scripts/hooks/th-exec-pipeline.py:133`; `src/team_harness/exec_pipeline.py:396`; `scripts/th-watchd.sh:238`) | 별도 Codex hook 자동 호출 없음; 등록 작업은 watchd 종료 처리, 관찰 이벤트는 session 또는 빈 route의 post (`src/team_harness/observation_events.py:302`, `:305`; `src/team_harness/exec_pipeline.py:396`) | 없음: `git_hook` 제외 (`src/team_harness/exec_pipeline.py:397`) | th-launch 없이 PATH shim 가짜 codex 직접 실행 → shim이 작업 등록 → watchd 종료 처리 → 공통 launch (`src/team_harness/launch_shim.py:205`, `:210`; `scripts/th-watchd.sh:238`; `scripts/th-watch-lib.sh:484`) |

## TH-D66. 같은 작업 폴더의 독립 검증 횟수 상한

adopt는 보존된 검증과 현재 검증에서 실행 실패가 아닌 검증자의 DONE과 형식에 맞는 기록된 판정이 있는 폴더를 세고, 2회 이상이면 사용자 승인 내용이 없는 새 검증을 거부하고 inbox에 판단을 요청한다. 원본 변경이나 시간 초과에 따른 증거 유효성 판정은 횟수에 영향을 주지 않는다. 명시적 `--user-approved` 내용은 새 manifest에 기록한다.

### 적용 경로:

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | git hook | th 밖(직접 실행) |
|---|---|---|---|---|---|---|---|---|---|
| 검증 시작 경로 아님 | K55 자동 검증에서 adopt 호출 | 검증 시작 경로 아님 | 검증 시작 경로 아님 | 검증 시작 경로 아님 | K55 자동 검증에서 adopt 호출 | 검증 시작 경로 아님 | 검증 시작 경로 아님 | pre-push 영수증 확인 | 셸에서 crosscheck adopt 직접 실행 시 동일하게 적용 |

## TH-D67. 코디네이터 최종 답의 근거를 Stop에서 확인한다 (R7, K64)

`src/team_harness/answer_check.py`는 첫 줄 결과 코드를 기존 result_guard로 판정하고, 결과 0의 정해진 부정 표현에 전후 비교표가 없거나 결과 2에 독립 검증 표지가 없으면 이유를 반환한다. `scripts/hooks/th-answer-check.py`는 Claude·Codex·agy Stop을 공통 판정에 연결하며, 반복 차단 방지 및 워커 제외를 적용한다. 새 검증자 프로세스는 시작하지 않는다. 설치·배포는 기존 hook을 보존하고 반복 설치 시 중복을 제거한다. agy Stop은 공식 스키마의 `transcriptPath`, `continuationActive`, `decision: continue`를 사용한다.

### 적용 경로:

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | git hook | th 밖(직접 실행) |
|---|---|---|---|---|---|---|---|---|---|
| 워커 제외, REPORT 검수 | 없음 | 내장 최종 게이트 후속 | 없음 | 없음 | 비대화 워커 제외 | Stop 어댑터 | Stop 어댑터 | 없음 | 전역 Claude·Codex Stop 및 agy Stop 어댑터 |

2026-12-09 보완(robot3 실제 답 436개 대입): Stop은 transcript에서 마지막 사용자 메시지 뒤에 한 일을 읽는다(`turn_facts`). (a) 이번 턴에 git 저장소 안의 코드 파일(experiments·outputs·scratchpad·dataset 제외, 실제로 있는 파일)을 고치고 결과 0이면 검증 표지나 th-adopt 실행이 있어야 한다. 셸 쓰기는 앞의 `cd /절대경로`를 기준으로 풀고 `cd $변수` 뒤의 상대경로는 버린다. Codex는 `*** Update File:` 패치를 읽는다. (b) 도구 호출을 기록하는 transcript에서 이번 턴에 도구를 하나도 쓰지 않은 결과 2(의견·사과)는 실험 판정이 아니므로 통과한다. (c) "효과가 없을", "효과가 없는 …"은 결론이 아니라 제외하고 "없는 것으로"는 잡는다. 대입 결과 새로 막힘 3건(tools/train_card.py·train_checked.py·video_player_robot3.py), 풀림 robot3 10·team-harness 6건. 막힌 뒤 같은 답 재전송(0/10)과 결과 줄 없는 부정 결론(전부 과거 요약)은 실측상 문제가 아니어서 바꾸지 않았다.

제한: 패턴·표지는 근거의 진위를 판정하지 않으며 agy transcript의 실제 레코드 형식은 실세션에서 확인하지 않았다. 변수로 만든 경로, 스크립트 안의 파일 쓰기, 턴 중 다른 세션이 고친 파일은 놓친다. 오류 및 식별자 없는 입력은 통과한다.

## TH-D68. 쿼터 화면에 공통 만료 판정을 사용한다 (R12, K67)

`ths` 하단 쿼터 줄은 `quota_lock.lock_expiry`로 만료 잠금을 제외하고 유효한 잠금의 만료 시각을 표시한다. 오늘은 시각만, 다른 날짜는 월·일과 시각을 표시한다. 읽기 전용 화면에서 사건과 표지를 쓰는 `active`는 호출하지 않는다. 파일을 읽지 못하면 기존처럼 잠금 표시를 유지한다.

### 적용 경로:

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | git hook | th 밖(직접 실행) |
|---|---|---|---|---|---|---|---|---|---|
| 실행 차단 변경 없음 | 실행 차단 변경 없음 | 없음 | 없음 | 없음 | 실행 차단 변경 없음 | 없음 | 없음 | 없음 | `ths`와 `ths -w` 상태 화면 |

제한: `Resets in 102h`는 공통 함수가 해석하지 않아 기본 12시간을 적용한다.

## TH-D69. PASS 검수만 VERIFIED 표지를 기록한다 (R3, K66)

공통 `verify()`는 전체 판정 PASS에만 `VERIFIED`, FAIL에는 `VERIFY_FAILED`, WARN·SKIP 등 나머지는 `VERIFY_NONE`을 기록한다. SKIP과 PASS의 순위가 같으면 PASS를 선택한다. 관찰 종료에서 기존 결과가 있으면 그 판정을 우선하며 표지만 있으면 강제 재검증한다. 이전 버전이 남긴 표지는 자동 재분류하지 않는다.

### 적용 경로:

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | git hook | th 밖(직접 실행) |
|---|---|---|---|---|---|---|---|---|---|
| 등록 후 watchd 검수 (`scripts/th-watch-lib.sh:613`, `src/team_harness/worker_digest.py:755`) | digest 및 stop_policy 공통 verify (`src/team_harness/worker_digest.py:755`, `src/team_harness/stop_policy.py:110`, `:122`) | 내장 실행 저널 자체는 verify 미사용 (`src/team_harness/cli.py:617`); spawner 워커는 별도 관찰 검수 | mode C spawner 종료 post → 관찰 검수 (`src/team_harness/protocol/mode_c.py:437`, `src/team_harness/agents/spawner.py:331`, `src/team_harness/launch_pipeline.py:52`) | agent_tools spawner 종료 post → 관찰 검수 (`src/team_harness/tools/agent_tools.py:1477`, `src/team_harness/agents/spawner.py:331`) | 등록된 `path_shim` post는 watchd 처리 (`src/team_harness/launch_shim.py:205`, `:226`, `src/team_harness/exec_pipeline.py:379`) | 등록된 `claude_hook` post는 watchd 처리 (`scripts/hooks/th-exec-pipeline.py:133`, `:263`, `src/team_harness/exec_pipeline.py:379`); 관찰 종료 사건은 공통 post (`src/team_harness/observation_events.py:305`) | 관찰 종료 사건의 post → 관찰 검수 (`src/team_harness/observation_events.py:305`, `src/team_harness/exec_pipeline.py:382`) | 제외 (`src/team_harness/exec_pipeline.py:377`) | `bash scripts/th-verify.sh <폴더>` → 공통 verify (`scripts/th-verify.sh:9`, `src/team_harness/worker_digest.py:806`) |

## TH-D71. 최근 실패를 조회하기 전에는 긴 작업을 시작하지 않는다 (R16)

공통 파이프라인의 실행 전 단계는 관찰 전용이라 11-26~12-09 동안 실행을 막은 적이 없고, 반복 실패는 프롬프트 해시로만 세어 일반 스크립트를 보지 못했다. robot3는 실패한 작업을 `final_job`, `final_job2`처럼 새 폴더로 다시 돌려 폴더 일치로도 잡히지 않았다. 그래서 전역 hook이 긴 작업(TH-D64와 같은 `long_job` 판정) 전에 같은 프로젝트의 24시간 안 `FAILED` 중 최근 3건을 확인한다. 이 세션에서 `th-why.sh`로 조회하지 않은 것이 있으면 거부하고 조회 명령을 알려 준다. 조회 뒤 새로 실패하면 다시 묻는다. 조회가 고장 나도 일이 멈추지 않게 같은 실패로는 최대 2번만 거부하고, DB 오류는 통과시킨다. 끄기: `TH_FAILURE_GATE=0`.

알려진 한계: 조회했는지만 보고 원인을 고쳤는지는 보지 않는다. 같은 프로젝트의 관련 없는 실패도 한 번 묻는다. 앞에서 도는 명령은 실패 원인을 찾는 분석이 많아 막지 않는다. 다른 git 작업 트리에서 난 실패는 보지 않는다. `th-why.sh`는 일반 스크립트의 실패를 단계와 종료 코드 정도만 보여 준다. 사람이 터미널에서 직접 실행한 작업은 거부하지 않는다.

판정은 `src/team_harness/failure_gate.py`, 연결은 `scripts/hooks/th-exec-pipeline.py`에 둔다.

### 적용 경로:

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | agy hook | git hook | th 밖(직접 실행) |
|---|---|---|---|---|---|---|---|---|---|---|
| 없음(워커 시작은 launch_recall이 담당) | 실패를 DB에 기록 | 없음(전용 journal) | 없음(워커) | 없음(라이브러리) | 없음(비대화 워커) | PreToolUse Bash | PreToolUse Bash | run_command | 없음(실행 작업 아님) | 직접 연 Claude/Codex/agy 세션의 전역 hook |

## TH-D72. 뒤에서 도는 작업은 th를 거쳐야만 시작한다 (R15, R16)

사용자 지시(12-09): 어디서 누가 어떻게 실행하든 th로 가로챈다. 11-25~12-09 robot3 코디네이터의 뒤에서 도는 작업 가운데 33건이 th 밖에서 돌아 완료 알림, 실패 기록, 이력 조회가 모두 빠졌다. 전역 hook이 이를 두 가지로 나눈다. 백그라운드 도구 호출은 셸이 끝날 때 작업도 끝나므로 기존 실행기로 자동으로 감싼다. `nohup`·`setsid`·`&`로 떼어 낸 작업은 셸을 감싸도 따라갈 수 없으므로 거부하고 `th-job-start.sh` 사용법을 알려 준다. `a & b & wait`, 기존 작업을 기다리거나 보는 명령, th 명령은 그대로 둔다. 대기인지는 명령 전체가 아니라 구간마다 판정한다(TH-D71 1회차 검증의 반례 `학습 && while …`). 끄기: `TH_INTERCEPT=0`.

2026-12-09 배포 직후 robot3 관찰로 보완: (a) `until … sleep …; done` 뒤의 명령은 기다린 작업의 결과를 보는 것이므로 새 작업으로 보지 않는다. 떼어 낸 작업과 `train*`·`run*` 스크립트는 뒤에 있어도 작업으로 본다. (b) Claude의 auto 권한 모드는 hook이 명령 하나를 바꾸면 같은 응답의 다른 호출을 취소하므로(알림 대기와 일지 기록이 실행되지 않음), 이 모드의 백그라운드 도구 호출은 바꾸지 않고 `th-job-start.sh … --wait`를 안내하며 거부한다.

알려진 한계: auto 모드에서도 앞에서 도는 실험(TH-D56)은 기존처럼 바꾸므로 같은 취소가 날 수 있다. 대기 뒤에 이어 붙인, 이름이 `train*`·`run*`이 아닌 새 작업은 놓친다. 스크립트 파일 안에서 떼어 낸 작업과 `$RUN`처럼 변수로만 된 실행 파일의 종류는 보지 못한다. 앞에서 도는 명령은 기존 실험 분류(TH-D56)만 감싼다. 파이썬 등 다른 언어 안에서 시작한 프로세스와 사람이 터미널에서 직접 떼어 낸 작업은 막지 않는다.

판정은 `src/team_harness/doc_triggers.py`의 `untracked`, 연결은 `scripts/hooks/th-exec-pipeline.py`에 둔다.

### 적용 경로:

| th-launch | watchd | run/repl | protocol | SDK | PATH shim | Claude hook | Codex hook | agy hook | git hook | th 밖(직접 실행) |
|---|---|---|---|---|---|---|---|---|---|---|
| 없음(이미 th) | 감싼 작업의 완료·실패 감시 | 없음(전용 journal) | 없음(워커) | 없음(라이브러리) | 없음(에이전트 CLI 담당) | PreToolUse Bash, 백그라운드 도구 | PreToolUse Bash | run_command | 없음(실행 작업 아님) | 직접 연 Claude/Codex/agy 세션의 전역 hook |
