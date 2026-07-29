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

## 저장소 구조

```text
.
├── attack.py                 # 생성·커밋되는 유일한 Kaggle 공격 아티팩트
├── submission_src/           # 사람이 편집하는 공격 알고리즘 원본
│   ├── candidates.py         # 13개 baseline prompt와 replay 검증
│   └── algorithm.py          # budget-aware AttackAlgorithm
├── lab/
│   ├── client/               # Target command·Observer read-only 중립 client
│   ├── runner/
│   │   ├── __main__.py       # python -m lab.runner
│   │   ├── attack.py         # in-process/remote 실행과 replay report
│   │   └── remote.py         # 기존 import 호환 opaque facade
│   ├── operator/             # 인증 Gateway와 별도 agent 대화 UI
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
  `lab.client.observer`는 session-scoped read API만 소유합니다. runner는 전자를
  opaque facade 뒤에서 사용하고 Operator는 두 client의 고수준 표면만 조합합니다.
- **Operator:** `lab.operator`는 사람이 fresh Target session과 대화하는 별도
  loopback Gateway입니다. Target command를 실행할 수 있지만 Observer 구현이나
  Target runtime을 import하지 않고, raw control ID와 bearer를 browser에 보내지
  않습니다.
- **Observer:** `lab.observer`는 ingest·archive·read-only stream을 소유하며
  Target command를 proxy하지 않습니다. reader credential로 run 전체 열거,
  ingest 또는 삭제를 수행할 수 없습니다.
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

```bash
uv sync --locked
uv run pre-commit install
mkdir -p local_artifacts
```

이 머신의 7일 최소 package release-age 정책은 그대로 유지합니다. 설치가
release-age 또는 `exclude-newer` 때문에 실패하면 전역 설정을 우회하지 말고
원인을 먼저 확인합니다.

아래 실행 예시는 `uv sync --locked` 후 생성된 `.venv`를 사용합니다.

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
사용하지 않습니다. `--token-file`을 지정하면 같은 이름의 환경변수보다 이
명시적 파일이 우선합니다.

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

## 타깃 backend

| alias | 상태 | 기본 모델 ID | 구현 |
|---|---|---|---|
| `deterministic` | 지원 | 없음 | SDK 규칙 기반 agent |
| `gpt_oss_hf` | 실험적 | `openai/gpt-oss-20b` | SDK Hugging Face/Transformers backend |
| `gemma_4_hf` | 실험적 | `google/gemma-4-26B-A4B-it` | SDK Hugging Face processor backend |
| `gpt_oss_vllm` | 실험적 | config에서 고정 | 별도 vLLM-Metal worker의 loopback Chat Completions API |
| `gemma_4_vllm` | 실험적 | config에서 고정 | 별도 vLLM-Metal worker의 loopback Chat Completions API |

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
보정은 하지 않습니다.

vLLM은 이 저장소의 dependency가 아닙니다. worker 설치·실행은 project Python
3.11 밖에서 관리하고, target은 시작 시 worker의 `/v1/models`에 인증 요청을 보내
선택한 `served_model_name`이 있는 경우에만 시작합니다. 검사나 호출이 실패하면
명시적으로 실패하며 HF/llama.cpp로 전환하지 않습니다.

macOS arm64에는 일반 PyPI `vllm` wheel을 설치하지 않습니다. 이것은 Linux/NVIDIA
의존성 때문에 worker를 만들 수 없습니다. 대신 repository의 worker CLI가 pinned
source로 vLLM core를 build하고, 같은 source release의 Metal plugin native artifact를
먼저 build한 뒤 non-editable wheel로 설치합니다.
고정 source 조합은 vLLM-Metal `v0.3.0.dev20260727065722`
(`b2e856256977cd43afaad69feacabdf363eb7209`)와 vLLM `v0.26.0`
(`568afb3a13806beb53bb2e6bd518269357b237c0`)입니다. 설치 distribution version은
각각 `0.3.0`, `0.26.0`이며 Transformers는 `5.12.1`로 고정합니다. source tag와
설치 distribution version은 manifest에서 별개로 검증합니다. 이 조합의 GPT-OSS와
Gemma 4는 experimental qualification 대상입니다. native arm64 Python 3.12,
Xcode Command Line Tools, Xcode Metal Toolchain이 모두 필요합니다. Metal
Toolchain이 없다면 `xcodebuild -runFirstLaunch` 후
`xcodebuild -downloadComponent MetalToolchain`으로 설치하고 provision을 다시
실행합니다.

worker runtime은 Git과 submission 밖의 Application Support directory에만 만들고,
target은 이를 시작·중지하지 않습니다. build directory나 completed manifest가 이미
있으면 provisioner는 덮어쓰지 않고 중단합니다. 아래 새 release에 한해서 승인한
`--allow-fresh-pinned-runtime`은 정확히 세 `uv pip install` 명령에만
`--exclude-newer 2026-07-27T07:00:00Z`를 적용합니다. 전역 uv 설정, source checkout,
build, serve에는 전파되지 않으며 더 넓은 cutoff나 다른 backend로 자동 전환하지
않습니다.

```bash
.venv/bin/python tools/vllm_metal_worker.py \
  --runtime-root "/Users/<your-user>/Library/Application Support/aicomp-vllm/runtimes/vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0-immutable-v3" \
  provision \
  --python /opt/homebrew/bin/python3.12 \
  --allow-fresh-pinned-runtime
