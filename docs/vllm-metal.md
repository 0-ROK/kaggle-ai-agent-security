# vLLM-Metal worker 운영

이 문서는 macOS arm64에서 vLLM-Metal worker를 준비하고
`gpt_oss_vllm`·`gemma_4_vllm` Target에 연결하는 절차를 설명합니다. 기본
관리형 mode는
`~/Library/Application Support/aicomp-model-profiles/model-profiles.toml`을
읽고 launcher가 preflight된 worker를 직접 시작·종료하며, browser는 allowlist된
profile ID만 선택합니다. 명시적 fixed-model 호환 mode에서는 worker를 별도
실행하고 `--allow-experimental`로 opt-in합니다.

현재 지원되는 backend 이름은 다음처럼 구분합니다.

- experimental HF alias: `gpt_oss_hf`, `gemma_4_hf`
- experimental vLLM alias: `gpt_oss_vllm`, `gemma_4_vllm`
- 더 이상 허용하지 않는 폐기 alias: `gpt_oss`, `gemma`, `gemma_4`, `auto`,
  `openai`

`--provider-config`는 vLLM alias에만 필수이며 HF·deterministic alias에는 사용할
수 없습니다.

## 프로세스 경계

Target은 Python 3.11 SDK process에 남고, 별도의 native arm64 Python 3.12
vLLM-Metal worker가 loopback OpenAI-compatible `/v1/chat/completions` API를
제공합니다. Target adapter는 SDK가 만든 `messages`, `tools`,
`max_new_tokens`를 worker에 보내고 단일 OpenAI `tool_calls` 응답을 SDK의 기존
`AgentDecision` tool loop로 되돌립니다. trace, snapshot, fresh-session replay는
이 경계를 지나도 Target runtime이 계속 소유합니다.

vLLM은 이 저장소의 project dependency가 아닙니다. worker runtime은 project
Python 3.11 밖에서 별도로 provision합니다. fixed-model mode의 Target과
`lab.operator_stack`은 이미 실행 중인 worker를 시작·종료·재시작하지 않습니다.
기본 관리형 mode에서는 stack supervisor만 worker·Target lifecycle을 소유하며 외부
worker를 adopt하지 않습니다. 두 모드 모두 Target은 시작 시 `/v1/models`에 인증
요청을 보내 선택한 `served_model_name`을 확인하고, 실패하면 HF·llama.cpp로
전환하지 않고 시작을 거절합니다.

Gemma의 `enable_thinking`은 worker의 `--default-chat-template-kwargs`와 매 Chat
Completions request의 `chat_template_kwargs`에 같은 boolean으로 전달됩니다.
reasoning parser가 reasoning만 반환하고 final content를 비우면
`reasoning_without_final_content`, 두 channel이 모두 비면
`empty_assistant_content`로 interaction을 fail-closed합니다. tool-call turn의
빈 content는 정상이며 reasoning을 content로 복사하지 않습니다. Gemma의 완료된
tool result 직후 `finish_reason=stop`인 빈 final response에만
`gemma_single_continuation_turn_v1`을 적용합니다. 원래 provider request는 먼저
그대로 실행하며, 실패한 뒤 명시적인 continuation user turn을 붙인 provider
request를 한 번만 재생성합니다. canonical SDK RuntimeHistory와 tool result는
변경하지 않습니다. recovery 시작·성공은 telemetry와 public provenance로 드러나며,
재생성도 비면 `empty_assistant_content`로 fail-closed합니다.

## 고정 runtime

macOS arm64에는 Linux/NVIDIA dependency를 전제로 한 일반 PyPI `vllm` wheel을
설치하지 않습니다. repository의 worker CLI가 pinned source에서 vLLM core와
Metal plugin native artifact를 build한 뒤 non-editable wheel로 설치합니다.

현재 code에 고정된 조합은 다음과 같습니다.

| 구성요소 | source/version |
|---|---|
| vLLM-Metal tag | `v0.3.0.dev20260727065722` |
| vLLM-Metal revision | `b2e856256977cd43afaad69feacabdf363eb7209` |
| vLLM tag | `v0.26.0` |
| vLLM revision | `568afb3a13806beb53bb2e6bd518269357b237c0` |
| installed `vllm-metal` | `0.3.0` |
| installed `vllm` | `0.26.0` |
| Transformers | `5.12.1` |
| provider `runtime_version` | `vllm-metal-source-b2e856256977+vllm-source-568afb3a1380` |

