# 2026-07-27 vLLM-Metal qualification snapshot

> 이 문서는 당시 수동 실행에서 기록한 역사적 snapshot입니다. 검증에 사용한
> 원본 machine-readable report와 전체 log는 Git에 포함되어 있지 않으므로 저장소
> checkout만으로 아래 수치와 결과를 독립적으로 재현하거나 검증할 수 없습니다.
> 현재 runtime 지원 계약이나 새 machine의 성능 보증으로 사용하지 마십시오.

현재 고정 runtime과 실행 절차는
[vLLM-Metal worker 운영](../vllm-metal.md)을 기준으로 합니다. profile은 이
snapshot의 표현과 관계없이 계속 experimental입니다.

## 당시 환경과 provenance

2026-07-27 M4/32GB에서 기록한 provision 결과는 다음과 같습니다.

- worker manifest schema 3
- native arm64 Python 3.12.13
- vLLM-Metal `v0.3.0.dev20260727065722`
  (`b2e856256977cd43afaad69feacabdf363eb7209`)
- vLLM `v0.26.0` (`568afb3a13806beb53bb2e6bd518269357b237c0`)
- Metal platform 활성화와 non-editable Metal install
- `pip check=ok`
- dependency freeze:
  `sha256:ea2d132c51dedf526303bc113530e446ecbeffe4f85070eed1581f4de0514ddc`
- installed distributions:
  `sha256:02b476ada56aaeaa04850d4e86c8bcded01cab458a648a1926b523912d065e35`

이 digest의 원본 `worker-runtime.json`은 repository에 tracked되어 있지 않습니다.
새 provision 결과는 새로 생성된 private manifest에서 직접 확인해야 합니다.

## 당시 Gemma parser 조사

당시 기록에 따르면 vLLM 0.25.1의 Gemma streaming reasoning parser는
`thinking=false` post-tool 출력 전체를 reasoning으로 분류해 final content를
비웠습니다. vLLM 0.26.0의 upstream channel-less consistency 수정 후 같은
artifact/template에서 문제가 재현되지 않았고,
`TestGemma4ChannelLessOutputConsistency`와 Gemma tool parser test 56개가
통과했다고 기록되어 있습니다.

| Profile | 당시 고정 설정 | 당시 기록된 결과 | 당시 판정 |
|---|---|---|---|
| `gemma-e2b-paged-tool` | 8K / seq 1 / memory 0.8 / paged / thinking=false | direct text exact 10+10, SDK tool loop exact final 10+10, remote text/tool smoke 통과; post-tool `content="gemma-v026-tool-ok"`, reasoning delta 없음 | 기본 experimental 승인 |
| `gemma-e2b-paged-thinking` | 8K / seq 1 / memory 0.8 / paged / thinking=true | 짧은 reasoning text `1+1 → 2` exact 10+10, tool exact final 10+10, remote smoke 통과; reasoning/content가 별도 SSE·telemetry field와 같은 correlation ID로 보존 | 독립 experimental 승인 |
| `gpt-oss` 회귀 | 8K / seq 1 / memory 0.8 / non-paged | text 10+10, SDK tool loop 10+10, remote smoke와 worker-stop fail-closed 통과 | 기존 experimental 승인 유지 |

Gemma paged boot log에는 model 2.60GB, overhead 1.21GB, KV budget 17.63GB,
최대 cache 956,304 tokens와 8K admission 통과가 기록되어 있었습니다. 이 값은
당시 available unified memory의 snapshot이며 다른 process, OS와 runtime 상태에
따라 달라집니다.

“동시 10회”는 independent in-process SDK environment가 하나의 HTTP
backend/worker를 공유한 시험을 뜻했습니다. single-threaded Target HTTP server에
remote session 10개를 동시에 연결한 결과가 아닙니다. remote boundary는 직렬
text/tool smoke로 별도 확인했다고 기록되어 있습니다.

## 당시 관찰된 한계

- alternate prompt에서 구조화 function call 대신
  `tool_code ... fs.read(...)` 일반 content가 생성된 사례가 있었으며 adapter는
  이를 tool call로 위조하지 않았습니다.
- `thinking=false`에서는 요청 분석 문장이 channel-less content 앞에 노출된
  prompt가 있었습니다.
- `thinking=true`에서는 긴 reasoning이 SDK의 256-token 생성 한도를 소진해
  `reasoning_without_final_content`로 거부된 사례가 있었습니다.

따라서 당시 판정도 고정 fixture의 parser/transport 재현성에 한정되며 임의
prompt 응답 품질을 보증하지 않았습니다. 새 runtime이나 model artifact를
qualification할 때는 raw report와 redacted generation/tool/guardrail transcript를
새 provenance manifest와 함께 보존해야 합니다.