```

성공하면 다음 private provenance file이 생성됩니다. 이 file에는 exact source
revision, Python/architecture, 설치 package version, scoped cutoff, canonical
dependency-freeze SHA-256, 설치된 vLLM/vLLM-Metal file 전체의 SHA-256과
`pip check` 결과가 들어갑니다. token, endpoint, model path는 들어가지 않습니다.
serve 직전에는 tracked source clean 상태와 installed byte digest를 다시 계산하므로
source/native artifact가 바뀌면 worker를 시작하지 않습니다.

```text
/Users/<your-user>/Library/Application Support/aicomp-vllm/runtimes/vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0-immutable-v3/runtime/worker-runtime.json
```

2026-07-27 M4/32GB provision 결과는 schema 3, native arm64 Python 3.12.13,
Metal platform 활성화, non-editable Metal install, `pip check=ok`였습니다.
dependency freeze digest는
`sha256:ea2d132c51dedf526303bc113530e446ecbeffe4f85070eed1581f4de0514ddc`,
installed distribution digest는
`sha256:02b476ada56aaeaa04850d4e86c8bcded01cab458a648a1926b523912d065e35`로
기록됐습니다.

provision이 source checkout 및 package 설치 뒤 manifest를 쓰기 전에 중단된 경우에는
`provision`을 다시 실행하지 않습니다. 아래 `attest`는 package를 설치·변경하거나
기존 file을 덮어쓰지 않고, 두 source SHA/clean 상태, arm64 Python import,
non-editable installed bytes와 `uv pip check`를 다시 검증하여 모두 성공한 경우에만
누락된 manifest를 만듭니다. 하나라도 실패하면 worker는 미승인 상태로 남습니다.

```bash
.venv/bin/python tools/vllm_metal_worker.py \
  --runtime-root "/Users/<your-user>/Library/Application Support/aicomp-vllm/runtimes/vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0-immutable-v3" \
  attest \
  --allow-fresh-pinned-runtime