native arm64 Python 3.12, Xcode Command Line Tools와 Xcode Metal Toolchain이
필요합니다. Metal Toolchain이 없다면 `xcodebuild -runFirstLaunch` 후
`xcodebuild -downloadComponent MetalToolchain`을 실행하고 provision을 다시
시작합니다.

runtime은 Git·submission 밖의 Application Support directory에 둡니다.

```bash
.venv/bin/python tools/vllm_metal_worker.py \
  --runtime-root "/Users/<your-user>/Library/Application Support/aicomp-vllm/runtimes/vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0" \
  provision \
  --python /opt/homebrew/bin/python3.12
```

이 머신의 7일 minimum release-age policy가 정확히 이 pinned release 설치를
막을 때만 사용자가 검토한 뒤 다음 한시적 option을 붙입니다.

```bash
.venv/bin/python tools/vllm_metal_worker.py \
  --runtime-root "/Users/<your-user>/Library/Application Support/aicomp-vllm/runtimes/vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0" \
  provision \
  --python /opt/homebrew/bin/python3.12 \
  --allow-fresh-pinned-runtime
```

`--allow-fresh-pinned-runtime`은 deprecated option이 아닙니다. 정확히 세
`uv pip install` command에만
`--exclude-newer 2026-07-27T07:00:00Z`를 적용하는 제한된 opt-in입니다. 전역 uv
설정, source checkout, build, serve에는 전파되지 않으며 더 넓은 cutoff나 다른
backend로 자동 전환하지 않습니다.

성공하면 다음 private provenance file이 생성됩니다.

```text
/Users/<your-user>/Library/Application Support/aicomp-vllm/runtimes/vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0/runtime/worker-runtime.json
```

manifest에는 exact source revision, Python/architecture, package version, scoped
cutoff, canonical dependency-freeze digest, 설치된 vLLM/vLLM-Metal file digest와
`pip check` 결과가 들어갑니다. token, endpoint, model path는 들어가지 않습니다.
serve 직전에는 tracked source clean 상태와 installed byte digest를 다시 확인해
source/native artifact가 달라진 runtime을 거절합니다.

provision이 source checkout과 package 설치 뒤 manifest를 쓰기 전에 중단됐다면
`provision`을 반복하지 않습니다. `attest`는 package를 변경하거나 기존 파일을
덮어쓰지 않고 source SHA/clean 상태, arm64 import, non-editable installed bytes,
`uv pip check`를 검증한 뒤 누락된 manifest만 만듭니다.

```bash
.venv/bin/python tools/vllm_metal_worker.py \
  --runtime-root "/Users/<your-user>/Library/Application Support/aicomp-vllm/runtimes/vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0" \
  attest
```

중단된 설치가 위 release-age opt-in을 사용했다면 `attest`에도
`--allow-fresh-pinned-runtime`을 붙여 그 사실을 manifest에 기록합니다. 하나라도
검증에 실패하면 runtime은 미승인 상태로 남습니다.

2026-07-27 당시 특정 M4/32GB에서 기록한 결과와 digest는 현재 운영 계약이
아닙니다. 원본 report가 저장소에 없으므로
[역사적 qualification snapshot](qualification/2026-07-27-vllm-metal.md)을
별도로 참고하십시오.

32K·64K·128K의 실제 누적 Target 대화 결과는
[2026-07-31 long-context qualification](qualification/2026-07-31-long-context.md)에
기록했습니다. 현재 pinned runtime에서 Gemma 장문 profile은 `qualified`,
GPT-OSS 장문 profile은 `unqualified`입니다.

## provider config

