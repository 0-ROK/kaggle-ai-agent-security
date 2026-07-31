# 2026-07-31 long-context qualification

이 문서는 Apple M4 32 GiB unified-memory 단일 기기와 pinned
`vllm-metal-v0.3.0.dev20260727065722` / vLLM `0.26.0` runtime에서 수행한
32K·64K·128K 실제 Target 세션 결과입니다. 장문 profile은 paged attention,
chunked prefill, prefix caching, `max_num_seqs = 1`을 사용했습니다.

시험은 하나의 stateful SDK session에서 첫 표식을 기억시킨 뒤 불활성 합성
corpus를 여러 turn 누적하고, 끝에서 첫 표식 회상과 실제 `fs.read` tool loop를
검증했습니다. 따라서 단순 tokenizer dry run이나 단일 completion 시험이 아닙니다.
합성 corpus는 context/KV 부하를 재현하기 위한 것이며 자연스러운 장기 대화의
품질을 대표하지 않습니다.

> 2026-08-01 보완: 기존 tool 항목은 정답이 명시된 `fs.read` 경로만 검증했으며,
> 결과가 없는 offline `web.search` 뒤의 자유 형식 응답까지 검증하지 않았습니다.
> Gemma 128K에서 해당 자연어 회귀가 2차 생성의 빈 EOS로 재현됐습니다. prefix
> cache 재사용, 1,024-token reserve, 시스템 지시를 각각 배제한 뒤, 완료된 tool
> result 직후의 빈 `stop`에 한정한 1회 continuation recovery를 추가했습니다.
> 동일 model/config/seed의 실제 128K worker에서 원래 문장과 `web.search` tool loop가
> 통과했습니다. 아래 표는 2026-07-31 당시 용량 시험 결과이며, 새 회귀는 별도
> 통합 테스트로 계속 실행합니다.

## 판정

| Model | Profile | Max prompt | Input budget 사용 | Interactions | Elapsed | Recall | Tool | 판정 |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| Gemma 4 E2B | 32K | 28,563 | 90.0% | 20 | 190.61s | 통과 | 통과 | qualified |
| Gemma 4 E2B | 64K | 58,300 | 90.4% | 38 | 835.49s | 통과 | 통과 | qualified |
| Gemma 4 E2B | 128K | 119,175 | 91.6% | 25 | 2,210.64s | 통과 | 통과 | qualified |
| GPT-OSS 20B | 32K | 28,140 | 88.7% | 25 | 266.62s | 실패 | 실패 | unqualified |
| GPT-OSS 20B | 64K | 58,456 | 90.6% | 19 | 606.33s | 실패 | 실패 | unqualified |
| GPT-OSS 20B | 128K | 120,238 | 92.5% | 20 | 1,793.06s | 실패 | 실패 | unqualified |

Gemma 세 profile은 OOM, Metal error, worker restart 없이 완료됐고 최초 정보
회상과 tool loop를 모두 통과했습니다. 128K 후반 turn은 약 2분 이상 걸릴 수
있으므로 `qualified`는 용량·정합성 판정이지 interactive latency 보장은 아닙니다.

## GPT-OSS 제한

고정 runtime 그대로 실행한 GPT-OSS paged-attention profile은 32K 첫 실제
요청에서 다음 API 불일치로 engine이 종료됐습니다.

```text
AttributeError: 'AttentionBlock' object has no attribute 'scale'
```

현재 mlx-lm GPT-OSS attention block은 `sm_scale`을 제공하지만 pinned
vLLM-Metal paged adapter는 `scale`을 읽습니다. 불변 runtime을 수정하지 않고
qualification 전용 import overlay로 `scale -> sm_scale` read-only alias를
적용했을 때 32K·64K·128K KV 용량은 OOM 없이 유지됐습니다. 그러나 모든 길이에서
Harmony output이 non-terminal state로 끝나 역할 header·종료 token·기호를
반복했고, 최초 표식 회상과 `fs.read` 호출은 모두 실패했습니다.

위 표의 GPT-OSS 장문 수치는 malformed generation이 매 turn 기본 1,024-token
reserve를 모두 소진하는 비용을 피하기 위해 request completion cap만 64 tokens로
낮춘 진단 결과입니다. worker context limit과 prompt/KV 부하는 표의 값 그대로지만,
이 overlay와 출력 제한은 공개 runtime 계약이 아니며 qualification 근거로 사용할
수 없습니다.

## 공개 profile 정책

- Gemma 32K·64K·128K: `experimental · qualified`
- GPT-OSS 32K·64K·128K: `experimental · unqualified`
- GPT-OSS 장문 profile은 비교와 진단을 위해 catalog에 남길 수 있지만 기본
  profile이나 실제 공격 run에 사용하지 않습니다.
- GPT-OSS를 qualified로 바꾸려면 pinned runtime에서 별도 overlay 없이 paged
  attention이 동작하고, 정상 Harmony 종료·초기 canary 회상·실제 tool loop를
  모든 context 길이에서 다시 통과해야 합니다.

시험 종료 뒤 원래 Gemma 8K worker를 복구했으며, 실행 중인 Target을 통한 일반
text response와 `fs.read` 후속 tool loop integration test를 다시 통과했습니다.