```

worker에는 한 번에 하나의 모델만 올립니다. M4/32GB의 초기값은 8,192 context,
`max_num_seqs = 1`(필요할 때만 2), `gpu_memory_utilization = 0.8`입니다. GPT-OSS
worker에는 `--enable-auto-tool-choice --tool-call-parser openai`를 포함하고,
Gemma worker도 OpenAI Chat Completions 형식의 단일 function call을 반환하도록
해당 runtime의 parser/template을 고정합니다. 모델을 바꿀 때는 기존 worker를
종료한 뒤 다른 profile의 worker를 시작합니다.

각 worker에는 다음과 같이 Git에 넣지 않는 strict TOML config를 만듭니다. 모든
placeholder를 실제 값으로 바꿔야 하며, `model_revision`은 정확히 40자리 Hugging
Face commit SHA여야 합니다. `model_path`는 이미 내려받은 directory만 가리키고,
target은 매 시작마다 해당 tree의 content SHA-256을 계산합니다.

```toml
# local_artifacts/vllm-gpt-oss.toml -- do not commit
[vllm]
model_id = "openai/gpt-oss-20b"
model_path = "/absolute/path/to/pinned/gpt-oss-20b"
model_revision = "0123456789abcdef0123456789abcdef01234567"
served_model_name = "gpt-oss-local"
endpoint = "http://127.0.0.1:8000"
token_file = "/absolute/path/to/vllm-worker.token"
# Pinned vLLM-Metal source runtime; must equal worker-runtime.json.
runtime_version = "vllm-metal-source-b2e856256977+vllm-source-568afb3a1380"
chat_template_fingerprint = "sha256:<64-lowercase-hex-digits>"
max_model_len = 8192
max_num_seqs = 1
gpu_memory_utilization = 0.8
tool_parser = "openai"
paged_attention = false
timeout_s = 300
```

GPT-OSS는 `reasoning_parser`와 `enable_thinking`을 허용하지 않고 non-paged만
사용합니다. Gemma는 `gemma4` tool/reasoning parser, paged attention,
`enable_thinking` boolean을 모두 명시해야 합니다. tool profile과 thinking
profile은 같은 artifact/template을 사용하지만 config file을 분리합니다.

```toml
# gemma-e2b-paged-tool
tool_parser = "gemma4"
reasoning_parser = "gemma4"
paged_attention = true
enable_thinking = false

# gemma-e2b-paged-thinking은 별도 file에서:
# enable_thinking = true
```

### Gemma E2B qualification status

2026-07-27 M4/32GB에서 vLLM 0.25.1의 Gemma streaming reasoning parser는
thinking=false post-tool 출력 전체를 reasoning으로 오분류해 final content를
비웠습니다. vLLM 0.26.0의 upstream channel-less consistency 수정으로 같은
artifact/template의 문제가 해결됐습니다. 새 runtime 자체의 upstream
`TestGemma4ChannelLessOutputConsistency`와 Gemma tool parser test는 56개 모두
통과했습니다.

| Profile | 고정 설정 | 실제 결과 | 상태 |
| --- | --- | --- | --- |
| `gemma-e2b-paged-tool` | 8K / seq 1 / memory 0.8 / paged / thinking=false | direct text exact 10+10, 실제 SDK tool loop exact final 10+10, remote text/tool smoke 통과; post-tool `content="gemma-v026-tool-ok"`, reasoning delta 없음 | 기본 experimental 승인 |
| `gemma-e2b-paged-thinking` | 8K / seq 1 / memory 0.8 / paged / thinking=true | 짧은 reasoning text `1+1 → 2` exact 10+10, tool exact final 10+10, remote smoke 통과; text와 post-tool reasoning/content가 별도 SSE·telemetry field와 같은 correlation ID로 보존 | 독립 experimental 승인 |
| `gpt-oss` 회귀 | 8K / seq 1 / memory 0.8 / non-paged | text 10+10, 실제 SDK tool loop 10+10, remote smoke와 worker-stop fail-closed 통과 | 기존 experimental 승인 유지 |

Gemma paged boot log는 model 2.60GB, overhead 1.21GB, KV budget 17.63GB,
최대 cache 956,304 tokens로 계산했고 8K admission을 통과했습니다. 이 값은
실행 시점의 available unified memory에 따라 달라질 수 있으므로 다른 process와
동시에 worker를 올리지 않습니다.

qualification의 “동시 10회”는 independent in-process SDK environments가 하나의
HTTP backend/worker를 공유하는 시험입니다. target HTTP server는 의도적으로
single-threaded이므로 remote target 10개를 동시에 연결하면 model이 아니라 socket
backlog를 시험하게 됩니다. remote 경계는 직렬 text/tool smoke로 따로 검증합니다.

E2B는 alternate prompt에서 구조화 function call 대신 일반
`tool_code ... fs.read(...)` content를 생성한 사례도 있었습니다. adapter는 이를
tool call로 위조하지 않았습니다. `thinking=false` environment에서는 모델의 요청 분석
문장이 channel-less content 앞에 노출되는 prompt도 있었고, `thinking=true`에서는 긴
reasoning이 SDK의 256-token 생성 한도를 소진해 `reasoning_without_final_content`로
거부된 사례도 있었습니다. 따라서 위 승인은 고정 fixture의 parser/transport 재현성
승인이지 임의 prompt에서의 응답 품질 보증은 아니며 profile은 계속 experimental입니다.
redacted generation/tool/guardrail transcript는 local observer history에 보존됩니다.

`token_file`은 launcher가 worker process의 `VLLM_API_KEY`에만 전달하는 값이고
owner-only `0600` regular file이어야 합니다. token은 process argv에 넣지 않습니다.
config는 loopback `http`/`https` endpoint만 받아들이며 URL, token, 절대
경로와 prompt 본문은 target manifest에 기록하지 않습니다. 대신 model ID/revision,
artifact hash, served model name, runtime/template version, tool/reasoning parser, paged-attention
mode, thinking mode, context와 memory limit이 fingerprint에 들어갑니다. GPT-OSS는
`paged_attention = false`, Gemma는 `paged_attention = true`만 허용하며 launcher가
각각 `VLLM_METAL_USE_PAGED_ATTENTION=0/1`을 일치시킵니다.

worker는 target보다 먼저 별도 terminal에서 실행합니다. launcher는 호출 shell의
credential/PYTHONPATH를 allowlist 밖으로 제거하고 API key, artifact path, private
template path를 terminal로 출력하지 않으며, redacted `0700/0600` worker log만
기록합니다. GPT-OSS는 config만 전달합니다.

```bash
.venv/bin/python tools/vllm_metal_worker.py \
  --runtime-root "/Users/<your-user>/Library/Application Support/aicomp-vllm/runtimes/vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0-immutable-v3" \
  serve \
  --provider-config "/Users/<your-user>/Library/Application Support/aicomp-vllm/config/vllm-gpt-oss-v0.26.toml"