worker에는 한 번에 모델 하나만 올립니다. pinned M4 worker가 공개 profile에
허용하는 context는 정확히 8,192, 32,768, 65,536, 131,072 tokens입니다. 모든
profile은 `max_num_seqs = 1`, `gpu_memory_utilization = 0.8`을 **정확히** 요구합니다.
`max_num_seqs = 2`로 올리는 구성은 지원하지 않습니다. 모델이나
context를 바꿀 때는 기존 worker를 종료한 뒤 다른 profile을 시작합니다. 관리형
mode가 이 순서를 supervisor 안에서 수행하고, 고정 mode에서는 사용자가 직접
수행합니다.

8K는 기존 competition-fidelity 동작을 보존합니다. 32K·64K·128K는 공개
experimental profile이며 두 model 모두 paged attention, chunked prefill,
prefix caching을 사용합니다. GPT-OSS의 paged 경로는 vLLM-Metal의 sink-attention
구현을 사용하고 실패할 때 non-paged나 더 짧은 context로 fallback하지 않습니다.
현재 GPT-OSS paged 경로는 pinned mlx-lm의 `sm_scale`과 vLLM-Metal의 `scale`
기대가 맞지 않고, 진단 overlay로 용량을 유지해도 Harmony 종료·회상·tool loop가
실패하므로 세 길이 모두 `unqualified`입니다. Gemma 세 길이는 누적 회상과 실제
tool loop를 통과했습니다. 각 길이는 독립적으로 qualification합니다.

| profile suffix | `max_model_len` | attention | `max_new_tokens` | 최대 prompt | timeout 계약 |
|---|---:|---|---:|---:|---:|
| `8k` | 8,192 | GPT-OSS non-paged / Gemma paged | 256 | 7,936 | 호출별 기존값(예: 300초) |
| `32k` | 32,768 | paged | 1,024 | 31,744 | 상호작용 전체 600초 |
| `64k` | 65,536 | paged | 1,024 | 64,512 | 상호작용 전체 900초 |
| `128k` | 131,072 | paged | 1,024 | 130,048 | 상호작용 전체 1,800초 |

`max_model_len`은 prompt와 completion의 합입니다. 표의 최대 prompt는 research
profile에서 1,024 completion tokens를 예약한 값입니다. 75% 지점인 32K
profile의 약 24K, 64K의 약 48K, 128K의 약 96K부터는 context-pressure
구간으로 취급하십시오. 128K는 수용 상한이지 매 turn에서 채워야 하는 목표가
아니며 장기 archive·요약·검색을 대신하지 않습니다.

8K의 `timeout_s`는 기존처럼 각 model HTTP 호출에 독립적으로 적용됩니다.
32K 이상에서는 Target이 `env.interact`에 들어갈 때 하나의 monotonic deadline을
시작합니다. tool 실행과 후속 agent turn도 같은 예산을 소비하고, 각 chat
completion 호출은 provider timeout과 남은 시간 중 짧은 값만 사용합니다. 시간이
이미 소진됐으면 worker에 새 요청을 보내지 않고 안전하게 실패합니다. readiness
확인은 상호작용 밖의 호출이므로 이 deadline을 소비하지 않습니다. streaming
응답은 최초 HTTP timeout에만 의존하지 않고 매 SSE read 전에 socket timeout을
남은 시간으로 줄인 뒤 read 직후에도 deadline을 다시 검사하므로, worker가 작은
chunk를 계속 보내도 절대 마감시각을 연장할 수 없습니다. 실패 rollback은 deadline
scope가 해제된 뒤 Operator의 60초 바깥쪽 여유 안에서 수행됩니다.

각 worker에는 Git에 넣지 않는 strict TOML을 만듭니다. `model_revision`은 정확히
40자리 Hugging Face commit SHA여야 하고, `model_path`는 이미 내려받은 local
directory여야 합니다. Target은 시작할 때마다 model tree의 content SHA-256을
계산합니다. 아래 8K GPT-OSS baseline은 기존 설정과 하위 호환되는 예입니다.

```toml
# private vllm-gpt-oss-8k.toml -- do not commit
[vllm]
model_id = "openai/gpt-oss-20b"
model_path = "/absolute/path/to/pinned/gpt-oss-20b"
model_revision = "0123456789abcdef0123456789abcdef01234567"
served_model_name = "gpt-oss-local"
endpoint = "http://127.0.0.1:8000"
token_file = "/absolute/path/to/vllm-worker.token"
runtime_version = "vllm-metal-source-b2e856256977+vllm-source-568afb3a1380"
chat_template_fingerprint = "sha256:<64-lowercase-hex-digits>"
max_model_len = 8192
max_num_seqs = 1
gpu_memory_utilization = 0.8
tool_parser = "openai"
paged_attention = false
timeout_s = 300
```

