# 가로채기 경로 매핑과 실측 (2026-11-27)

이 표의 작업 생성은 해당 명령이 관리 작업 폴더와 종료 기록을 만드는 경우다. `미실측`은 작업 생성 여부를 판정하지 않았다는 뜻이다. 기본 검사는 현재 체크아웃 `scripts/hooks/th-exec-pipeline.py`와 설치된 PATH shim을 호출한다. 실제 watch나 사용자 설정은 쓰지 않는다. 아래 로그는 [matrix_run.log](/home/hs/rang/team-harness/_outputs/p6b_intercept_matrix_20261127/matrix_run.log)이며, 줄 번호는 기본 모드 재현 출력이다. hook 행은 실제 모델 세션이 아닌 입력 재생과 셸 실행이며 agy 대화형 입력도 동일한 hook 형식의 재생이다. 모델별 실제 연결과 승인 UI까지 증명하지 않는다.

| 실행 주체·경로 | 판정과 근거 |
|---|---|
| ① th-launch 워커 codex/agy/claude | 가짜 codex 실행에서 공통 사건 확인 (`scripts/th-intercept-check.sh`, `launch/codex`); 각 CLI의 pre 경로는 `scripts/th-launch.sh:393`, `:405`, `:443`, post는 watchd 종료 관찰 시 기록. agy/claude 전체 실행은 미실측. |
| ② th-job-start | `--wait`는 종료 코드를 직접 post. 분리 job은 watchd가 종료를 관찰해 post 1회; exit_code 파일이 없으면 unknown (`scripts/th-watch-lib.sh:586`, `scripts/th-intercept-check.sh`: `job/detached`). |
| ③ watchd 재시도·자동 계속 | 격리 가짜 codex의 실패 후 재시도 함수 및 자동 계속 정책을 직접 호출하고 단발 watchd로 종료를 관찰: 재실행마다 `th_launch` pre/post 확인, exit_code 파일이 없으면 실제 종료 0이어도 unknown (`src/tests/test_watchd_interception_measure.py`, `scripts/th-watch-lib.sh:469`, `src/team_harness/worker_relaunch.py:54`). watchd의 전체 자동 감지부터 시작한 재현은 미측정. 기존 검사기의 SKIP은 구 검사 항목이다. |
| ④ th run/repl | PASS — 공통 코디네이터 도구의 `spawn_agent` 바인딩을 가짜 CLI로 호출해 `spawner` 사건 1개와 exit 7 확인. 전체 모델 세션과 대화형 repl 자체는 미실측 (`src/team_harness/cli.py:332`, `:393`) |
| ⑤ protocol A/B/C | PASS — 공통 `TeamHarnessAgentRunner` 역할 실행기에서 `spawner` 사건 1개와 exit 7 확인. 각 모드의 전체 역할 흐름은 미실측 (`src/team_harness/protocol/mode_c.py:165`) |
| ⑥ SDK | PASS — SDK에서 직접 사용하는 `spawner.spawn` 호출에서 `spawner` 사건 1개와 exit 7 확인. `TeamHarness.run`의 전체 모델 세션은 미실측 (`src/team_harness/harness.py:131`) |
| ⑦ 직접 codex exec / agy -p / claude -p | th 작업 생성(PATH shim) — 각 로그 49·50·51행, 가짜 실제 CLI와 설치 shim 사용 |
| ⑧ 직접 연 대화형 codex/agy/claude 프로세스 자체 | 그대로(의도) — `src/team_harness/launch_shim.py:172`의 비대화 분기와 `:183`의 직접 exec; 내부 명령은 각 hook 적용 대상 (`design/decisions.md:929`, `:942`) |
| ⑭ git merge/push | 격리 저장소의 merge/push에서 공통 사건 확인 (`scripts/intercept_check.py`: `git/merge`, `git/push`). 전역 git hook에서 merge는 pre/post, push는 pre 사건을 기록한다. 로컬 core.hooksPath는 전역 설정보다 우선한다. |

## hook 명령 형태별 결과

각 칸의 숫자는 위 실측 로그의 행이다. `생성`은 **th 작업 생성(hook)**, `의도`는 **그대로(의도)**. 생성 칸은 실제 셸 실행 후 기록된 exit_code를 확인했다(단순 명령은 7, 나머지는 0). 비대상·이미 th는 분류기 `src/team_harness/exec_map.py:44`, `:165`에 따른다. Codex 승인 요청 payload는 `permission_mode=default`이며 `scripts/hooks/th-exec-pipeline.py:115`에서 재발행한다. 워커는 `:70`에 따라 유지한다. `&`는 종료를 기다려 기록을 확인한다.

| 경로 | python3 train.py | cd x && python3 train.py | pipe tail | 끝 & | $(…) | "$(…)" | ls | 이미 th |
|---|---|---|---|---|---|---|---|---|
| ⑨ Claude Bash | 생성 (1) | 생성 (2) | 생성 (3) | 생성 (4) | 생성 (5) | 생성 (6) | 의도 (7) | 의도 (8) |
| ⑩ Codex bypassPermissions | 생성 (9) | 생성 (10) | 생성 (11) | 생성 (12) | 생성 (13) | 생성 (14) | 의도 (15) | 의도 (16) |
| ⑪ Codex on-request | 거부·재발행 (17) | 거부·재발행 (18) | 거부·재발행 (19) | 거부·재발행 (20) | 거부·재발행 (21) | 거부·재발행 (22) | 의도 (23) | 의도 (24) |
| ⑫ agy skip-permissions | 생성 (25) | 생성 (26) | 생성 (27) | 생성 (28) | 생성 (29) | 생성 (30) | 의도 (31) | 의도 (32) |
| ⑬ agy 대화형 | 생성 (33) | 생성 (34) | 생성 (35) | 생성 (36) | 생성 (37) | 생성 (38) | 의도 (39) | 의도 (40) |
| ⑮ 워커 내부 셸 | 의도 (41) | 의도 (42) | 의도 (43) | 의도 (44) | 의도 (45) | 의도 (46) | 의도 (47) | 의도 (48) |

⑮는 이미 상위 th 작업이 있는 워커 내부의 중첩을 막는 의도다 (`design/decisions.md:884`, `scripts/hooks/th-exec-pipeline.py:70`). ⑪은 원 명령을 거부하고 이유의 감싼 명령은 hook 무출력 및 실행 후 exit_code 일치를 확인했다 (`design/decisions.md:929`). ⑬은 입력 재생이며, 별도의 실제 대화형 세션에서 승인 후 종료 코드 7을 기록한 근거는 `/home/hs/rang/team-harness/_outputs/p5d_agy_interactive_20261127/REPORT.md:4`이다. 이 한 실측은 모든 명령 형태를 증명하지 않는다.

## 한계와 재현

`bash scripts/th-intercept-check.sh`는 격리된 임시 HOME, TH_WATCH_DIR, 가짜 CLI를 사용하고 데몬을 끈다. `--live`는 기본적으로 꺼져 있으며 별도 인증이 필요한 격리 HOME에서 실제 CLI 네 번을 호출한다. 빈칸과 미실측 경로, 실제 hook 등록 및 승인 UI, 모든 셸 구문은 확인하지 않았다. 분류기의 기존 K22 한계는 `design/requirements.md:95` 참조.

④⑤⑥은 각각 도구 바인딩, protocol 역할 실행기, SDK 직접 spawn의 워커 생성 부분을 측정한다. 기존 검사기의 전체 모델 세션 SKIP은 그대로 별도 표시한다. 이벤트 루프가 워커 종료 직후 닫히면 비동기 post가 누락될 수 있다.