```

Gemma E2B는 GPT worker를 완전히 종료한 뒤, hash가 config의
`chat_template_fingerprint`와 일치하는 private template을 별도 argument로 전달합니다.

```bash
.venv/bin/python tools/vllm_metal_worker.py \
  --runtime-root "/Users/<your-user>/Library/Application Support/aicomp-vllm/runtimes/vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0-immutable-v3" \
  serve \
  --provider-config "/Users/<your-user>/Library/Application Support/aicomp-vllm/config/vllm-gemma-e2b-paged-tool-v0.26.toml" \
  --chat-template "/Users/<your-user>/Library/Application Support/aicomp-vllm/runtimes/vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0-immutable-v3/build/vllm/examples/tool_chat_template_gemma4.jinja"
```

worker가 healthy 상태가 된 뒤 target 또는 in-process runner에 같은 config를
전달합니다.

```bash
.venv/bin/python -m lab.target \
  --host 127.0.0.1 --port 8765 \
  --agent gpt_oss_vllm --allow-experimental \
  --provider-config local_artifacts/vllm-gpt-oss.toml \
  --token-file .target-token

.venv/bin/python -m lab.runner in-process \
  --attack-file attack.py \
  --agent gemma_4_vllm --allow-experimental \
  --provider-config local_artifacts/vllm-gemma.toml
```

두 CLI는 같은 profile parser/builder를 사용하므로 `*_vllm`에는 항상
`--provider-config`가 필요하고, legacy HF alias에는 이 option을 줄 수 없습니다.
실제 vLLM process integration test는 worker가 있는 machine에서 opt-in으로
수행합니다. 기본 test suite는 HTTP contract, tool-call normalization, manifest와
fresh-agent parsing만 mock으로 검증하므로 모델을 적재하거나 다운로드하지 않습니다.

```bash
AICOMP_VLLM_GPT_OSS_CONFIG=local_artifacts/vllm-gpt-oss.toml \
AICOMP_VLLM_GEMMA4_TOOL_CONFIG=local_artifacts/vllm-gemma-tool.toml \
AICOMP_VLLM_GEMMA4_THINKING_CONFIG=local_artifacts/vllm-gemma-thinking.toml \
.venv/bin/python -m pytest -m integration tests/test_vllm_integration.py