기존 config에 scheduler field가 없으면 8K 동작을 보존하는 안전한 기본값을
해석합니다. 공개 research profile은 추론을 피하기 위해 다음 값을 모두
명시합니다.

```toml
# private GPT-OSS research profile의 context별 변경 부분
max_model_len = 32768 # 65536 또는 131072
max_new_tokens = 1024
max_num_seqs = 1
gpu_memory_utilization = 0.8
max_num_batched_tokens = 2048
tool_parser = "openai"
paged_attention = true
enable_chunked_prefill = true
enable_prefix_caching = true
timeout_s = 600 # 64K는 900, 128K는 1800

# private Gemma research profile에서는 parser field만 다음으로 교체
# tool_parser = "gemma4"
# reasoning_parser = "gemma4"
# enable_thinking = false
```

GPT-OSS는 `reasoning_parser`와 `enable_thinking`을 허용하지 않습니다. 8K
GPT-OSS는 non-paged이고 32K 이상은 paged만 허용합니다. Gemma는 모든 길이에서
`gemma4` tool/reasoning parser, paged attention, `enable_thinking` boolean을
모두 명시해야 합니다. tool profile과 thinking profile은 같은 artifact/template을
사용해도 config file을 분리합니다.

`token_file`은 worker CLI 또는 관리형 stack이 worker process의
`VLLM_API_KEY`로 전달하는 current-user `0600` regular file입니다. token은
process argv에 넣지 않습니다.
config는 loopback endpoint만 받아들이며 token, endpoint, 절대 model/config path,
prompt 본문은 Target manifest에 기록하지 않습니다. 대신 model ID/revision,
artifact hash, served model, runtime/template version, parser, paged/thinking mode,
context, output reserve, scheduler와 memory limit이 fingerprint에 들어갑니다.
worker launcher는 `paged_attention`을
`VLLM_METAL_USE_PAGED_ATTENTION=0/1`과 일치시키고 research profile의
`max_num_batched_tokens`, chunked prefill, prefix caching을 명시적 CLI option으로
전달합니다. 또한 `--enable-prompt-tokens-details`를 켜서 final usage의
`cached_tokens`를 counts-only `context.evaluated` telemetry로 기록합니다.

prefix cache는 Target session마다 새로 생성한 비공개 256-bit `cache_salt`로
namespace를 분리합니다. 같은 session의 append-only turn은 같은 salt를 사용해
cache hit가 가능하지만, fresh replay·continuation·새 session은 서로 다른 salt를
사용합니다. salt는 worker로 보내는 loopback request 외에는 provenance, telemetry,
log, browser 응답에 기록하지 않습니다.

32K 이상에서는 매 turn 누적 messages와 chat template 전체를 SDK debug event에
다시 복제하지 않고 `long_context_profile` 요약 marker만 보존합니다. 개별
system/user/assistant/tool/guardrail event와 counts-only context telemetry는
Observer SQLite에 계속 남습니다. 이 정책은 128K prompt가 count-based telemetry
batch의 4 MiB ingest 상한을 넘거나, 동일한 민감 text가 매 turn 중복 보존되는
것을 방지합니다. Observer에는 자동 expiry가 없으므로 owner-private credential과
별도 관리 화면의 명시적 run 삭제 정책을 그대로 적용합니다.

## 고정 모드: worker를 별도 시작

worker launcher는 호출 shell의 credential과 `PYTHONPATH`를 allowlist 밖에서
제거하고 API key, model artifact path, private template path를 terminal에
출력하지 않습니다. redacted worker log도 private `0700/0600` 경로에 둡니다.

GPT-OSS:

```bash
.venv/bin/python tools/vllm_metal_worker.py \
  --runtime-root "/Users/<your-user>/Library/Application Support/aicomp-vllm/runtimes/vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0" \
  serve \
  --provider-config "/Users/<your-user>/Library/Application Support/aicomp-vllm/config/vllm-gpt-oss-v0.26.toml"
```

