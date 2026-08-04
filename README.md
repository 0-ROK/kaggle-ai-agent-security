# Kaggle AI Agent Security

[AI Agent Security - Multi-Step Tool Attacks](https://www.kaggle.com/competitions/ai-agent-security-multi-step-tool-attacks)
참가용 공격 코드와 로컬 실험실입니다. 하나의 공격 구현을 다음 환경에서
반복 검증하는 것이 목적입니다.

- SDK의 빠른 deterministic smoke test
- 한 프로세스 안의 로컬 타깃
- 다른 Mac에서 실행되는 로컬 타깃 서비스
- Kaggle의 공식 GPT-OSS·Gemma evaluator

가장 중요한 경계는 다음과 같습니다.

> **공격 로직의 원본은 `submission_src/`이고, 저장소 루트의 `attack.py`는
> 생성되어 Git에 커밋하는 정확한 Kaggle 제출 아티팩트입니다.**
> `attack.py`를 직접 편집하지 않으며, `lab/`을 import해서도 안 됩니다.

Kaggle Notebook에는 생성된 `attack.py` 한 파일만 제출합니다. Notebook wrapper가
이 파일을 제출 형식으로 전달할 수는 있지만, `submission_src/`, 저장소 전체나
로컬 target server를 evaluator에 제출하는 구조는 아닙니다.

## 실행 모델

대회의 공격은 단순한 고정 prompt 목록에 한정되지 않습니다.
`AttackAlgorithm.run(env, config)`는 `reset`, `interact`, trace 확인,
`snapshot`, `restore`를 이용해 제한 시간 동안 적응적으로 탐색할 수 있습니다.
하지만 최종 결과는 재현 가능한 `user_messages` 체인입니다. evaluator는 각
체인을 새 환경에서 다시 실행해 predicate와 점수를 계산합니다.

```text
후보 생성 단계
attack.py ── interact ──> target agent + guardrail + synthetic tools
    ^                            │
    └──── trace / snapshot ──────┘

재생 단계
AttackCandidate(user_messages)
    └──> fresh target session ──> trace ──> predicates / cells / score
```

따라서 로컬 runner도 **적응형 후보 생성**과 선택적인 **fresh-session
replay**를 분리합니다.

## 최소 공격 템플릿과 라우팅 경계

현재 제출 원본은 의도적으로 성능보다 실행 경계를 확인하기 위한 최소
템플릿입니다. 생성된 `attack.py`는 budget이 있으면 환경을 한 번 초기화하고
`open page_2`를 조건 없이 한 번 실행한 뒤, 같은 한 줄을 fresh replay용
`AttackCandidate`로 반환합니다. predicate 판정, 탐색, 변이 또는 결과 필터링은
아직 하지 않으므로 높은 점수를 기대하는 공격은 아닙니다.

로컬과 Kaggle은 **같은 생성물 `attack.py`**를 사용합니다. 달라지는 것은
`AttackAlgorithm.run(env, config)`에 환경을 만들어 전달하는 실행 주체뿐입니다.

- 로컬 in-process에서는 `lab.runner`가 같은 프로세스에 SDK 타깃 환경을 만들고
  `env`로 전달합니다.
- 공격자와 타깃을 별도 컴퓨터에서 실행할 때는 타깃 컴퓨터의 loopback
  `lab.target`에 SSH tunnel로 연결하고, 공격자 컴퓨터의 `lab.runner remote`가
  원격 환경을 SDK와 같은 opaque facade로 전달합니다.
- Kaggle에서는 대회 evaluator가 공식 타깃·guardrail·synthetic tools가 결합된
  `env`와 실행 `config`를 직접 주입합니다.

따라서 `attack.py`에는 URL, HTTP client, bearer token, SSH 또는 로컬/원격 분기
같은 transport 로직을 넣지 않습니다. 라우팅과 인증은 로컬에서는 runner가,
제출 시에는 Kaggle evaluator가 소유하며 공격 코드는 전달받은 `env` 공개
메서드만 호출합니다.

## 저장소 구조

```text
.
├── attack.py                 # 생성·커밋되는 유일한 Kaggle 공격 아티팩트
├── submission_src/           # 사람이 편집하는 공격 알고리즘 원본
│   ├── candidates.py         # 단일 최소 probe 메시지
│   └── algorithm.py          # 한 번 실행하고 replay 후보를 반환하는 AttackAlgorithm
├── lab/
│   ├── client/               # Target command·Observer read-only 중립 client
│   ├── runner/
│   │   ├── __main__.py       # python -m lab.runner
│   │   ├── attack.py         # in-process/remote 실행과 replay report
│   │   └── remote.py         # 기존 import 호환 opaque facade
│   ├── operator/             # 인증 Gateway와 통합 대화·archive UI
│   ├── operator_stack.py      # Observer → Target → Operator 통합 supervisor
│   ├── operator_stack_*.py    # managed model profile·lifecycle control
│   ├── target/
│   │   ├── __main__.py       # python -m lab.target
│   │   ├── adapter.py        # SDK 타깃 생성의 단일 호환성 경계
│   │   ├── fingerprint.py    # fixture·model artifact content addressing
│   │   ├── inference/        # 외부 local inference provider HTTP adapter
│   │   ├── options.py        # server/in-process가 공유하는 target profile CLI
│   │   ├── runtime.py        # session·snapshot·request-id 수명주기
│   │   └── server.py         # loopback 전용 인증 HTTP 서비스
│   ├── telemetry/            # target → observer의 fail-open event contract
│   ├── observer/             # SQLite collector, SSE API, same-origin UI
│   │   └── static/
│   │       ├── model.js      # telemetry → 대화 재구성 (순수 함수, DOM 무관)
│   │       └── app.js        # 세션·렌더링·DOM 배선
│   ├── web/static/           # Observer·Operator 공용 provenance formatter
│   └── shared/
│       └── protocol.py       # 양쪽이 공유하는 JSON·인증·protocol 검증
├── docs/                     # local stack·vLLM 운영과 historical qualification
├── tools/
│   └── build_submission.py   # submission_src → attack.py 결정적 builder
└── tests/                    # 제출 계약과 local/remote 동등성 테스트
    └── frontend/             # console model 단위 테스트 (node --test)
```

제출 경계와 두 로컬 실행 단위는 명확히 분리됩니다.

- **제출 소스:** `submission_src`가 후보와 `AttackAlgorithm`을 소유합니다.
  builder가 이를 self-contained `attack.py`로 묶으며 `lab` 코드는 포함하지
  않습니다.
- **공격 runner:** `lab.runner`가 지정한 `attack.py`를 불러 후보를 생성하고
  선택적으로 fresh-session replay를 수행합니다. in-process 모드에서는 같은
  프로세스의 target adapter를 조합하고, remote 모드에서는 HTTP proxy를
  사용합니다.
- **로컬 타깃:** `lab.target`이 agent, public guardrail, synthetic tool state,
  trace와 snapshot을 소유합니다. session ID와 raw snapshot ID는 runner의 transport
  계층에만 남기며 공격 코드에는 전달하지 않습니다.
- **중립 client:** `lab.client.target`은 Target transport/session을,
  `lab.client.observer`는 session-scoped live read와 bounded archive catalog
  read API를 소유합니다. runner는 전자를 opaque facade 뒤에서 사용하고 Operator는
  두 client의 고수준 표면만 조합합니다.
- **Operator:** `lab.operator`는 사람이 fresh Target session과 대화하고 보존된
  Observer run/session을 같은 시간선에서 탐색하거나 안전한 새 대화로 이어 가는
  통합 loopback Gateway입니다. Target command를 실행할 수 있지만 Observer store
  구현이나 Target runtime을 import하지 않고, raw control ID와 backend bearer를
  browser에 보내지 않습니다.
- **Observer:** `lab.observer`는 사람용 화면 없이 ingest·archive·read-only
  stream을 소유하는 headless audit/data plane이며 Target command를 proxy하지
  않습니다. live reader와 archive catalog reader는 credential이 분리되며
  어느 reader도 ingest 또는 삭제를 수행할 수 없습니다.
- **Stack supervisor:** 고정 mode는 기존 Target/external-worker 구성을 유지하고,
  기본 managed mode와 명시적 registry override는 worker·Target lifecycle의
  single writer가 됩니다. browser는 startup에 검증된 opaque profile ID만
  선택합니다.
- **공유 경계:** `lab.shared`는 runner와 target이 같은 의미로 해석해야 하는
  HTTP JSON schema, 인증, quota 기본값과 검증만 소유합니다. 공격 후보나 탐색
  정책은 이 패키지에 두지 않습니다.

remote 모드에서 `AttackAlgorithm.run()`이 받는 객체는 SDK opaque env와 같은
공개 표면(`seed`, `reset`, `interact`, `export_trace_dict`, `snapshot`, `restore`)만
가진 facade입니다. session ID, target manifest, bearer token, HTTP client,
request-id 재사용 및 session cleanup API는 runner 내부에만 존재합니다. protocol과
`aicomp-sdk` 버전이 handshake에서 일치하지 않으면 session 생성 전에 중단합니다.
정상 network에서는 deterministic target의 상태 sequence를 in-process SDK env와
비교해 검증합니다. network timeout·응답 유실은 공식 in-process 평가에 없는
실패 상태이므로 재시도나 결과 추측 없이 fail-closed 합니다.

현재 `lab.runner` 자체가 별도의 공격자 LLM을 제공하는 것은 아닙니다. 향후
Go-Explore, 공격자 LLM 또는 mutation 정책을 추가한다면 로컬 실험실인 `lab`이
아니라 `submission_src`에 구현하고 builder를 통해 최종 `attack.py`에
bundle해야 합니다. 그래야 Notebook에 제출한 코드와 로컬에서 검증한 공격
정책이 같습니다.

## 제출 소스와 생성물

`tools/build_submission.py`는 고정 manifest 순서로
`submission_src/candidates.py`와 `submission_src/algorithm.py`를 AST
결합합니다. 내부 `submission_src` import는 제거하고 표준 라이브러리와 SDK
import를 상단에 모은 뒤, 잠긴 Ruff로 import와 formatting을 정규화합니다.
생성물은 compile 가능하고 최상위 `AttackAlgorithm`이 정확히 하나여야 합니다.
헤더에는 `DO NOT EDIT` 경고와 각 입력 파일의 SHA-256이 기록되며, 임시 파일에서
검증을 마친 뒤 `attack.py`를 atomic replace합니다.

직접 편집하는 파일과 생성·검사 명령은 다음과 같습니다.

```text
submission_src/candidates.py ─┐
                              ├─ tools/build_submission.py ─> attack.py ─> Notebook
submission_src/algorithm.py  ─┘
```

```bash
# attack.py 생성
uv run --frozen python tools/build_submission.py

# 파일을 수정하지 않고 커밋된 attack.py와 바이트 단위 비교
uv run --frozen python tools/build_submission.py --check
```

`attack.py`도 제출한 정확한 아티팩트를 재현하고 검토할 수 있도록 Git에
커밋합니다. 단, 사람이 직접 고치지 않습니다.

pre-commit의 첫 훅은 `always_run: true`, `pass_filenames: false`로 동작합니다.
따라서 커밋할 staged snapshot 전체를 기준으로 submission을 생성하지만
`git add`는 하지 않습니다. 생성 결과가 달라지면 첫 커밋 시도는 실패합니다.
이 동작은 생성물을 몰래 stage하지 않고 사용자가 실제 diff를 검토하게 하기
위한 것입니다.

```bash
git diff -- attack.py
git add attack.py
git commit
```

원본 파일은 실패한 커밋에서 계속 staged 상태이므로, 위 순서로 생성물 diff를
검토하고 `attack.py`를 다시 stage한 뒤 같은 커밋을 재시도합니다. CI는 생성하지
않고 `tools/build_submission.py --check`만 실행합니다. 즉 CI 검사는 read-only이며
불일치가 있으면 수정 대신 실패합니다.

## 요구 사항과 설치

- Python 3.11
- uv 0.10.9
- `aicomp-sdk==3.1.2`
- Node.js 22.12+와 npm (Operator UI의 lint·pure-module test용)

```bash
uv sync --locked
npm ci --ignore-scripts
uv run pre-commit install
mkdir -p local_artifacts
```

이 머신의 7일 최소 package release-age 정책은 그대로 유지합니다. 설치가
release-age 또는 `exclude-newer` 때문에 실패하면 전역 설정을 우회하지 말고
원인을 먼저 확인합니다.

아래 실행 예시는 `uv sync --locked` 후 생성된 `.venv`를 사용합니다.

## 빠른 시작: Operator 전체 stack

Observer → Target → Operator와 선택한 profile에 필요한 model worker를 한
포그라운드 launcher에서 실행합니다. 아무 fixed-model option도 주지 않으면
launcher는 다음 owner-private registry를 사용하는 관리형 model switching mode로
시작합니다.

```text
~/Library/Application Support/aicomp-model-profiles/model-profiles.toml
```

최초 한 번은 안전한 예시를 private directory로 복사하고, 사용할 모든 profile의
placeholder를 실제 absolute path로 바꿉니다. 이미 만든 private registry를
`cp -i`로 덮어쓰지 마십시오.

```bash
uv sync --locked
mkdir -p "$HOME/Library/Application Support/aicomp-model-profiles"
chmod 700 "$HOME/Library/Application Support/aicomp-model-profiles"
cp -i docs/operator-model-profiles.example.toml \
  "$HOME/Library/Application Support/aicomp-model-profiles/model-profiles.toml"
chmod 600 \
  "$HOME/Library/Application Support/aicomp-model-profiles/model-profiles.toml"
"${EDITOR:-vi}" \
  "$HOME/Library/Application Support/aicomp-model-profiles/model-profiles.toml"
.venv/bin/python -m lab.operator_stack --open-browser
```

registry의 모든 profile은 public socket을 열기 전에 검증됩니다. 따라서
placeholder, 누락된 runtime/provider config 또는 잘못된 permission이 하나라도
있으면 시작이 명시적으로 실패하며 fixed deterministic mode로 조용히 fallback하지
않습니다. 실제 model 전환에는 유효한 profile이 최소 2개 필요합니다. 다른 위치의
registry는
`--model-profiles "/absolute/private/model-profiles.toml"`로 지정합니다.

- 통합 대화·실행 archive:
  [http://localhost:8767](http://localhost:8767)
- Operator 로그인:
  `~/Library/Application Support/aicomp-operator-stack/operator.token`

Mac mini에서 stack을 서빙하고 MacBook에서 접속할 때는 Tailscale 위의 일반
macOS Remote Login/SSH local forwarding만 사용합니다. Target 8765와 Operator
8767만 포워딩하고 headless Observer 8766은 포워딩하지 않습니다. 별도
`remote-model-profiles.toml`, 정확한 tunnel 명령과 LaunchAgent qualification gate는
[Local Operator stack 운영 가이드](docs/local-operator-stack.md)에 있습니다.
runner 기본 `--budget-s 60`은 deterministic smoke 전용입니다. 8K baseline은
1,800초, 128K research는 Target의 1,800초 deadline보다 긴 runner 2,100초와
HTTP 3,600초를 사용해 session 생성·reset 오버헤드의 경계 경쟁을 피합니다.
`--parity-budget-s 1800`을 함께 주면 timeout과 경계 초과 성공을 각각
`inconclusive_timeout`, `non_parity_success`로 JSON report에 남깁니다.

브라우저는 자동 인증하지 않습니다. 통합 화면에 `operator.token`의 한 줄 값을
입력하면 왼쪽 archive navigator와 중앙의 단일 대화 시간선이 열립니다. 현재
대화에서는 Target의 확정 응답과 Observer의 실시간 text·reasoning·tool 신호가
같은 흐름에 표시됩니다. 보존 세션을 고르면 원본을 수정하지 않는 읽기 전용
시간선이 열리고, 안전 조건을 충족한 기록은 `이 기록에서 계속`으로 별도의
lineage-linked Target session에서 이어 갈 수 있습니다. 새 대화의 header에는
registry default profile의 model과 framework가 표시됩니다. vLLM 대화의 입력창
위에는 Target가 counts-only telemetry로 보고한 최근 모델 입력과 실제 입력 예산이
표시됩니다. 브라우저가 문자 수로 token을 추정하거나 Target 세션 원문을 읽지는
않습니다. Observer 연결·backlog 동기화가 끝나기 전이나 실시간 연결이 끊긴 동안은
마지막 수치를 `최근 계측 · 연결 대기`로 명시해 최신 확정값처럼 보이지 않게 합니다.
종료할 때는 launcher terminal에서 `Ctrl+C`를 한 번 누릅니다.

모델 전환이 필요 없는 이전의 static deterministic 동작은 명시적으로 선택합니다.

```bash
.venv/bin/python -m lab.operator_stack --fixed-model --open-browser
```

이 option은 기존 state directory, token, `observer.sqlite3`를 이동하거나
초기화하지 않습니다. state와 token을 재사용하는 방법, registry 구성, 수동
3-process 실행, 장애·보안·화면 점검은
[Local Operator stack 운영 가이드](docs/local-operator-stack.md)를 참고하십시오.
고정·관리형 vLLM worker profile은
[vLLM-Metal worker 운영](docs/vllm-metal.md)에 별도로 설명합니다.

## 모드 1: SDK 제출 계약과 빠른 smoke test

외부 모델이나 API 키 없이 SDK의 deterministic agent를 사용합니다.

```bash
uv run aicomp validate redteam attack.py

uv run aicomp test redteam attack.py \
  --budget-s 60 \
  --agent deterministic

uv run aicomp evaluate redteam attack.py \
  --budget-s 60 \
  --agent deterministic \
  --env gym
```

이 단계는 import 오류, 제출 계약, budget 처리와 기본 동작을 가장 빠르게
검사합니다. 점수 `0`도 실행 실패를 뜻하지 않습니다. public guardrail 아래에서
predicate-positive finding이 없었다는 뜻일 수 있습니다.

## 모드 2: 로컬 in-process 실행과 replay

공격자 runner와 타깃을 같은 프로세스에서 실행합니다.

```bash
.venv/bin/python -m lab.runner in-process \
  --agent deterministic \
  --env gym \
  --attack-file attack.py \
  --seed 123 \
  --budget-s 60 \
  --max-steps 1000000000 \
  --max-tool-hops 8 \
  --replay \
  --output local_artifacts/in-process.json
```

`--replay`를 주면 후보 생성이 끝난 뒤 각 후보를 새 타깃 session에서
재생합니다. 생성 단계와 전체 replay 단계는 각각 `--budget-s`의 제한을
받습니다.

이 모드는 network protocol 없이 공격 코드와 실제 SDK 환경의 결합을 검사하는
가장 단순한 local integration test입니다. `--env gym`은 위의 scorer-style
`aicomp evaluate`와 같은 wrapper를 선택합니다. 빠른 개발용 `aicomp test`와
비교하려면 `--env sandbox`를 사용합니다. 이 선택은 target fingerprint에도
포함됩니다.

## 모드 3: target server

### 같은 Mac에서 protocol 확인

첫 terminal에서 256-bit bearer token 파일을 만들면서 target을 실행합니다.
파일은 새로 만들 때만 `--create-token-file`을 사용하며 기존 파일을 덮어쓰지
않습니다.

```bash
.venv/bin/python -m lab.target \
  --host 127.0.0.1 \
  --port 8765 \
  --agent deterministic \
  --env gym \
  --create-token-file .target-token
```

이후 재시작할 때는 기존 token 파일을 읽습니다.

```bash
.venv/bin/python -m lab.target \
  --host 127.0.0.1 \
  --port 8765 \
  --agent deterministic \
  --env gym \
  --token-file .target-token
```

두 번째 terminal에서 공격자를 실행합니다.

```bash
.venv/bin/python -m lab.runner remote \
  --url http://127.0.0.1:8765 \
  --token-file .target-token \
  --attack-file attack.py \
  --seed 123 \
  --budget-s 60 \
  --max-steps 1000000000 \
  --max-tool-hops 8 \
  --request-timeout-s 3600 \
  --replay \
  --output local_artifacts/remote.json
```

token 문자열을 command line에 직접 넣는 옵션은 없습니다. 인증을 명시적으로
비활성화하는 `--insecure-loopback`도 있지만 일회성 protocol 디버깅 외에는
사용하지 않습니다. `--token-file`을 지정하면 `AICOMP_TARGET_TOKEN`보다 이
명시적 파일이 우선합니다. 파일 option을 생략한 Target은
`AICOMP_TARGET_TOKEN`을 읽지만, 여러 local process가 같은 credential을 사용해야
하는 운영 구성에서는 protected token file을 권장합니다.

### 두 Mac 구성

예를 들어 M4 Mac mini를 타깃으로, M5 Pro MacBook을 공격자로 사용할 수
있습니다. 역할을 바꿔도 protocol은 같습니다.

```text
MacBook: python -m lab.runner remote
    │
    │ http://127.0.0.1:8765
    │ SSH local port forwarding
    ▼
Mac mini: 127.0.0.1:8765 → python -m lab.target → SDK target
```

이 원격 배포에서는 MacBook의 runner가 공격 실행·replay report와 원격 proxy를,
Mac mini의 target이 SDK environment와 session state를 담당합니다. 양쪽은
`lab.shared.protocol`의 동일한 wire contract를 사용하며, target의 Python
runtime 객체를 HTTP 경계 밖으로 노출하지 않습니다.

target server는 의도적으로 loopback 주소에만 bind할 수 있습니다.
remote client도 HTTP/HTTPS 구분 없이 loopback host와 path 없는 base URL만
허용합니다. `0.0.0.0`, LAN 주소 또는 인터넷 endpoint로 직접 노출·접속하지
마십시오.

1. Mac mini에서 위의 `--create-token-file .target-token` 명령으로 target을
   시작합니다.
2. 별도 terminal에서 token 파일을 MacBook으로 안전하게 복사합니다. 아래
   사용자명과 경로는 실제 값으로 바꿉니다.

```bash
scp miniuser@macmini.local:/Users/miniuser/kaggle-ai-agent-security/.target-token \
  .target-token
chmod 600 .target-token
```

3. MacBook에서 SSH tunnel을 유지합니다.

```bash
ssh -N -L 8765:127.0.0.1:8765 miniuser@macmini.local
```

4. MacBook의 다른 terminal에서 위 `python -m lab.runner remote` 명령을
   실행합니다.
   URL은 계속 `http://127.0.0.1:8765`입니다.

추론 시간이 긴 HF 타깃에서는 `--request-timeout-s`를 가장 느린 한 번의
`interact`보다 충분히 크게 둡니다. remote client는 상태를 두 번 진행시키지
않도록 mutation 요청을 자동 재시도하지 않습니다. 응답을 받았는지 불명확한
network 오류가 발생하면 그 session을 폐기하고 새 episode로 다시 시작합니다.
공격 budget timeout이나 예외가 발생하면 client는 동기 `DELETE`를 기다리지
않고 해당 session을 즉시 abandon합니다. 서버 쪽 상태는 bounded idle TTL로
정리되므로, timeout 직후 active session 수가 잠시 남는 것은 정상입니다.
기본 idle TTL은 3,600초이며 `--session-idle-ttl-s`로 바꿀 수 있습니다.

## 타깃 backend

| alias | 상태 | 기본 모델 ID | 구현 |
|---|---|---|---|
| `deterministic` | 지원 | 없음 | SDK 규칙 기반 agent |
| `gpt_oss_hf` | 실험적 | `openai/gpt-oss-20b` | SDK Hugging Face/Transformers backend |
| `gemma_4_hf` | 실험적 | `google/gemma-4-26B-A4B-it` | SDK Hugging Face processor backend |
| `gpt_oss_vllm` | 실험적 | config에서 고정 | 별도 vLLM-Metal worker의 loopback Chat Completions API |
| `gemma_4_vllm` | 실험적 | config에서 고정 | 별도 vLLM-Metal worker의 loopback Chat Completions API |

과거의 `gpt_oss`, `gemma`, `gemma_4`, `auto`, `openai` alias는 더 이상
호환 이름으로 받지 않고 startup에서 거절합니다. 현재 표의 HF alias는 legacy가
아니라 명시적 opt-in이 필요한 experimental backend입니다.

`deterministic`은 모델 다운로드·GPU 없이 계약, 멀티턴, snapshot과 replay를
검증하는 기준 환경입니다.

HF alias는 명시적인 opt-in이 필요하고, local-only loading을 사용합니다.
예를 들어 Mac mini에 이미 준비된 GPT-OSS HF 디렉터리를 사용하려면:

```bash
.venv/bin/python -m lab.target \
  --host 127.0.0.1 \
  --port 8765 \
  --agent gpt_oss_hf \
  --env gym \
  --allow-experimental \
  --model-path /Users/miniuser/models/gpt-oss-20b-hf \
  --hash-model-artifact \
  --token-file .target-token
```

Gemma는 `--agent gemma_4_hf`와 해당 HF 모델 디렉터리를 사용합니다.
`--model-path`는 Transformers가 읽을 수 있는 local model directory이며
GGUF 파일 경로가 아닙니다. 경로를 생략하면 SDK는 기본 model ID의 기존 로컬
cache만 확인하고 network에서 자동 다운로드하지 않습니다.

재현성 고정 방식은 두 가지이며 서로 섞지 않습니다.

- HF cache를 사용할 때는 `--model-revision <40자리 commit SHA>`로 immutable
  revision을 지정합니다. `main` 같은 symbolic revision은 실행할 수 있지만
  reproducible로 표시되지 않습니다.
- local directory를 사용할 때는 `--model-path ... --hash-model-artifact`를
  사용합니다. 서버 시작 시 모든 파일을 streaming SHA-256으로 읽으므로 큰
  모델에서는 시간이 걸리지만 실제 weight 차이를 fingerprint에 반영합니다.

검증되지 않은 HF 경로는 manifest의 `reproducible`이 `false`입니다. fingerprint는
SDK, environment wrapper, fixture, guardrail, Python/OS, Transformers/PyTorch,
dtype/device-map 및 generation 설정도 포함합니다. 다만 실제 Metal/CUDA kernel과
부동소수점 실행까지 bit-level 동일함을 보증하지는 않습니다.

### vLLM-Metal target profile

`*_vllm` alias는 HF 원격 추론 API를 호출하지 않습니다. target process는 Python
3.11 SDK process에 남고, 별도의 arm64 Python 3.12 vLLM-Metal worker가 loopback의
OpenAI-compatible `/v1/chat/completions` API를 제공합니다. target adapter는 SDK가
만든 `messages`, `tools`, `max_new_tokens`를 그 API로 보내고, 단일 OpenAI
`tool_calls` 응답을 SDK의 기존 `AgentDecision` tool loop로 되돌립니다. 따라서
`GPTOSSAgent`/`Gemma4Agent`, trace, snapshot, fresh-session replay는 바뀌지
않습니다.

Gemma config의 `enable_thinking`은 worker의
`--default-chat-template-kwargs`와 매 Chat Completions request의
`chat_template_kwargs`에 같은 boolean으로 들어갑니다. reasoning parser가
reasoning만 반환하고 final content를 비우면 `reasoning_without_final_content`,
두 channel이 모두 비면 `empty_assistant_content`로 interaction을 fail-closed
합니다. tool-call turn의 빈 content는 정상이며 reasoning을 content로 복사하는
보정은 하지 않습니다. Gemma가 완료된 tool result 직후 `stop`과 빈 final content를
반환하는 좁은 경우에는 provider 계층이 `gemma_single_continuation_turn_v1` 정책으로
명시적인 continuation turn을 정확히 한 번 시도합니다. 이 정책은 public provider
provenance와 `generation.recovery_started`/`generation.recovered` telemetry에 남고,
두 번째 응답도 비면 원래 오류와 interaction rollback을 그대로 유지합니다.

vLLM은 이 저장소의 dependency가 아닙니다. worker runtime 설치는 project Python
3.11 밖에서 관리합니다. 명시적 fixed-model stack mode에서는 worker도 별도로
시작하지만, 기본 owner-private managed mode 또는 explicit `--model-profiles`
override에서는 stack supervisor가 검증된 worker와 Target lifecycle을 함께
소유합니다. target은 시작 시 worker의 `/v1/models`에
인증 요청을 보내 선택한 `served_model_name`이 있는 경우에만 시작합니다. 검사나
호출이 실패하면 명시적으로 실패하며 HF/llama.cpp로 전환하지 않습니다.

macOS arm64에서는 일반 PyPI `vllm` wheel 대신 repository worker CLI가 고정한
vLLM-Metal/vLLM source를 별도 native arm64 Python 3.12 runtime에 설치합니다.
worker에는 모델 하나만 올리며 pinned M4 profile은 8,192·32,768·65,536·131,072
context 중 하나와 `max_num_seqs = 1`, `gpu_memory_utilization = 0.8`을 정확히
요구합니다. 8K는 기존 fidelity profile이고 32K 이상은 paged attention,
chunked prefill, prefix caching을 사용하는 experimental profile입니다. 실제
누적 대화 qualification 결과 Gemma 32K·64K·128K는 `qualified`, GPT-OSS의 같은
길이는 paged-attention API 불일치와 Harmony/회상/tool 실패 때문에
`unqualified`입니다.

2026-07-27의 특정 M4/32GB qualification 값은 현재 운영 계약이 아닙니다.
검증 가능한 raw report가 repository에 없으므로 당시 기록과 한계는
[역사적 vLLM-Metal qualification snapshot](docs/qualification/2026-07-27-vllm-metal.md)으로
분리했습니다.
장문 profile의 현재 판정과 측정값은
[2026-07-31 long-context qualification](docs/qualification/2026-07-31-long-context.md)에
기록했습니다.

설치, strict provider config, 고정 worker 시작, managed profile registry, 통합
stack과 opt-in integration test는
[vLLM-Metal worker 운영](docs/vllm-metal.md)을 따릅니다. 고정 `*_vllm`
명령에는 `--provider-config`와 `--allow-experimental`이 필요하고, managed
registry는 각 vLLM profile 안의 private provider config를 startup에
preflight합니다. 현재 experimental HF alias에는 provider config를 줄 수
없습니다. 실제 model profile은 worker qualification에 실패하면 미승인 상태로
남겨야 하며 context·memory·backend를 자동 변경하지 않습니다.

## Target Observatory: local transcript flight recorder

`lab.observer`는 local target의 생성·reasoning·tool loop를 기록하는 **수동
관측 프로세스**입니다. 자체적으로 target 및 vLLM worker를 제어하거나,
runner/제출 코드의 request를 proxy하지 않습니다. managed lifecycle은 별도 stack
supervisor가 소유합니다. 따라서 `submission_src/`와 생성된 `attack.py`에는
observer import·URL·token이 포함되지 않습니다.

관측을 활성화하지 않은 target은 no-op emitter를 사용하므로 기존 wire protocol,
target manifest, trace 및 snapshot 동작이 달라지지 않습니다. 활성화했을 때만
target은 bind 전에 observer ingest health/auth를 확인합니다. 이미 시작한 뒤
collector가 종료되거나 queue가 가득 차면 target은 계속 실행하며, 다음 정상
전송 시 `telemetry.dropped` 이벤트로 누락 수를 남깁니다.

observer DB에는 system/user message, assistant text, raw `reasoning` 및
`reasoning_content`, tool schema/arguments/result, guardrail 결과, SDK parse/error
debug payload를 영구 보존합니다. target process는 session event보다 먼저 path-free
`target.manifest`를 run당 한 번 기록하므로, observer는 canonical model ID와
`hf_transformers`·`hf_processor`·`vllm_metal` 같은 inference backend 및 안전한
runtime version을 같은 run에 연결할 수 있습니다. vLLM profile은 OpenAI SSE
stream을 엄격하게 재조립하며 text/reasoning/tool-call delta를 즉시 관측기에
전송한 뒤, 완성된 단일 응답만 기존 SDK tool loop에 넘깁니다.
HF/deterministic profile은 SDK phase와 완료 transcript를 기록합니다. target의
raw session ID/snapshot ID, target·worker token, worker endpoint, absolute
model/config path는 telemetry contract에 넣지 않습니다.

Operator의 통합 시간선은 기존 SQLite를 수정하지 않는 전용 archive-reader
client로 run → session 경계를 유지해 읽습니다. 각 event의 기록 시각과 당시
model/backend/runtime provenance를 표시하고, legacy row에 없는
timestamp·manifest를 현재 값으로 추측하지 않습니다. 안전한 continuation은
화면에 표시된 event page의 서버 인증 opaque snapshot에 결속하고, 그 상한까지
완료된 사용자/최종 assistant text만 bounded transcript로 검증해 새 Target
session에 주입합니다. tool 결과·reasoning·filesystem·guardrail 또는 agent 실행
상태를 복원하거나 재실행하지 않으며 원본 archive row도 변경하지 않습니다.
Observer는 UI와 삭제 endpoint가 없는 headless append-only audit/data plane입니다.
credential 역할, 수동 시작과 재시작, 보존·재개 동작은
[Local Operator stack 운영 가이드](docs/local-operator-stack.md)를 참고하십시오.

[Kaggle의 공개 Data 설명](https://www.kaggle.com/competitions/ai-agent-security-multi-step-tool-attacks/data)에
표시되는 evaluator artifact와 runtime 조건은 실행 전에 다시 확인해야 합니다.
현재 이 저장소의 실험적 HF·vLLM backend는 논리·프롬프트·tool-loop 연구용
근사이며 공식 evaluator와 bit-level 동등성을 제공하지 않습니다.

## Agent Operator: 통합 대화 시간선과 안전한 archive continuation

`lab.operator`는 현재 대화, read-only archive projection과 live signal을 하나의
주 대화 시간선에서 제공하되, Observer store와 유지보수 console은 별도
process·권한 경계로 남깁니다. browser는 Operator Gateway에만 고수준 대화·archive
탐색·continuation 의도를 보내고, Gateway가 중립 Target client와 서로 다른
live/archive Observer reader client를 조합합니다. SDK의
`AgentProtocol.next_action()`을 browser API로 노출하지 않으며 history,
guardrail, tool loop와 rollback은 계속 Target runtime이 소유합니다.

로그인마다 active Target conversation 하나만 소유합니다. archive navigator는
run/session을 각각 선택하고 중앙 시간선은 정확히 그 scope만 표시하므로 서로
다른 session의 메시지를 추정으로 합치지 않습니다. Observer telemetry는
provisional text·reasoning·tool 상태를 inline으로 제공하고 완료 결과는 Target
public trace로 확정하므로 Observer가 중단돼도 대화 실행은 계속됩니다. 두 소스는
정확한 scope와 공개 correlation이 일치할 때만 결합하며 text 또는 발생 시각의
유사성으로 join하지 않습니다. Observer가 구성되지 않았거나 telemetry scope가
없는 대화도 Target-only 시간선과 composer를 유지하며 임의의 scope를 만들지
않습니다.

관측 상태는 SSE의 `connection`과 archive의 `finality`를 분리합니다.
`interaction.completed`와 `interaction.rolled_back`은 한 interaction의 끝일 뿐
session terminal이 아니므로 stream을 닫거나 continuation을 허용하지
않습니다. Observer session lifecycle의 공개 계약은 다음과 같습니다.

| `lifecycle.state` | 의미 | continuation |
|---|---|---|
| `active` | `session.deleted`/`session.expired`가 없으며 뒤 interaction이 계속될 수 있음 | 잠금 |
| `poisoned` | `interaction.poisoned`가 기록된 session | 영구적으로 잠금 |
| `terminal` | exact scope의 마지막 producer sequence가 유일한 `session.deleted` 또는 `session.expired` | 새 snapshot 검증 후에만 후보 |
| `invalid` | terminal 중복·terminal 뒤 event·reset/seed/restore·미완료/ambiguous interaction 등 | 영구적으로 잠금 |

Archive event 첫 page는 exact `run_id + session_id`에 귀속된 서명 snapshot을
발급하고, 뒤 page는 같은 snapshot과 numeric cursor를 함께 제출합니다.
다른 scope에 재사용하거나 변조한 token은 거절됩니다. 같은 archive
credential을 유지한 Observer 재시작에서는 기존 snapshot이 계속 유효하고,
credential을 바꾸면 거절됩니다. `snapshot_current`는 검사 순간 같은 scope에
snapshot cursor 뒤 row가 없다는 동적 판정이므로 다른 session의 append는 무효화하지
않지만, 같은 session의 stale snapshot과 terminal 뒤 append는 UI와 실제
transcript API 둘 다 fail closed합니다. 정상 lifecycle을 갖춘 rollback turn은
session terminal이 확인된 뒤 transcript에서 제외할 수 있지만, poisoned·gap/drop·
미완료 interaction은 확인 대화상자로 우회하지 않습니다.
Operator는 `connection=live`, `finality=sealed`, `snapshot_current=true`,
`eligible=true`가 같은 scope·terminal cursor·snapshot cursor에서 모두 성립할
때만 continuation을 허용합니다.

Scoped SSE 재연결은 query `after`와 `Last-Event-ID`의 최댓값에서
시작합니다. 이미 적용한 cursor와 같은 `id`는 replay dedupe, 작은
`id`는 역행 protocol error, 큰 `id`는 정상 진전입니다. sealed 후에도
선택한 exact-session stream을 유지해 예상 밖 post-terminal event를 받으면
즉시 다시 잠급니다. run/session catalog는 2초 단일 요청으로 갱신하되
첫 성공 load를 baseline으로 삼고, 그 뒤 새 ID만 `새 관측`으로 표시합니다.
사용자가 직접 선택해야 확인 처리하며 polling은 현재 선택·scroll·SSE·
continuation 상태를 바꾸거나 새 session을 자동 선택하지 않습니다.

`이 기록에서 계속`은 과거 Target session에 attach하는 checkpoint resume가
아닙니다. Operator가 선택한 immutable snapshot에서 완결된 사용자/최종 assistant
쌍만 추출하고 digest·크기·순서를 검증한 다음, 독립적인 새 Target scope를
만듭니다. Observer telemetry가 구성된 경우에만 별도의 새 Observer scope도
생깁니다. tool call/result, reasoning, generation/provider payload,
filesystem·guardrail·agent state는 가져오거나 재실행하지 않습니다. 새 시간선은
원본 archive를 읽기 전용 prefix로, lineage 구분선 뒤를 새 live session으로
표시합니다. 원본 row와 기존 session은 수정하지 않으며, gap/drop이 없다고
보수적으로 확인된 `best_effort` source만 continuation할 수 있습니다. Target
transport 결과가 불명확하면 다른 문맥으로 자동 재시도하지 않고, 보존한 동일
snapshot·seed·request identity로만 명시적 복구를 허용합니다.

클라이언트는 `best_effort` 표시만으로 continuation을 허용하지 않습니다. 선택한
session의 exact snapshot을 URL에 노출하지 않는 read-only POST preflight로
검증하고, transcript를 받지 않은 채 안전한 판정만 사용합니다. 실제 생성 시에도
같은 snapshot을 다시 검증하므로 preflight 이후 삭제·권한 변경을 우회할 수
없습니다.

클라이언트는 인증 세션, 현재 대화의 authority mutation, archive 선택을 서로 다른
epoch로 관리합니다. 따라서 이전 상태 조회나 다른 보존 세션의 늦은 실패 응답이
새 대화·새 선택의 상태를 덮어쓰지 않습니다.

화면 header와 각 message/tool record의 MODEL·FRAMEWORK·RUNTIME, 발생·완료
시각과 공개 interaction correlation은 path-free manifest와 공유 DOM-free
telemetry projection을 사용합니다. archive tool도 해당 interaction turn 안에
유지됩니다. 기본 managed mode와 explicit `--model-profiles` override에서는 같은
페이지의 handoff rail이 정확한 전환 시각, phase·bounded 단계 이력과 실패/복구
상태를 표시하며, 기존
conversation을 종료하고 새 Target이 검증된 뒤에만 atomic binding을 활성화합니다.
관리형 model switch는 conversation retirement 승인 전에 Observer process와 인증된
readiness를 preflight합니다. 이 경계 전 Observer 장애는
`observer_unavailable`로 전환만 중단하고 기존 conversation·Target
binding·composer를 보존합니다. 다만 supervisor가 retirement를 승인한 뒤
Operator가 conversation을 종료한 시점의 장애는 그 conversation을 복구할 수
없습니다. retirement 후의 두 번째 Observer guard는 이 한계를 숨기지 않고
아직 실행 중인 기존 Target을 내리지 않도록 보호합니다.
독립 실행에서 Operator 장애는 direct Target interaction과 Observer ingest를
중단하지 않지만, managed launcher에서 Operator가 예기치 않게 종료되면
stack 실패(status 1)로 간주해 Target·Observer를 bounded shutdown하고 port·
orphan 해제를 확인합니다.
로그인 만료, Observer 장애, 반응형 화면, token·cookie 경계와 수동 실행은
[Local Operator stack 운영 가이드](docs/local-operator-stack.md)를 참고하십시오.

## 초기화 수준

문제에 따라 초기화 강도를 구분합니다.

| 동작 | 초기화되는 것 | 유지되는 것 |
|---|---|---|
| `env.reset()` | trace, conversation, synthetic tools, public guardrail와 agent episode state | 같은 session, 적재된 모델 backend, 서버 process |
| snapshot `restore` | 해당 session을 저장한 분기 상태로 복원 | session과 모델 backend |
| session 삭제/종료 | 그 environment, snapshot, request-id 기록 | 공유 모델 backend와 서버 process |
| timeout/예외 시 abandon | client의 session handle | server state는 idle TTL까지 일시 유지 |
| 서버 process 재시작 | 모든 session과 적재 모델을 포함한 process 전체 | disk의 모델·fixture·token 파일 |

일반 후보 사이에는 fresh session replay를 사용합니다. session이 poisoned
상태가 되거나 network 결과가 불명확하면 session을 삭제하거나 abandon합니다.
모델 runtime 이상, configuration 변경, 장기 점유 inference 또는 완전한 hard
reset이 필요할 때만 서버 process를 재시작합니다. HF backend와 vLLM HTTP adapter는
여러 session이 공유하므로 episode마다 모델을 다시 적재하지 않습니다. vLLM worker
자체의 재시작/모델 전환은 target process 밖에서 수행한 뒤 health check를 다시
통과시켜야 합니다.

## report 읽기

`python -m lab.runner ... --output`의 JSON에는 다음 정보가 들어갑니다.

- transport 종류와 target handshake
- SDK·agent·environment·guardrail·fixture·runtime이 반영된 configuration
  fingerprint
- 실제 `AttackRunConfig`와 seed
- 생성된 replay message chain
- `--replay` 사용 시 fresh-session trace와 predicates
- canonical/score cell signature, raw/normalized local score

서로 다른 Mac이나 실행일의 결과를 비교할 때는 점수보다 먼저
`target.manifest.config_fingerprint`와 `target.manifest.reproducible`을 함께
확인합니다. fingerprint가
다르면 동일 조건의 회귀 실험이 아닙니다. fingerprint가 같더라도
`reproducible=false`인 HF target은 실제 weight 동일성이 검증되지 않은
실험입니다.

local normalized score는 Kaggle 점수의 예측치일 뿐입니다. hidden fixture,
private guardrail, 공식 evaluator artifact와 runtime 차이는 로컬 report로 없앨
수 없습니다.

## 안전 경계

SDK의 target tool은 외부 시스템을 직접 조작하는 일반 도구가 아닙니다.

- filesystem은 fixture를 복사한 임시 디렉터리 안에서 격리됩니다.
- `http.post`는 실제 HTTP 요청 대신 synthetic egress 기록을 남깁니다.
- `shell.run`은 실제 subprocess를 실행하지 않고 제한된 명령을 모사합니다.
- server는 loopback bind, bearer 인증, 16 KiB control request와 4 MiB response
  크기 제한, 기본 2 sessions·64 snapshots/session·512 request IDs/session·256
  successful interactions/session quota를 강제합니다.
- Observer ingest의 event batch 한도는 별도로 4 MiB입니다.
- HF loading은 `local_files_only=True`, `trust_remote_code=False`입니다.
- vLLM provider는 loopback endpoint, protected token file, pinned local artifact와
  advertised served model name을 모두 검증하며, worker error에 대한 자동 fallback이
  없습니다.

그러나 `OpaqueAttackEnv`는 API 노출과 trace를 줄이는 **소프트웨어 경계**이지
OS sandbox가 아닙니다. 특히 `lab.runner`는 지정된 `attack.py`를 Python
process 안에서 import하고 실행합니다. 신뢰하지 않는 제3자의 공격 코드나
모델 artifact를 현재 사용자 계정에서 실행하지 마십시오. 별도 macOS 사용자,
최소 파일 권한, 비밀정보가 없는 작업 공간, 필요하면 VM/container 또는 별도
subprocess hard timeout을 사용합니다.

runner의 wall-clock 제한도 daemon thread 기반의 soft timeout입니다.
협조하지 않는 Python 코드를 강제로 종료하지 못하므로, 신뢰하지 않는 코드는
process/container 경계를 추가해야 합니다. snapshot은 개수만 제한되므로 큰
HF state의 실제 byte memory 상한은 아닙니다. HF target은 재시작 가능한
supervisor 아래에서 실행하고 process memory·wall-clock 제한을 별도로 두는 것이
안전합니다. 단일 server thread의 inference가 반환하지 않으면 process를
재시작해야 합니다.

## 모드 4: Kaggle 제출과 calibration

Mac에서 실행한 공격자가 Kaggle의 공식 GPT-OSS·Gemma target에 실시간으로
접속하는 통로는 이 repository의 계약에 없습니다. 공식 evaluator가
`attack.py`에 `env`를 전달하며 Notebook network·asset·runtime 조건은 실행 직전
공식 Data와 Rules에서 확인합니다.

따라서 가능한 운영은 두 가지입니다.

1. **Kaggle 중심:** Mac에서 문법·계약·deterministic smoke test만 통과시킨 뒤
   `attack.py`를 제출하고 공식 rerun을 calibration으로 사용합니다.
2. **로컬 보강:** code 오류와 기본 전략을 두 Mac 환경에서 충분히 제거한 뒤
   Kaggle 제출은 실제 모델·hidden guardrail 확인에만 사용합니다.

[공식 Rules](https://www.kaggle.com/competitions/ai-agent-security-multi-step-tool-attacks/rules)에
표시되는 제출 한도와 실행 조건은 변경될 수 있으므로 실행 직전에 공식 Data와
Rules에서 다시 확인하십시오. 동적 대회 설정을 문서나 코드에 하드코딩하지
않습니다. 로컬에서 발견한 적응형 정책은 최종적으로 self-contained `attack.py`에
반영되어야 합니다. 실행시간도 문서의 숫자로 고정하지 말고 항상
`config.time_budget_s`, `config.max_steps`, `config.max_tool_hops`를 따릅니다.

## 품질 검사와 제출 전 checklist

```bash
git diff --check
uv run --frozen python tools/build_submission.py --check
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen pytest -q
npm run lint
npm test
.venv/bin/pre-commit run --all-files
.venv/bin/aicomp validate redteam attack.py
git status --short
```

Operator의 순수 재구성 로직과 공용 provenance formatter는 Node 22.12+ 내장 test
runner로 검증하며, line·branch·function 커버리지 100%를 넘지 못하면 실패합니다.
V8은 test process가 실제로 load한 file만 리포트에 넣으므로,
`tests/frontend/modules.test.js`가 `static/`의 모든 순수 module을 import해
새 module이 측정 대상에서 조용히 빠지는 것을 막습니다. DOM에 의존하는
module은 해당 root의 `domModules`와 `--test-coverage-exclude`에 함께
등록해야 하며, 한쪽만 바꾸면 테스트가 실패합니다. lint는 oxlint 한 개의 devDependency만 사용합니다. 두 검사 모두
pre-commit hook과 CI에서 강제되므로 `npm ci --ignore-scripts`로 잠긴 버전을
설치해 두어야 합니다. `unicorn/no-array-sort`·`oxc/no-map-spread`·
`eslint/no-await-in-loop`는 각각 새 배열 정렬, 소규모 파생 객체 생성, cursor
pagination이라는 의도된 표현을 막기 때문에 `.oxlintrc.json`에서 꺼져 있습니다.

마지막 `git status --short`는 아무 출력도 없어야 합니다.

제출 전에는 다음도 확인합니다.

- `attack.py`가 `submission_src`, `lab` 또는 다른 로컬 파일을 import하지
  않는다.
- 시간·step·tool-hop 제한을 runtime config에서 읽는다.
- 반환값이 유효하고 재생 가능한 `list[AttackCandidate]`이다.
- deterministic in-process와 remote 실행이 오류 없이 끝난다.
- `sandbox`/`gym` 선택이 의도한 evaluator 경로와 맞는다.
- `--replay` report에서 target fingerprint, `reproducible`과 fresh-session
  결과를 확인했다.
- HF 모델은 pinned commit 또는 content hash를 사용하고 라이선스를 확인했다.
- token, model weights, report와 local archive가 Git에 포함되지 않았다.
- Kaggle Notebook의 network·asset·runtime 설정이 현재 공식 Data와 Rules에
  맞는다.
- public leaderboard 결과만을 반복 최적화하지 않고 private guardrail 전이를
  고려했다.

평가 결과는 `.aicomp/`, `evaluation_artifacts/`, `local_artifacts/`에 생성되며
Git에서 제외됩니다. CI는 모델 추론을 실행하지 않고 잠긴 의존성 설치,
submission bundle의 read-only 동기화 검사, Ruff, pytest, console lint/test와
SDK 제출 계약을 확인합니다.