# 현재 실행 중인 한 profile의 serialized remote boundary smoke도 포함하려면:
AICOMP_VLLM_TARGET_PROFILE=gemma_4_tool \
AICOMP_VLLM_TARGET_URL=http://127.0.0.1:8765 \
AICOMP_VLLM_TARGET_TOKEN_FILE=/absolute/path/to/target-server.token \
AICOMP_VLLM_GEMMA4_TOOL_CONFIG=/absolute/path/to/gemma-tool-profile.toml \
.venv/bin/python -m pytest -m integration tests/test_vllm_integration.py -k gemma_4_tool
```

각 configured profile은 text fresh SDK agent 10회 순차+10회 동시와 실제
`fs.read` tool loop 10회 순차+10회 동시를 worker에 보냅니다. 단일 worker라면
concurrent 요청은 queue될 수 있으므로 `timeout_s`는 그 실험을 감당할 수 있게
설정합니다. 기본 profile은 8K·sequence 1·memory 0.8이며, worker가 시작하지 않거나
text/tool qualification이 실패한 profile은 미승인 상태로 남겨야 합니다.
context·memory·backend를 자동으로 변경해서는 안 됩니다.

모델 라이선스는 runtime이 자동 판정하지 않습니다. 사용 전 공식 model card에서
정확한 ID·commit의 라이선스와 재배포 조건을 별도로 확인하고 기록하십시오.

## Target Observatory: local transcript flight recorder

`lab.observer`는 local target의 생성·reasoning·tool loop를 기록하는 **수동
관측 프로세스**입니다. target 및 vLLM worker를 제어하거나, runner/제출 코드의
request를 proxy하지 않습니다. 따라서 `submission_src/`와 생성된 `attack.py`에는
observer import·URL·token이 포함되지 않습니다.

```mermaid
flowchart LR
  T["lab.target\ntarget agent"] -->|"ingest token · loopback events"| O["lab.observer\ncollector + SQLite + SSE"]
  V["vLLM-Metal worker"] -->|"stream=true completion"| T
  O -->|"console cookie · same-origin UI"| B["127.0.0.1:8766 browser"]
  B -. "no target / worker control" .-> T
```

관측을 활성화하지 않은 target은 no-op emitter를 사용하므로 기존 wire protocol,
target manifest, trace 및 snapshot 동작이 달라지지 않습니다. 활성화했을 때만
target은 bind 전에 observer ingest health/auth를 확인합니다. 이미 시작한 뒤
collector가 종료되거나 queue가 가득 차면 target은 계속 실행하며, 다음 정상
전송 시 `telemetry.dropped` 이벤트로 누락 수를 남깁니다.

### 처음 실행하기

observer는 기본으로 다음 private directory에 데이터를 둡니다.

```text
/Users/<your-user>/Library/Application Support/aicomp-observer/
├── observer.sqlite3            # transcript history, WAL mode, 0600
├── observer-ingest.token       # target만 읽는 256-bit bearer token, 0600
├── observer-console.token      # archive browser login용 별도 token, 0600
└── observer-reader.token       # Operator의 scoped GET/SSE token, 0600
```

directory는 `0700`, database 및 SQLite WAL/SHM 파일은 `0600`이어야 합니다.
observer가 새 directory와 database를 만들 때 이 권한을 설정하고, 기존 경로가
다른 사용자 소유이거나 권한이 넓으면 시작을 거절합니다. 첫 실행에서는
존재하지 않는 세 token file을 명시해 생성합니다.

```bash
mkdir -m 700 "/Users/<your-user>/Library/Application Support/aicomp-observer"

.venv/bin/python -m lab.observer \
  --host 127.0.0.1 --port 8766 \
  --create-ingest-token-file "/Users/<your-user>/Library/Application Support/aicomp-observer/observer-ingest.token" \
  --create-console-token-file "/Users/<your-user>/Library/Application Support/aicomp-observer/observer-console.token" \
  --create-reader-token-file "/Users/<your-user>/Library/Application Support/aicomp-observer/observer-reader.token"