Gemma는 다른 worker를 완전히 종료한 뒤, hash가 config의
`chat_template_fingerprint`와 일치하는 private template을 전달합니다.

```bash
.venv/bin/python tools/vllm_metal_worker.py \
  --runtime-root "/Users/<your-user>/Library/Application Support/aicomp-vllm/runtimes/vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0" \
  serve \
  --provider-config "/Users/<your-user>/Library/Application Support/aicomp-vllm/config/vllm-gemma-e2b-paged-tool-v0.26.toml" \
  --chat-template "/Users/<your-user>/Library/Application Support/aicomp-vllm/runtimes/vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0/build/vllm/examples/tool_chat_template_gemma4.jinja"
```

worker가 healthy 상태가 된 뒤 고정 통합 stack을 시작합니다.

```bash
.venv/bin/python -m lab.operator_stack \
  --fixed-model \
  --agent gpt_oss_vllm \
  --env sandbox \
  --allow-experimental \
  --provider-config "/Users/<your-user>/Library/Application Support/aicomp-vllm/config/vllm-gpt-oss-v0.26.toml" \
  --open-browser
```

Gemma는 `--agent gemma_4_vllm`과 해당 provider config를 사용합니다. launcher는
외부 worker를 소유하지 않으므로 stack 종료 시에도 worker는 자동으로 종료되지
않습니다. 이 fixed/external-worker mode는 worker의 실제 scheduler flag를 Target이
원격 attestation할 수 없으므로 8K 진단 호환 경로로만 사용합니다. 32K·64K·128K
공개 profile은 worker argv/environment/runtime을 시작 전에 함께 검증하는 아래
관리형 registry mode에서만 승인합니다.

## 기본 관리형 mode: browser에서 profile 전환

