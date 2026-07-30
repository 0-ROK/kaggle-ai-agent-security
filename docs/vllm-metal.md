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
빈 content는 정상이며 reasoning을 content로 복사하지 않습니다.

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

## provider config

worker에는 한 번에 모델 하나만 올립니다. pinned M4 worker는 8,192 context,
`max_num_seqs = 1`, `gpu_memory_utilization = 0.8`을 **정확히** 요구합니다.
`max_num_seqs = 2`로 올리는 구성은 지원하지 않습니다. 모델을 바꿀 때는 기존
worker를 종료한 뒤 다른 profile을 시작합니다. 관리형 mode가 이 순서를
supervisor 안에서 수행하고, 고정 mode에서는 사용자가 직접 수행합니다.

각 worker에는 Git에 넣지 않는 strict TOML을 만듭니다. `model_revision`은 정확히
40자리 Hugging Face commit SHA여야 하고, `model_path`는 이미 내려받은 local
directory여야 합니다. Target은 시작할 때마다 model tree의 content SHA-256을
계산합니다.

```toml
# private vllm-gpt-oss.toml -- do not commit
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

GPT-OSS는 `reasoning_parser`와 `enable_thinking`을 허용하지 않고 non-paged만
사용합니다. Gemma는 `gemma4` tool/reasoning parser, paged attention,
`enable_thinking` boolean을 모두 명시해야 합니다. tool profile과 thinking
profile은 같은 artifact/template을 사용해도 config file을 분리합니다.

```toml
# gemma-e2b-paged-tool
tool_parser = "gemma4"
reasoning_parser = "gemma4"
paged_attention = true
enable_thinking = false

# thinking profile은 별도 file에서:
# enable_thinking = true
```

`token_file`은 worker CLI 또는 관리형 stack이 worker process의
`VLLM_API_KEY`로 전달하는 current-user `0600` regular file입니다. token은
process argv에 넣지 않습니다.
config는 loopback endpoint만 받아들이며 token, endpoint, 절대 model/config path,
prompt 본문은 Target manifest에 기록하지 않습니다. 대신 model ID/revision,
artifact hash, served model, runtime/template version, parser, paged/thinking mode,
context와 memory limit이 fingerprint에 들어갑니다.

GPT-OSS는 `paged_attention = false`, Gemma는 `paged_attention = true`만
허용합니다. worker launcher는 이를 각각
`VLLM_METAL_USE_PAGED_ATTENTION=0/1`과 일치시킵니다.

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
않습니다.

## 기본 관리형 mode: browser에서 profile 전환

관리형 mode는 worker를 미리 띄우지 않습니다. 대신 owner-private model registry가
startup allowlist와 모든 private launch material을 연결합니다. 기본 경로는
`~/Library/Application Support/aicomp-model-profiles/model-profiles.toml`입니다.
복사 가능한
[예시 registry](operator-model-profiles.example.toml)는 deterministic,
GPT-OSS vLLM, Gemma vLLM의 exact field 구성을 보여주지만 실제 path나 secret을
포함하지 않아 그대로는 실행되지 않습니다. 실제 path를 채운 private 복사본은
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
id = "gpt-oss-local"
label = "GPT-OSS 20B · vLLM-Metal"
agent = "gpt_oss_vllm"
environment = "sandbox"
provider_config = "/absolute/private/config/vllm-gpt-oss.toml"
runtime_root = "/absolute/private/runtimes/vllm-metal"

[[profiles]]
id = "gemma4-local"
label = "Gemma 4 E2B · vLLM-Metal"
agent = "gemma_4_vllm"
environment = "sandbox"
provider_config = "/absolute/private/config/vllm-gemma4.toml"
runtime_root = "/absolute/private/runtimes/vllm-metal"
chat_template = "/absolute/private/templates/gemma4.jinja"
```

registry는 exact schema만 허용합니다. GPT-OSS에는 `chat_template`을 쓸 수 없고
Gemma에는 반드시 있어야 합니다. 각 `provider_config`는 앞 절의 strict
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
  --provider-config "/absolute/private/vllm-gemma.toml"
```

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
10회 순차·10회 동시 실행합니다. 한 worker에서는 concurrent request가 queue될 수
있으므로 `timeout_s`가 전체 실험을 감당해야 합니다. Target HTTP server는
single-threaded이므로 remote 경계는 직렬 smoke로 별도 확인합니다. worker가
시작하지 않거나 qualification이 실패한 profile은 미승인 상태로 남겨야 하며
context·memory·backend를 자동 변경하지 않습니다.

모델 라이선스는 runtime이 판정하지 않습니다. 사용 전 공식 model card에서 정확한
ID·commit의 라이선스와 재배포 조건을 확인하고 기록합니다.