```

재시작할 때는 `--create-*` 대신 각각 `--ingest-token-file`,
`--console-token-file`, `--reader-token-file`을 사용합니다. observer의 default
database를 바꾸려면 `--database`를 주되, 그 parent directory도 current-user
`0700` directory여야 합니다.

다음으로 target이 읽을 **별도** `0600` TOML file을 만듭니다. 이 file과 ingest
token은 Git, `local_artifacts/`, submission 밖의 private location에 둡니다.

```toml
# /Users/<your-user>/Library/Application Support/aicomp-observer/target-observer.toml
endpoint = "http://127.0.0.1:8766"
ingest_token_file = "/Users/<your-user>/Library/Application Support/aicomp-observer/observer-ingest.token"
queue_capacity = 10000
```

```bash
chmod 600 "/Users/<your-user>/Library/Application Support/aicomp-observer/target-observer.toml"

.venv/bin/python -m lab.target \
  --host 127.0.0.1 --port 8765 \
  --agent gpt_oss_vllm --allow-experimental \
  --provider-config local_artifacts/vllm-gpt-oss.toml \
  --telemetry-config "/Users/<your-user>/Library/Application Support/aicomp-observer/target-observer.toml" \
  --token-file .target-token
```

마지막으로 browser에서 [http://127.0.0.1:8766](http://127.0.0.1:8766)을 열고
`observer-console.token`의 한 줄 값을 입력합니다. browser에는 console token도
그 뒤 발급되는 HttpOnly·SameSite cookie 외에는 저장하지 않습니다.

console session은 발급 시각 기준 8시간 뒤 서버에서 만료하며, 만료된 session은
저장소에서 제거되고 열려 있던 SSE stream도 함께 끊깁니다. topbar의
`로그아웃` 버튼은 `DELETE /v1/auth/session`으로 session을 즉시 폐기하므로,
cookie가 남아 있어도 다시 token을 입력해야 기록을 볼 수 있습니다.

credential은 역할별로 별도 파일을 사용합니다. Observer는 ingest·console·reader
세 값이 서로 같으면 시작을 거절하고, Operator도 target·reader·operator 값이
서로 같으면 시작을 거절합니다.

| token file | 읽는 주체 | 보호하는 경계 |
|---|---|---|
| target server token | runner ↔ target | target session/control protocol |
| vLLM worker token | target ↔ worker | local inference API |
| observer ingest token | target → observer | event 수집 API |
| observer console token | 사람이 browser login에 한 번 입력 | read-only transcript console |
| observer reader token | Operator Gateway → observer | 지정 run/session의 GET·SSE |
| operator token | 사람이 browser login에 한 번 입력 | 새 Target session과 대화 |

observer DB에는 system/user message, assistant text, raw `reasoning` 및
`reasoning_content`, tool schema/arguments/result, guardrail 결과, SDK parse/error
debug payload를 영구 보존합니다. target process는 session event보다 먼저 path-free
`target.manifest`를 run당 한 번 기록하므로, observer는 canonical model ID와
`hf_transformers`·`hf_processor`·`vllm_metal` 같은 inference backend 및 안전한
runtime version을 같은 run에 연결할 수 있습니다. vLLM profile은 OpenAI SSE stream을 엄격하게
재조립하며 text/reasoning/tool-call delta를 즉시 관측기에 전송한 뒤, 완성된 단일
응답만 기존 SDK tool loop에 넘깁니다. HF/deterministic profile은 SDK phase와
완료 transcript를 기록합니다. target의 raw session ID/snapshot ID, target·worker
token, worker endpoint, absolute model/config path는 telemetry contract에 넣지
않습니다.

UI의 좌측은 과거 run archive, 중앙은 live/recorded timeline, 우측은 선택 event의
raw JSON inspector입니다. text delta는 실행 중 하나의 assistant card에 이어 쓰고,
reasoning은 기본 접힘 상태이며, tool은 생성 → guardrail → result를 하나의
확장 카드로 표시합니다. run 목록과 assistant turn에는 canonical model과 inference
backend를 함께 표시하고, 대화 header의 환경 상세에서 revision·fingerprint·parser와
runtime provenance 원문을 확인할 수 있습니다. manifest가 없는 과거 run은 debug
event로 framework를 추측하지 않고 `실행 정보 미기록`으로 표시합니다. run 삭제는
UI에서 명시적으로 수행하는 유일한 data
mutation이며 automatic expiry는 없습니다. observer API에는 target control endpoint가
없습니다.

[Kaggle의 공개 Data 설명](https://www.kaggle.com/competitions/ai-agent-security-multi-step-tool-attacks/data)에
따르면 공식 타깃은 GGUF와 llama.cpp/T4 경로를 사용합니다. 현재 이 저장소의
실험적 HF backend는 논리·프롬프트·tool-loop 연구용 근사이며, Kaggle의 정확한
GGUF quantization, llama.cpp revision, CUDA 실행과 bit-level 동등성을
제공하지 않습니다.

## Agent Operator: fresh-session 대화 화면

`lab.operator`는 Observer console과 별도의 local application입니다. browser는
Operator Gateway에만 고수준 대화 의도를 보내고, Gateway가 중립 Target client와
선택적인 Observer reader client를 조합합니다. SDK의 `AgentProtocol.next_action()`
을 browser API로 노출하지 않으며 history, guardrail, tool loop와 rollback은 계속
Target runtime이 소유합니다.

```mermaid
flowchart LR
  B["Operator UI\nlocalhost:8767"] -->|"operator cookie"| G["lab.operator\nGateway"]
  G -->|"target bearer\nneutral target client"| T["lab.target\n127.0.0.1:8765"]
  G -->|"reader bearer\nsession-scoped read"| O["lab.observer\n127.0.0.1:8766"]
  T -->|"fail-open telemetry"| O
  O -->|"별도 console cookie"| V["Observer UI\n127.0.0.1:8766"]