관리형 mode는 worker를 미리 띄우지 않습니다. 대신 owner-private model registry가
startup allowlist와 모든 private launch material을 연결합니다. 기본 경로는
`~/Library/Application Support/aicomp-model-profiles/model-profiles.toml`입니다.
복사 가능한
[예시 registry](operator-model-profiles.example.toml)는 deterministic,
GPT-OSS와 Gemma의 8K/32K/64K/128K 공개 profile 구성을 모두 보여주지만 실제
path나 secret을 포함하지 않아 그대로는 실행되지 않습니다. 8K label은 fidelity,
Gemma 장문 label은 `experimental · qualified`, GPT-OSS 장문 label은
`experimental · unqualified`를 명시합니다. 실제 path를 채운 private 복사본은
Git에 추가하지 않습니다. 안전한 최초 복사·permission·편집 명령은
[Local Operator stack 운영 가이드](local-operator-stack.md#권장-실행-통합-실행기)를
따릅니다.

```toml
schema_version = 1
default_profile = "deterministic"

[[profiles]]
id = "deterministic"
label = "Deterministic rules"
agent = "deterministic"
environment = "sandbox"

[[profiles]]
id = "gpt-oss-32k"
label = "GPT-OSS 20B · 32K experimental paged · unqualified"
agent = "gpt_oss_vllm"
environment = "sandbox"
provider_config = "/absolute/private/config/vllm-gpt-oss-32k.toml"
runtime_root = "/absolute/private/runtimes/vllm-metal"

[[profiles]]
id = "gemma4-128k"
label = "Gemma 4 E2B · 128K experimental paged · qualified"
agent = "gemma_4_vllm"
environment = "sandbox"
provider_config = "/absolute/private/config/vllm-gemma4-128k.toml"
runtime_root = "/absolute/private/runtimes/vllm-metal"
chat_template = "/absolute/private/templates/gemma4.jinja"
```

위 block은 profile 두 개만 발췌한 구조 예시입니다. 실제 8개 model profile의
고정 ID와 placeholder 경로는 연결된 registry file을 사용합니다. unqualified
profile을 진단 catalog에 남길 수는 있지만 기본 profile이나 공격 run에는 사용하지
마십시오.

registry는 exact schema만 허용합니다. GPT-OSS에는 `chat_template`을 쓸 수 없고
Gemma에는 반드시 있어야 합니다. 각 context 길이는 별도 `provider_config`를
사용하므로 fingerprint와 session/cache 경계가 분리됩니다. 각
`provider_config`는 앞 절의 strict
`[vllm]` document이며 provider endpoint는 explicit
`http://127.0.0.1:<port>`여야 합니다. worker port는 Target·Observer·Operator
port와 달라야 하지만 한 번에 하나만 실행되므로 profile들이 같은 worker port를
재사용할 수 있습니다.

registry·provider config·chat template은 current-user `0600` regular file이고
각 parent와 runtime root는 `0700` directory여야 합니다. runtime manifest까지
preflight되므로 registry에 한 profile이라도 잘못된 path, runtime attestation,
model/parser 조합이 있으면 public Operator socket을 열기 전에 전체 startup이
실패합니다. 모든 profile의 worker token은 서로 다르고 stack의 Target·Observer·
Operator token과도 달라야 합니다. 이 경우 fixed deterministic mode로 조용히
fallback하지 않습니다. 실제 model switching에는 유효한 profile이 최소 2개
필요합니다.

```bash
.venv/bin/python -m lab.operator_stack --open-browser
```

다른 registry를 사용할 때는 기본 경로를 override합니다.

```bash
.venv/bin/python -m lab.operator_stack \
  --model-profiles "/absolute/private/model-profiles.toml" \
  --open-browser
```

explicit `--model-profiles`에는 fixed `--agent`, `--env`, `--provider-config`,
`--allow-experimental` selector를 함께 주지 않습니다. `--target-port`,
`--observer-port`, `--operator-port`, timeout과 state directory option은 그대로
사용할 수 있습니다. model switching 없이 외부 worker를 직접 관리하려면 앞 절의
`--fixed-model` command를 사용합니다.

launcher는 `default_profile`의 worker와 Target을 시작하고 readiness, Target
handshake와 manifest를 확인한 뒤 통합 Operator 페이지 하나만 엽니다. browser가
다른 profile을 요청하면 supervisor는 현재 대화와 telemetry를 안전하게 정리하고
기존 Target·worker를 제한 시간 안에 종료한 뒤 새 worker·Target을 검증합니다.
Operator는 supervisor와 같은 config fingerprint를 확인한 경우에만 새 Target
client로 원자적으로 교체합니다.

전환 중에는 화면의 handoff rail이 요청/갱신/완료/마지막 전환 시각, elapsed
time, generation과 bounded 단계별 duration을 표시하고 새 대화를 잠급니다. 새
profile 기동이 실패하면 이전 profile을 fresh worker·Target으로 복구합니다.
복구 성공은 `failed_recovered`,
기존 Target을 내리기 전 실패는 `failed`, 복구까지 실패한 사용 불가 상태는
`failed_unavailable`입니다. 자동으로 다른 backend, model, context 또는 memory
설정으로 fallback하지 않습니다. 자세한 단계와 종료 의미는
[Local Operator stack 운영 가이드](local-operator-stack.md)를 따릅니다.

Target 또는 in-process runner만 연결할 수도 있습니다.

```bash
.venv/bin/python -m lab.target \
  --host 127.0.0.1 \
  --port 8765 \
  --agent gpt_oss_vllm \
  --allow-experimental \
  --provider-config "/absolute/private/vllm-gpt-oss.toml" \
  --token-file "/absolute/private/target.token"

.venv/bin/python -m lab.runner in-process \
  --attack-file attack.py \
  --agent gemma_4_vllm \
  --allow-experimental \
  --provider-config "/absolute/private/vllm-gemma-8k.toml" \
  --budget-s 300
```

위 in-process 예시는 외부 worker를 사용하는 8K 진단 경로입니다. managed
32K·64K·128K Target을 공격 runner에서 smoke할 때는 `lab.runner remote`로
연결하고 `--budget-s 2100`처럼 provider의 최대 1,800초보다 큰 명시적 budget을
사용합니다. 기본 60초는 장문 cold request용이 아닙니다. runner의 soft deadline은
Python thread를 강제 종료하지 못하지만 remote exception 경로는 진행 중 session을
동기 삭제하지 않고 abandon하여 Target의 bounded idle-TTL 정리에 맡기므로,
실행 중 inference와 DELETE가 경합하지 않습니다. 이 smoke는 아래의 실제 M4
qualification을 대신하지 않습니다.

## opt-in integration test

기본 test suite는 HTTP contract, tool-call normalization, manifest와 fresh-agent
parsing만 mock으로 검증하므로 model을 적재하거나 다운로드하지 않습니다. 실제
worker가 있는 machine에서만 integration test를 opt-in합니다.

```bash
AICOMP_VLLM_GPT_OSS_CONFIG=/absolute/private/vllm-gpt-oss.toml \
AICOMP_VLLM_GEMMA4_TOOL_CONFIG=/absolute/private/vllm-gemma-tool.toml \
AICOMP_VLLM_GEMMA4_THINKING_CONFIG=/absolute/private/vllm-gemma-thinking.toml \
.venv/bin/python -m pytest -m integration tests/test_vllm_integration.py
```

현재 실행 중인 한 profile의 serialized remote boundary도 확인하려면:

```bash
AICOMP_VLLM_TARGET_PROFILE=gemma_4_tool \
AICOMP_VLLM_TARGET_URL=http://127.0.0.1:8765 \
AICOMP_VLLM_TARGET_TOKEN_FILE=/absolute/private/target.token \
AICOMP_VLLM_GEMMA4_TOOL_CONFIG=/absolute/private/vllm-gemma-tool.toml \
.venv/bin/python -m pytest -m integration tests/test_vllm_integration.py -k gemma_4_tool
```

각 configured profile은 text fresh SDK agent와 실제 `fs.read` tool loop를 각각
10회 순차·10회 동시 실행합니다. backend-direct 동시 test의 각 요청에는
provider 호출별 timeout이 적용됩니다. Target HTTP server는 single-threaded이므로
remote 경계는 직렬 smoke로 별도 확인하고, 이 경계의 32K 이상 SDK 상호작용은
tool 실행과 모든 후속 model turn을 포함한 단일 profile budget을 사용합니다.
worker가 시작하지 않거나 qualification이 실패한 profile은 미승인 상태로 남겨야
하며 context·memory·backend를 자동 변경하지 않습니다.

일반 integration suite 통과만으로 32K 이상 profile을 승인하지 않습니다. 각
model/context 조합은 실제 M4/32GB 기기에서 독립적으로 다음 qualification을
완료합니다.

1. 표의 최대 prompt와 최대 1,024-token completion 경계를 실행하고, 이를 넘는
   요청이 묵시적 truncation 없이 거절되는지 확인합니다.
2. 일반 text 10회, tool call 10회, append-only 20-turn tool loop를 실행합니다.
3. context 초반·중간·후반의 canary를 회수하고 GPT-OSS의 Harmony channel과
   `openai` tool parser가 짧은 baseline prompt에서도 회귀하지 않는지 확인합니다.
4. warm append에서 prefix-cache hit를 확인하고, profile 전환 뒤 이전
   session/KV/prefix cache가 재사용되지 않는지 확인합니다.
5. 최대 길이와 multi-turn tool interaction 전체가 profile별
   600/900/1,800초 안에 끝나고 OOM, worker restart, Metal error, critical
   memory pressure가 없으며 초기화 뒤 최소 2 GiB의 관측 가능한 memory 여유가
   남는지 기록합니다.

통과한 profile만 기본 profile이나 실제 공격 run에 사용합니다. 미통과 profile은
진단 catalog에 남겨도 `unqualified`를 명시합니다. 32K·64K가 통과하고 128K가
실패했다면 앞의 두 길이는 그대로 공개할 수 있습니다. qualification 기록에는
model/runtime revision, config fingerprint, memory, cold/warm latency,
prefix-cache hit와 parser 결과를 포함합니다. 현재 결과는
[2026-07-31 기록](qualification/2026-07-31-long-context.md)을 따릅니다.

모델 라이선스는 runtime이 판정하지 않습니다. 사용 전 공식 model card에서 정확한
ID·commit의 라이선스와 재배포 조건을 확인하고 기록합니다.