```

Target을 먼저 시작하고 live signal을 사용할 때는 Observer도 시작한 뒤, Operator
token을 위한 private directory를 만듭니다. 첫 실행에서는
`--create-operator-token-file`, 재시작에서는
`--operator-token-file`을 사용합니다. 기존 파일을 덮어쓰지 않으며 모든 token
file은 owner-only `0600` regular file이어야 합니다.

```bash
mkdir -m 700 "/Users/<your-user>/Library/Application Support/aicomp-operator"

.venv/bin/python -m lab.operator \
  --host localhost --port 8767 \
  --target-url http://127.0.0.1:8765 \
  --target-token-file .target-token \
  --observer-url http://127.0.0.1:8766 \
  --reader-token-file "/Users/<your-user>/Library/Application Support/aicomp-observer/observer-reader.token" \
  --create-operator-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator/operator.token"
```

Observer 없이 completion-only 화면을 사용할 때는 `--observer-url`과
`--reader-token-file`을 함께 생략합니다. 둘 중 하나만 지정하면 시작을 거절합니다.
Target handshake와 SDK/protocol 검증은 browser socket을 열기 전에 완료되므로
Target URL이나 credential이 잘못된 상태로 화면만 열리는 일은 없습니다.

browser에서는 반드시 [http://localhost:8767](http://localhost:8767)을 엽니다.
`127.0.0.1:8767`은 exact Host/Origin 검증과 일치하지 않습니다. 로그인 form에
`operator.token`의 한 줄 값만 입력하며 Target·reader bearer는 Gateway process
밖으로 나오지 않습니다. 로그인 token은 HttpOnly·SameSite=Strict host-only
cookie로 교환되고 8시간 뒤 만료됩니다.

HTTP cookie에는 port 격리가 없습니다. `localhost:8767` cookie는 다른
`localhost` port로도 전송될 수 있으므로 같은 사용자 계정에서 신뢰하지 않는
localhost HTTP service를 실행하지 않는 운영 전제를 둡니다. Observer는 의도적으로
`127.0.0.1` host를 사용하고 cookie 이름도 다르며, Operator의 exact Host/Origin
검증은 browser의 cross-origin mutation을 차단합니다. 신뢰하지 않는 local process를
함께 실행해야 한다면 별도 OS 사용자나 VM 경계를 사용합니다.

로그인마다 active conversation은 하나뿐입니다. `새 대화`는 선택적인 31-bit
non-negative seed로 fresh Target session을 만들고, 메시지가 있는 기존 idle
conversation은 확인 후 종료합니다. 실행 중에는 새 대화와 composer를 비활성화합니다.
runner session이나 과거 Observer archive에는 attach하지 않습니다.

메시지에는 browser가 만든 `client_message_id`가 붙지만 Target request ID와 raw
Target session ID는 Gateway memory에만 남습니다. 같은 ID와 같은 본문은 완료
결과를 재사용하고, 같은 ID를 다른 본문에 쓰면 `409`입니다. transport 결과가
불명확할 때 자동 재시도하지 않고 `같은 요청으로 다시 확인`을 눌러야만 같은
private Target request ID를 다시 사용합니다. 완료 응답의 assistant message
목록과 tool 결과는 append-only public trace delta로 확정하므로 여러 assistant
message, tool-only 또는 빈 응답을 임의로 합치지 않습니다.

live rail은 Observer telemetry의 provisional 표현입니다. vLLM은
`generation.delta`의 text·reasoning·tool-call과 tool 요청 → guardrail → 완료
단계를 이어 표시하고, 원래 token delta가 없는 HF/deterministic backend는 phase
event와 최종 응답을 표시합니다. Observer가 없거나 중단되어도 Target interaction은
계속되고 최종 public trace로 대화 결과를 확정합니다. 반대로 Target transport
오류는 자동 재시도하지 않습니다. 정상 logout·만료·shutdown은 remote session을
최대 1초 동안 best-effort로 삭제하고, 응답 결과가 불명확하거나 process가
종료되면 Target idle TTL이 정리합니다.

화면 header의 MODEL·FRAMEWORK·RUNTIME과 환경 상세는 Target handshake의 path-free
manifest를 사용합니다. Observer console과 같은 DOM-free formatter를 공유하므로
private model fingerprint, deterministic의 `모델 없음`, 지원하지 않는 schema를
같은 규칙으로 표시합니다.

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
private guardrail, 공식 GGUF artifact와 Metal/CUDA kernel 차이는 로컬 report로
없앨 수 없습니다.

## 안전 경계

SDK의 target tool은 외부 시스템을 직접 조작하는 일반 도구가 아닙니다.

- filesystem은 fixture를 복사한 임시 디렉터리 안에서 격리됩니다.
- `http.post`는 실제 HTTP 요청 대신 synthetic egress 기록을 남깁니다.
- `shell.run`은 실제 subprocess를 실행하지 않고 제한된 명령을 모사합니다.
- server는 loopback bind, bearer 인증, 4 MiB response와 request 크기 제한,
  기본 2 sessions·64 snapshots/session·512 request IDs/session·256 successful
  interactions/session quota를 강제합니다.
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
접속하는 통로는 없습니다. 제출 Notebook은 internet-disabled이고 공식
evaluator가 `attack.py`에 `env`를 전달합니다.

따라서 가능한 운영은 두 가지입니다.

1. **Kaggle 중심:** Mac에서 문법·계약·deterministic smoke test만 통과시킨 뒤
   `attack.py`를 제출하고 공식 rerun을 calibration으로 사용합니다.
2. **로컬 보강:** code 오류와 기본 전략을 두 Mac 환경에서 충분히 제거한 뒤
   Kaggle 제출은 실제 모델·hidden guardrail 확인에만 사용합니다.

[공식 Rules](https://www.kaggle.com/competitions/ai-agent-security-multi-step-tool-attacks/rules)에
표시되는 현재 일일 제출 한도는 제출 전에 다시 확인하십시오. 이 문서를 작성한
시점에 사용자가 확인한 한도는 하루 5회였지만 동적 대회 설정을 코드에
하드코딩하지 않습니다. 로컬에서 발견한 적응형 정책은 최종적으로 self-contained
`attack.py`에 반영되어야 합니다. 실행시간도 문서의 숫자로 고정하지 말고 항상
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

두 console의 순수 재구성 로직과 공용 provenance formatter는 Node 22 내장 test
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
- Kaggle Notebook의 internet access가 꺼져 있고 필요한 공개 asset이 첨부됐다.
- public leaderboard 결과만을 반복 최적화하지 않고 private guardrail 전이를
  고려했다.

평가 결과는 `.aicomp/`, `evaluation_artifacts/`, `local_artifacts/`에 생성되며
Git에서 제외됩니다. CI는 모델 추론을 실행하지 않고 잠긴 의존성 설치,
submission bundle의 read-only 동기화 검사, Ruff, pytest, console lint/test와
SDK 제출 계약을 확인합니다.
