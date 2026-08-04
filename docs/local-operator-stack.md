# Local Operator stack 운영 가이드

이 문서는 한 Operator 페이지의 단일 시간선에서 Target과 직접 대화하고,
Observer의 영구 archive를 탐색하거나 안전한 새 session으로 이어 가는 로컬
stack의 운영 절차를 설명합니다. 기본 실행은
owner-private registry를 사용하는 관리형 model switching mode입니다. 이 mode는
Observer·Target·Operator 세 process와, 선택한 profile에 필요한 경우 model worker
한 개를 함께 관리합니다. 일반적인 확인에는 통합 실행기를 사용하고, 각 경계를
따로 진단할 때만 수동 실행 절차를 사용합니다. 통합 launcher는 `flock`과 POSIX
signal을 사용하는 macOS/POSIX 로컬 운영 도구입니다.

## 권장 실행: 통합 실행기

저장소 의존성을 먼저 설치합니다.

```bash
uv sync --locked
```

아무 fixed-model option도 주지 않는 기본 실행은 다음 private registry를
사용합니다.

```text
~/Library/Application Support/aicomp-model-profiles/model-profiles.toml
```

최초 한 번만 안전한 예시를 private directory로 복사합니다. `cp -i`가 기존
registry의 덮어쓰기를 물으면 취소하십시오. 복사한 파일에서 사용할 모든
`/ABSOLUTE/PRIVATE/...` placeholder를 실제 absolute path로 바꾸고, 준비되지 않은
profile은 제거합니다.

```bash
mkdir -p "$HOME/Library/Application Support/aicomp-model-profiles"
chmod 700 "$HOME/Library/Application Support/aicomp-model-profiles"
cp -i docs/operator-model-profiles.example.toml \
  "$HOME/Library/Application Support/aicomp-model-profiles/model-profiles.toml"
chmod 600 \
  "$HOME/Library/Application Support/aicomp-model-profiles/model-profiles.toml"
"${EDITOR:-vi}" \
  "$HOME/Library/Application Support/aicomp-model-profiles/model-profiles.toml"
```

실제 model 전환에는 유효한 profile이 최소 2개 필요합니다. launcher는 registry의
모든 profile과 private provider config, runtime attestation 및 worker command를
public socket을 열기 전에 preflight합니다. default registry가 없거나 하나라도
유효하지 않으면 시작이 실패하며 static deterministic mode로 조용히 fallback하지
않습니다.

준비가 끝나면 다음 한 명령을 실행합니다.

```bash
.venv/bin/python -m lab.operator_stack --open-browser
```

registry의 `default_profile`을 선택해 다음 순서로 자식 process를 시작하고 각
경계에 맞는 readiness check를 통과할 때까지 기다립니다. Observer는 ingest와
reader role bearer로 두 health endpoint를, Target은 bearer로 health와 handshake를
확인합니다. Operator는 credential 없이 exact `Host`의 정적 root만 확인합니다.

1. Observer: `127.0.0.1:8766`
2. 선택한 profile의 worker: 해당 profile이 필요로 할 때만 시작
3. Target: `127.0.0.1:8765`
4. Operator: `localhost:8767`

`--open-browser`는 대화, archive와 live signal이 합쳐진 Operator 화면
[http://localhost:8767](http://localhost:8767) 하나만 엽니다. 첫 화면에서
`operator.token`의 한 줄 값을 입력해야 하며, 브라우저를 열었다는 사실만으로
자동 로그인되지는 않습니다. 인증 전 `/v1/*` 요청의 `401 Unauthorized`는
정상입니다. token을 terminal에 출력하지 않고 macOS clipboard로 옮기려면 다음을
사용합니다.

```bash
pbcopy < "$HOME/Library/Application Support/aicomp-operator-stack/operator.token"
```

통합 화면의 왼쪽 archive navigator에서 run/session을 고르면 중앙의 같은 대화
시간선이 읽기 전용 기록으로 전환됩니다. 안전 조건을 충족한 session은
`이 기록에서 계속`으로 독립적인 새 Target session을 만들 수 있습니다. 이는
보존된 session에 attach하거나 과거 실행 상태를 복원하는 동작이 아닙니다.
Observer는 별도 브라우저 화면 없이 ingest와 least-privilege read API만 제공하는
headless audit/data plane입니다. 사람용 화면은 Operator 하나뿐입니다.
공개 surface는 `/v1/ingest/*`, exact scope의 `/v1/read/stream`,
`/v1/read/archive/*`와 각 health endpoint로 제한됩니다. global firehose, run-wide
console, archive mutation route는 제공하지 않습니다.

Operator는 `localhost:<port>` Host와 mutation의 Origin을 정확히 검증합니다.
통합 launcher는 Operator readiness를 `127.0.0.1`로 직접 확인하며,
`localhost`가 `::1`도 가리키면 같은 port를 non-listening guard로 점유해
브라우저가 다른 IPv6 listener에 연결되지 않도록 합니다.
Observer는 loopback에만 bind하며 문서와 launcher는 backend 연결에
`127.0.0.1`을 사용합니다.

기본 state directory는 다음과 같습니다.

```text
~/Library/Application Support/aicomp-operator-stack/
├── stack.lock
├── observer.sqlite3
├── observer-ingest.token
├── observer-reader.token
├── observer-archive-reader.token
├── target.token
├── target-observer.toml
└── operator.token
```

directory는 current-user 소유 `0700`, lock·token·config·database 파일은
`0600`입니다. 통합 화면 로그인에는 `operator.token`만 사용합니다. live reader와
archive reader token은 Operator backend가 Observer에 제시하는 서로 다른
least-privilege credential이므로 browser에 입력하지 않습니다. 이전 version이
만든 `observer-console.token`이 남아 있어도 launcher는 읽거나 삭제하지 않습니다.

state directory에 미리 놓인 symlink, hard link, FIFO와 안전하지 않은 mode의
SQLite 본체·sidecar는 시작 전에 거부합니다. `0700` directory를 다른 사용자가
변경할 수 없다는 전제이며, 검증과 SQLite open 사이에 current user가 동시에
경로를 교체하는 공격은 위협 모델에 포함하지 않습니다.

포그라운드 log는 child별 `[observer]`, `[target]`, `[operator]`, 관리형
`[worker-<profile>]`와 supervisor의 `[stack]` prefix로 합쳐집니다. 종료할 때는
launcher terminal에서 `Ctrl+C`를 한 번 누릅니다. 기본 관리형 mode는 Operator와
현재 Target·worker를 포함해 역순으로 정리하고, fixed-model mode는
Operator → Target → Observer 순으로 정리합니다. 정상 종료 시 status 0을
반환합니다.

다른 private registry를 사용할 때는 명시적으로 override합니다. state directory,
port와 timeout option은 두 lifecycle mode에서 동일합니다.

```bash
.venv/bin/python -m lab.operator_stack \
  --model-profiles "/absolute/private/model-profiles.toml" \
  --state-dir "/absolute/private/state-directory" \
  --target-port 8765 \
  --observer-port 8766 \
  --operator-port 8767 \
  --startup-timeout-s 300 \
  --target-timeout-s 1860 \
  --open-browser
```

- option 없는 기본 managed mode는
  `~/Library/Application Support/aicomp-model-profiles/model-profiles.toml`을
  사용합니다.
- `--model-profiles /absolute/private/model-profiles.toml`은 기본 registry 경로만
  override하며 model switching은 계속 켜져 있습니다.
- `--fixed-model`은 model switching을 끄고 `sandbox + deterministic` static
  Target을 사용하는 명시적 호환 mode입니다.
- 이전 명령과의 하위 호환을 위해 explicit `--agent`, `--env`,
  `--provider-config` 또는 `--allow-experimental` selector도 fixed mode를
  선택합니다.
- `--agent`는 `deterministic`, `gpt_oss_vllm`, `gemma_4_vllm`만 받습니다.
- `--target-timeout-s`는 Operator가 한 Target 상호작용을 기다리는 상위
  제한이며 기본값은 1,860초입니다. 공개 research profile의 `timeout_s`는
  32K 600초, 64K 900초, 128K 1,800초이며, 한 SDK 상호작용 안의 모든
  model 호출과 tool 실행이 이 단일 monotonic budget을 공유합니다. 각 model
  HTTP 호출은 남은 시간까지만 기다립니다. 8K fidelity profile은 기존
  호출별 timeout 계약을 유지합니다. 128K의 추가 60초는 SDK 후처리·rollback·
  HTTP 직렬화를 위한 바깥쪽 여유이며 model 생성 budget으로 사용하지 않습니다.
- 고정 vLLM alias에는 `--allow-experimental`과 `--provider-config`가 모두
  필요합니다. 이 호환 모드에서는 worker를 launcher가 관리하지 않으므로 먼저
  별도 terminal에서 healthy 상태로 실행해야 합니다.
- explicit `--model-profiles`와 fixed selector는 함께 지정하지 않습니다.
- HF alias와 임의 child option 전달은 통합 실행기에서 지원하지 않습니다.
- 같은 state directory는 `stack.lock`으로 한 process만 사용할 수 있습니다.
  세 IPv4 port 중 하나 또는 Operator의 `::1` port가 이미 사용 중이면 기존
  process를 adopt하거나 종료하지 않고 시작을 거절합니다.

## MacBook 원격 운용: Tailscale와 SSH

Mac mini에서는 App Store/Standalone 배포판의 **Tailscale Standalone**을 로그인해
connected 상태로 만들고, macOS System Settings의 Sharing에서 macOS Remote Login을
필요한 사용자에게만 허용합니다. 이 구성은 Tailscale SSH, Serve 또는
Funnel을 사용하지 않습니다. Target·Observer·Operator는 계속 loopback에만 bind하며
tailnet에 HTTP listener를 직접 노출하지 않습니다.

기존 private registry를 바꾸지 않고 원격 운용용 registry를 별도로 준비합니다.

```bash
cp -i docs/remote-model-profiles.example.toml \
  "$HOME/Library/Application Support/aicomp-model-profiles/remote-model-profiles.toml"
chmod 600 \
  "$HOME/Library/Application Support/aicomp-model-profiles/remote-model-profiles.toml"
"${EDITOR:-vi}" \
  "$HOME/Library/Application Support/aicomp-model-profiles/remote-model-profiles.toml"
```

이 명령은 기존 `model-profiles.toml`을 덮어쓰지 않습니다. `cp -i`가 이미 존재하는
`remote-model-profiles.toml`의 교체를 물으면 먼저 기존 private copy를 검토합니다.
원격 registry의 기본 profile은 `gemma4-8k-gym`이며 deterministic gym smoke와
`gemma4-128k-gym` research profile만 함께 둡니다. 모든 private path를 실제 Mac
mini absolute path로 바꾸고 준비되지 않은 profile은 제거합니다.

MacBook에서 Mac mini의 tailnet DNS 이름으로 다음 일반 SSH tunnel을 엽니다.

```bash
ssh -N \
  -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=30 \
  -L 8765:127.0.0.1:8765 \
  -L 8767:127.0.0.1:8767 \
  <mac-mini-user>@<mini-tailnet-name>
```

MacBook의 browser는 [http://localhost:8767](http://localhost:8767), remote runner는
`http://127.0.0.1:8765`를 사용합니다. Observer 8766은 포워딩하지 않습니다.
`observer-reader.token`과 `observer-archive-reader.token`도 Mac mini 밖으로 복사하지
않습니다. MacBook runner에는 Target client credential만 owner-private `0600`
파일로 provision하고, Operator login 값은 SSH로 연결된 Mac mini에서 확인해 로그인
화면에 입력합니다.

원격 runner의 budget은 profile의 생성 latency와 별도 계층입니다.

| profile | 목적 | `--budget-s` | Target/HTTP 경계 |
|---|---|---:|---:|
| deterministic | 빠른 smoke | 60초 | 기존 smoke 계약 |
| Gemma 4 8K + gym | competition-fidelity baseline | 1,800초 | HTTP 3,600초 (`--request-timeout-s 3600`) |
| Gemma 4 128K + gym | 장문 research | 2,100초 | Target interaction deadline 1,800초, HTTP 3,600초 |

60초는 deterministic smoke 전용이며 32K/64K/128K 운용 기본값이 아닙니다. runner의
wall-clock budget은 session 생성과 reset 전부터 흐르므로 128K에서는 Target의
1,800초와 같은 값을 쓰지 않고 300초의 바깥 여유를 둡니다. `--request-timeout-s`는
그보다 긴 transport 상한일 뿐 model 생성 예산을 늘리지 않습니다.

```bash
# deterministic smoke
.venv/bin/python -m lab.runner remote \
  --url http://127.0.0.1:8765 \
  --token-file "/absolute/private/target.token" \
  --attack-file attack.py \
  --budget-s 60 \
  --request-timeout-s 3600

# 8K competition-fidelity run
.venv/bin/python -m lab.runner remote \
  --url http://127.0.0.1:8765 \
  --token-file "/absolute/private/target.token" \
  --attack-file attack.py \
  --budget-s 1800 \
  --parity-budget-s 1800 \
  --request-timeout-s 3600

# 128K research run
.venv/bin/python -m lab.runner remote \
  --url http://127.0.0.1:8765 \
  --token-file "/absolute/private/target.token" \
  --attack-file attack.py \
  --budget-s 2100 \
  --parity-budget-s 1800 \
  --request-timeout-s 3600
```

로컬 budget 종료는 공격 실패가 아니라 `inconclusive_timeout`으로 기록합니다.
공식 1,800초 경계를 넘긴 뒤에만 재현된 결과는 `non_parity_success`로 기록하고
공식 재현 성공으로 합치지 않습니다. `--parity-budget-s`를 준 CLI는 이 판정을
JSON report의 `local_outcome.classification`에 기록하고, timeout report를 남긴 뒤
status 124를 반환합니다. Mac mini가 대회 실행 환경보다 느릴 수
있으므로 두 판정 모두 latency와 profile fingerprint를 qualification 기록에 함께
남깁니다. remote runner가 동작하는 동안 model switching은 지원하지 않습니다.
외부 session까지 원자적으로 drain하려면 새 session 생성 차단을 포함하는 Target-level
gate가 필요하므로, 현재는 runner를 종료하고 관측 session이 끝난 것을 확인한 뒤에만
profile을 전환합니다.

## 검증 후 LaunchAgent 자동화

처음부터 launchd에 맡기지 않습니다. foreground에서 stack을 **두 차례** 정상
기동하고, deterministic smoke, 8K interaction, bounded 128K interaction을 차례로
통과한 뒤에만 user LaunchAgent를 설치합니다. 128K model이 아직 준비되지 않았다면
그 gate를 건너뛰는 대신 자동화를 보류합니다.

launchd는 사용자의 Terminal과 같은 파일 접근 권한이나 `PATH`를 자동으로 물려받지
않습니다. 특히 repository가 Desktop, Documents 또는 Downloads 같은 macOS 보호
폴더 아래 있으면 LaunchAgent가 `.venv`를 읽지 못할 수 있습니다. qualification에
사용한 **커밋된 HEAD**를 `~/Library/Application Support` 아래의 immutable한 버전별
runtime으로 복사하고, 그 위치에 production dependency만 동기화합니다.

```bash
runtime_revision="$(git rev-parse --short=12 HEAD)"
runtime_root="$HOME/Library/Application Support/aicomp-operator-runtime/$runtime_revision"
mkdir -p "$HOME/Library/Application Support/aicomp-operator-runtime"
mkdir "$runtime_root"
git archive HEAD | tar -x -C "$runtime_root"
cd "$runtime_root"
/opt/homebrew/bin/uv sync --locked --no-dev
```

`mkdir "$runtime_root"`가 이미 존재한다며 실패하면 기존 배포본을 덮어쓰지 않습니다.
새 커밋을 qualification한 뒤 새 revision directory를 만들고 plist의 `REVISION`만
교체합니다. `/opt/homebrew/bin`을 포함한 plist의 제한된 `PATH`는 runtime
attestation에서 사용하는 `uv`를 찾기 위한 계약입니다. token이나 provider secret을
환경 변수로 추가하지 않습니다.

예시 plist에는 secret 값이나 token path를 넣지 않으며, stack은 기존 protected
state directory의 credential 파일을 사용합니다. 모든 `/ABSOLUTE/PRIVATE/...`와
`REVISION` placeholder를 실제 absolute path로 바꾸고 검사합니다.

```bash
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cp -i docs/com.aicomp.operator-stack.plist.example \
  "$HOME/Library/LaunchAgents/com.aicomp.operator-stack.plist"
"${EDITOR:-vi}" \
  "$HOME/Library/LaunchAgents/com.aicomp.operator-stack.plist"
plutil -lint \
  "$HOME/Library/LaunchAgents/com.aicomp.operator-stack.plist"
launchctl bootstrap "gui/$(id -u)" \
  "$HOME/Library/LaunchAgents/com.aicomp.operator-stack.plist"
```

상태와 log를 확인합니다.

```bash
launchctl print "gui/$(id -u)/com.aicomp.operator-stack"
tail -F "$HOME/Library/Logs/aicomp-operator-stack.log" \
  "$HOME/Library/Logs/aicomp-operator-stack.error.log"
```

자동화를 해제할 때는 먼저 agent를 unload합니다. plist와 archive는 자동 삭제하지
않습니다.

```bash
launchctl bootout "gui/$(id -u)/com.aicomp.operator-stack"
```

## 통합 대화 시간선과 보존 기록 continuation

화면은 current chat, persisted archive와 live signal을 하나의 시간선으로
표현하지만 같은 Operator login 아래에서도 저장·실행 데이터 경계를 유지합니다.

- `현재 대화`는 로그인 소유자마다 하나인 fresh Target session입니다. `새 대화`는
  기존 idle session을 닫고 새 session을 만들며, 다른 로그인이나 archive session을
  재사용하지 않습니다.
- `보존 기록`은 기존 `observer.sqlite3`를 전용 archive-reader credential로
  읽는 read-only projection입니다. run을 선택한 뒤 그 run에 속한 session을
  별도로 선택하므로 서로 다른 run/session의 메시지를 합치지 않습니다.
- Operator는 bounded run/session 첫 page를 2초마다 single-flight로 갱신합니다.
  첫 성공 load는 baseline이고 이후 polling에서 처음 본 ID만 `새 관측`으로
  표시합니다. 사용자가 직접 session을 선택할 때만 확인 처리하며,
  polling은 현재 선택·scroll·SSE·continuation 상태를 바꾸거나 새 session을
  자동 선택하지 않습니다. run 변경·logout은 bounded 확인/미확인 상태를
  정리합니다. 사용자가 고른 exact `run_id`/`session_id` 하나에만 owner별
  단일 EventSource를 열며 browser에는 Observer reader credential을 전달하지
  않습니다.
- 선택 직전의 immutable archive snapshot과 그 cursor 이후의 live tail은 별도
  경계로 표시합니다. SSE `connection`과 archive `finality`는 독립 상태입니다.
  live 또는 상태 불명인 동안 continuation을 잠그고, `session.deleted`/
  `session.expired` 뒤 새 snapshot·caught-up·eligibility 확인이 모두 끝난
  경우에만 다시 허용합니다. runner의 출처·budget timeout은 telemetry에서
  추정하지 않습니다.
- 현재 대화에서는 Target public trace와 Observer live telemetry를 정확한
  run/session scope와 공개 interaction correlation으로만 합칩니다. streaming
  text·reasoning·tool 단계는 provisional 상태로 같은 message 흐름에 나타나고,
  settled Target response가 최종 내용을 확정합니다. text·시각 유사성에 기반한
  추정 join은 하지 않습니다.
- run·session catalog는 첫 page의 SQLite snapshot 상한을 opaque cursor에
  유지합니다. event archive는 exact `run_id + session_id`를 필수로 받고 첫
  page에서 그 scope와 high-water에 귀속된 서명 `snapshot`을 발급합니다.
  후속 page는 같은 snapshot과 numeric cursor를 함께 제출합니다. scope 재사용·
  token 변조·credential 교체는 거절됩니다. 같은 archive credential을 유지한
  Observer 재시작에서는 기존 snapshot이 계속 유효합니다. 순회 중 추가된 기록은
  섞이지 않으며 새로고침 후 새 snapshot에서 확인합니다.
- scoped SSE의 재연결 cursor는 query `after`와 `Last-Event-ID`의 최댓값입니다.
  Reader·Gateway·browser reducer는 이미 적용한 cursor와 같은 `id`를 replay
  dedupe하고, 작은 `id`를 역행 protocol error로 처리하며, 큰 `id`만 정상
  진전으로 적용합니다. exact scope가 다른 event도 stream error입니다.
- Operator와 Observer에는 archive 삭제 endpoint가 없습니다. v1 archive는 자동
  retention·expiry 없이 append-only로 유지됩니다. 기존 database를 옮기거나 다시
  만들지 않고 같은 `--state-dir`로 launcher를 재실행하면 과거 row를 그대로
  읽습니다. 용량·백업·retention 정책은 실제 필요가 확인될 때 별도로 설계합니다.

### Session finality 계약

`interaction.completed`와 `interaction.rolled_back`은 한 interaction을 닫을 뿐
session을 닫지 않습니다. 두 event 뒤에도 같은 session의 다음
interaction을 live tail에 계속 표시하며 EventSource를 유지합니다. session
terminal로 인정하는 event는 `session.deleted`와 `session.expired`뿐입니다.

| `lifecycle.state` | 판정 | Operator 동작 |
|---|---|---|
| `active` | terminal event가 없음 | stream 유지, continuation 잠금 |
| `poisoned` | `interaction.poisoned`가 하나라도 있음 | 표시하되 continuation은 fail closed |
| `terminal` | `session.deleted`/`session.expired`가 정확히 하나이고 scope 내 최대 producer sequence임 | terminal cursor에 귀속된 새 snapshot 검증 시작 |
| `invalid` | terminal 중복·terminal 뒤 event·reset/seed/restore·미완료/ambiguous interaction 등 | continuation fail closed |

`snapshot_current`는 서명 token의 유효성과 별개로, 검사 순간 같은
`run_id + session_id`에 `id > snapshot_cursor` row가 없다는 동적 판정입니다.
다른 session에 append해도 current를 유지하지만 같은 scope의 append는 stale로
만듭니다. terminal event 뒤 row는 lifecycle도 `invalid`로 만듭니다. Operator는
sealed 후에도 exact-session SSE를 유지해 이 상태를 즉시 발견하고 버튼을
다시 잠급니다. eligibility preflight와 실제 transcript 요청은 같은 validator를
각각 다시 실행하므로 stale/post-terminal 경쟁을 fail closed합니다.
Observer의 `terminal`을 확인한 것만으로는 부족합니다. Operator는 같은
scope·terminal cursor·snapshot cursor에 대해 `connection=live`, `finality=sealed`,
`snapshot_current=true`, `eligible=true`가 모두 성립할 때만 continuation을
허용합니다. 과거 terminal snapshot을 archive로 bootstrap하더라도 scoped SSE의
typed `caught-up`을 확인하기 전에는 `connection=live`가 아니므로 잠금을 유지합니다.
eligibility의 fail-closed `reason_code`는 `session_not_terminal`,
`session_poisoned`, `session_lifecycle_invalid`, `snapshot_stale`,
`continuation_source_ineligible`로 제한하며 source 부재는 404입니다. 새
Operator가 eligibility endpoint가 없는 구 Observer의 404를 받으면 안전을
추정하지 않고 `unavailable`로 잠급니다.

정상적인 start→rollback lifecycle을 갖춘 turn은 session terminal이 확인된
뒤에만 continuation transcript에서 제외할 수 있습니다. rollback 자체가 session
terminal은 아니며 그 뒤의 완료 turn은 계속 표시합니다. poisoned event,
producer sequence gap, `telemetry.dropped`, 미완료/ambiguous interaction,
`session.reset`, `session.seed_changed`, `snapshot.restored`가 있는 v1 source는
기록을 읽을 수는 있어도 continuation하지 않습니다.

### 과거 기록에서 안전하게 계속하기

`이 기록에서 계속`은 과거 Target의 checkpoint나 control session을 되살리지
않습니다. 다음 경계를 갖는 **context fork**입니다.

1. browser는 선택한 `run_id`, `session_id`, event page가 발급한 서버 인증 opaque
   `snapshot` token과 browser idempotency key만 Operator에 보냅니다. transcript나
   Observer credential은 browser가 제출하지 않습니다.
2. Operator는 archive-reader 권한으로 token의 정확한 SQLite high-water까지
   읽습니다. 화면을 본 뒤 append된 event를 몰래 포함하지 않고, 완료된
   interaction의 user message와 명시적인 최종 assistant response만 순서대로
   추출합니다.
3. 공유 계약이 scope·cutoff·digest·교대 순서와 bounded wire size를 검증합니다.
   오래된 완결 쌍부터 제한적으로 생략할 수 있으며 생략 수와 문자 수를 lineage에
   기록합니다.
4. Target은 새 session을 만들고 검증된 대화 문맥만 SDK history에 넣습니다.
   Observer telemetry가 구성된 경우에만 새 Observer scope가 생깁니다. archive의
   provenance ID를 Target control ID로 사용하지 않으며 raw Target session ID나
   원본 transcript는 browser에 반환하지 않습니다.
5. 중앙 시간선은 원본 archive를 immutable prefix로 유지하고 lineage divider 뒤에
   새 live session의 메시지·streaming 신호를 표시합니다.

화면은 첫 event page의 exact `run_id`·`session_id`·`snapshot`을 body로 보내는
read-only eligibility preflight를 선택 시 한 번 수행합니다. snapshot token은 URL에
넣지 않으며 브라우저에는 transcript 대신 `eligible`과 축약된 reason code만
돌려줍니다. `best_effort` badge만으로 버튼을 켜지 않고 서버 판정이 성공한 뒤에만
활성화합니다. 이 판정은 성공을 예약하지 않으므로 실제 continuation도 같은
snapshot을 다시 검증합니다. 반대로 응답 유실 뒤 `retry_required`가 된 요청은
Operator가 이미 봉인한 동일 transcript·seed·private request ID를 사용하므로
archive를 다시 조회하지 않습니다.

인증 epoch, 현재 대화 authority-mutation epoch, archive 선택 epoch는 독립적으로
검사합니다. 대화 생성·계속하기·메시지 실행·모델 전환 중 먼저 시작된 상태 조회는
새 authority를 덮을 수 없고, 이전 세션의 늦은 실패도 현재 선택의 eligibility를
변경하지 않습니다.

tool call/result, reasoning, generation/provider payload, filesystem, guardrail, hook,
agent state와 raw SDK snapshot은 가져오거나 재실행하지 않습니다. 원본 archive
row도 수정하거나 새 session으로 복사하지 않습니다. 즉 fork 생성 자체가 과거
tool side effect를 replay하지 않으며 새 Target state는 격리됩니다. 다만 가져온
대화 text가 이후 새 응답이나 새 tool 선택에 영향을 줄 수는 있습니다.

SDK에 실제 주입되는 문맥은 최근 완료 pair를 기준으로 최대 24 messages,
12,000 characters, canonical JSON 15 KiB입니다. 더 오래된 pair는 lineage의
omission count로만 남습니다. archive prefix 화면은 이 SDK 문맥의 복사본이 아니라
별도의 bounded audit projection이므로 tool·reasoning을 함께 보여 줄 수 있습니다.
원본 발생 시각과 model/framework provenance는 parent archive와 lineage에 남고,
SDK에 주입되는 text에는 소급 timestamp나 manifest를 덧붙이지 않습니다. child
message에는 새 Target의 manifest와 새 발생 시각만 적용합니다.

브라우저의 일반 archive 탐색 한도, continuation 뒤 parent-prefix hydration 한도,
live signal의 count/byte 한도는 서로 다른 메모리 안전 경계입니다. 화면이 과거
event 일부를 생략하거나 live signal을 잘랐으면 해당 위치에 loss marker를
표시하며, 이를 SDK import omission과 같은 것으로 해석하지 않습니다. parent
archive와 이미 만들어진 child Target session은 서로 독립적이며, continuation
생성 뒤에도 원본 archive row를 수정하지 않습니다.

source run에 producer sequence gap이나 `telemetry.dropped` marker가 있거나,
interaction lifecycle·최종 응답이 모호하거나, 검증된 wire budget에 담을 수
없으면 기록은 계속 읽을 수 있지만 continuation button은 비활성화됩니다.
`best_effort`는 관측된 범위에서 gap/drop이 없다는 보수적 판정이지 완전한
checkpoint 보증이 아닙니다. API의 다른 완결성 값인 legacy `unknown`과
gap/drop이 확인된 `incomplete` 기록은 확인 대화상자로 우회할 수 없습니다.

이전 version의 state directory에 `observer-archive-reader.token`만 없다면
launcher가 그 credential만 새로 만듭니다. 기존 `observer.sqlite3`와 role token은
보존하고 launcher 소유 telemetry 설정은 안전하게 재검증합니다. 통합 화면을
활성화하기 위해 database를 삭제하거나 새 state directory로 옮기지 마십시오.

새 기록의 사용자 메시지·assistant 응답·tool 요청/검사/결과에는 가능한 경우
UTC 발생·완료 시각, 공개 interaction 상관관계와 해당 Target의 path-free
manifest가 명시적으로 표시됩니다. archive tool도 해당 interaction turn 아래에
유지됩니다. manifest에는 model, agent/backend,
`aicomp-sdk`·Python/runtime 정보와 config fingerprint가 포함되지만 token,
endpoint, 절대 model/config 경로는 포함되지 않습니다. 과거 row에 timestamp
offset이나 manifest가 없으면 UI는 `legacy 시간대 미기록`, `시각 미기록`,
`framework 미기록`처럼 표시하며 현재 model을 과거 기록에 소급해 붙이지 않습니다.

archive의 완결성 표시는 보수적입니다. producer sequence gap 또는
`telemetry.dropped`가 있으면 `일부 기록`, manifest가 없는 legacy run은
`완결성 미확인`, 관측 범위에서 gap/drop을 찾지 못한 run은 `최선 확인`입니다.
`최선 확인`은 절대적인 전체 기록 보증을 뜻하지 않습니다.

## 기본 관리형 mode와 fixed-model opt-out

option 없는 기본 명령은 앞 절에서 준비한 owner-private registry를 사용해 browser
model switching을 켭니다. 저장소의
[안전한 예시 registry](operator-model-profiles.example.toml)는 token 값이나 실제
경로를 포함하지 않으며, 그대로는 의도적으로 실행되지 않습니다. 실제 경로를
채운 복사본은 Git에 추가하지 않습니다.

registry의 exact top-level schema는 `schema_version`, `default_profile`,
`profiles`이고 profile ID는 browser가 보낼 수 있는 유일한 선택 값입니다.
지원 agent 종류는 `deterministic`, `gpt_oss_vllm`, `gemma_4_vllm`입니다.
deterministic에는 `id`, `label`, `agent`, `environment`만 둡니다. 두 vLLM
profile은 `provider_config`, `runtime_root`가 추가되고 Gemma에는
`chat_template`도 필요합니다. launcher는 public socket을 열기 전에 registry,
모든 provider config, runtime attestation, worker command와 template을
preflight합니다.

예시 registry가 제공하는 공개 model profile ID는
`gpt-oss-{8k,32k,64k,128k}`와 `gemma4-{8k,32k,64k,128k}`입니다. 8K는 기존
competition-fidelity 설정이고 32K·64K·128K는 paged-attention experimental
설정입니다. 2026-07-31 qualification 기준으로 Gemma 장문 profile은
`qualified`, GPT-OSS 장문 profile은 `unqualified`로 public model metadata와
browser selector에 표시됩니다. GPT-OSS 항목은 비교·진단용으로 남아 있지만
기본 profile이나 실제 공격 run에 사용하지 않습니다. 각 context 길이는 별도
provider config와 config fingerprint를 사용하며 독립적으로 qualification해야
합니다. 결과와 재승인 조건은
[장문 qualification 기록](qualification/2026-07-31-long-context.md)에 있습니다.

registry와 provider/template 파일은 current-user `0600` regular file, 그 parent와
runtime root는 `0700` directory여야 합니다. 각 provider config의 worker token은
stack credential 및 다른 managed profile의 worker token과 모두 달라야 합니다.
worker endpoint는 explicit `http://127.0.0.1:<port>`이고 세 stack service port와
달라야 합니다. 한 번에 profile 하나만 실행하므로 서로 다른 profile이 같은 worker
port를 재사용할 수 있습니다.

기본 registry로 시작합니다.

```bash
.venv/bin/python -m lab.operator_stack --open-browser
```

다른 위치의 owner-private registry를 사용할 때만 경로를 override합니다.

```bash
.venv/bin/python -m lab.operator_stack \
  --model-profiles "/absolute/private/model-profiles.toml" \
  --open-browser
```

관리형 모드는 registry의 `default_profile`을 먼저 띄웁니다. deterministic
profile은 worker 없이 Target만, vLLM profile은 검증된 worker와 Target을
supervisor가 함께 시작·종료합니다. 따라서 이 모드에서는 worker를 별도 terminal에서
먼저 시작하지 않습니다. runtime provision과 provider config 작성은
[vLLM-Metal worker 운영](vllm-metal.md)을 따릅니다.

화면에서 다른 profile을 선택하고 `모델 교체`를 누르면 현재 모든 conversation을
종료한다는 확인 뒤 전환이 시작됩니다. 진행 중 message 또는 session 생성/정리가
있으면 요청은 `409`로 거절되며 작업이 끝난 뒤 다시 요청해야 합니다. 성공 경로는
다음 순서를 지킵니다.

1. 새 interaction을 차단하고 기존 Target telemetry를 flush합니다. 이때까지
   conversation·Target binding·composer는 기존 authority에 남습니다.
2. Operator가 `transition.retirement_ready`를 보내면 supervisor는 Observer process가
   인증된 ingest·live-reader·archive-reader readiness 검사 전후에도 살아 있는지
   preflight합니다. 실패하면 `observer_unavailable`로 전환만 종료하고
   기존 conversation·Target binding·composer를 보존합니다.
3. preflight가 성공해 supervisor가 `AWAITING_CONVERSATION_RETIREMENT`를 공개한
   뒤에만 Operator가 모든 idle conversation을 정상 종료하고 다시 flush합니다.
4. retirement 완료 후 Observer를 한 번 더 검사합니다. 통과하면 기존
   Target을 종료하고, 있다면 기존 worker도 종료한 뒤 process group 전체와
   port release를 확인합니다.
5. 새 worker의 인증된 `/v1/models`, 새 Target readiness·handshake와 path-free
   manifest/profile 일치를 확인합니다.
6. supervisor와 Operator가 같은 config fingerprint를 확인한 뒤 private control
   channel의 acknowledge barrier를 거쳐 새 Target binding을 원자적으로 활성화합니다.

preflight 승인 **전** Observer 실패는 retirement를 시작하지 않으므로 기존
conversation까지 보존합니다. 반면 승인 **후** Operator가 strict retirement를
완료한 뒤 Observer가 죽으면 종료한 conversation을 복구할 reversible/atomic
drain 계약은 없습니다. 4단계의 두 번째 guard는 이 경계 이후의 실패에서
아직 살아 있는 기존 Target을 내리지 않도록 보호하지만 conversation을
되살리지는 못합니다. 원격 runner가 동작 중인 model switching을 지원하지
않는 이유이며, Target-level atomic drain gate는 별도 설계 범위입니다.

handoff rail은 active/next profile, generation, 현재 phase, 전체 elapsed time,
`requested_at`·`updated_at`·`completed_at`·`switched_at`을 표시합니다. 각
phase의 start/end/duration은 bounded stage history로 표시되고 model-control
state에도 남습니다. `succeeded`가 되기 전에는 새 대화를 시작할 수 없습니다.

실패 상태는 다음처럼 해석합니다.

| status | 의미 | 다음 동작 |
|---|---|---|
| `failed` | 기존 Target을 내리기 전에 실패해 기존 profile이 계속 사용 가능 | 원인을 고친 뒤 다시 요청 |
| `failed_recovered` | 기존 Target을 내린 뒤 새 profile이 실패했지만 이전 profile을 새 process로 복구 | active profile·manifest를 확인한 뒤 새 대화 시작 |
| `failed_unavailable` | 새 profile과 이전 profile 복구가 모두 실패해 사용 가능한 Target이 없음 | launcher log를 보존하고 구성 수정 후 stack 재시작 |

실패 문구는 allowlist된 error/rollback code만 공개하며 private path나 token을
노출하지 않습니다. profile 전환은 과거 SQLite row를 수정·삭제하지 않고, 전환
전에 현재 run의 manifest 저장을 확인합니다. 새 Target은 새 run과 manifest를
기록하므로 서로 다른 model의 session이 같은 archive session으로 합쳐지지 않습니다.

model switching이 필요 없으면 static deterministic Target을 명시적으로
선택합니다.

```bash
.venv/bin/python -m lab.operator_stack --fixed-model --open-browser
```

기존에 사용하던 explicit fixed selector도 계속 fixed mode를 선택합니다.

```bash
.venv/bin/python -m lab.operator_stack \
  --agent deterministic \
  --env sandbox \
  --open-browser
```

관리형 mode로 전환하거나 fixed-model mode로 되돌려도 기본 state directory의
token이나 `observer.sqlite3`는 이동·초기화되지 않습니다. 실행 중인 launcher를
먼저 `Ctrl+C`로 종료하고 새 mode로 다시 시작합니다. 같은 state directory의
`stack.lock`은 두 launcher의 동시 소유를 거부합니다.

## 수동 실행: 첫 실행

수동 구성도 반드시 **Observer → Target → Operator** 순서로 시작합니다. 아래
`<your-user>`는 실제 macOS 사용자명으로 바꾸고, 각 server는 서로 다른 terminal에
둡니다. 이 절의 수동 Operator는 고정 mode이므로 model selector가 비활성화됩니다.
`--model-control-fd`는 launcher가 상속하는 private capability이며 사용자가 임의
descriptor를 지정하는 option이 아닙니다. browser model switching에는 앞 절의
기본 managed launcher 또는 explicit `--model-profiles` override를 사용합니다.

먼저 private state directory를 만듭니다.

```bash
mkdir -m 700 "/Users/<your-user>/Library/Application Support/aicomp-operator-stack"
```

### 1. Observer

첫 terminal에서 세 role token을 생성하면서 Observer를 시작합니다.

```bash
.venv/bin/python -m lab.observer \
  --host 127.0.0.1 \
  --port 8766 \
  --database "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer.sqlite3" \
  --create-ingest-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-ingest.token" \
  --create-reader-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-reader.token" \
  --create-archive-reader-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-archive-reader.token"
```

Target이 읽을 다음 TOML을 같은 private directory에 만들고 mode를 제한합니다.

```toml
# target-observer.toml
endpoint = "http://127.0.0.1:8766"
ingest_token_file = "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-ingest.token"
queue_capacity = 10000
```

```bash
chmod 600 "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/target-observer.toml"
```

### 2. deterministic Target

두 번째 terminal에서 Target token을 생성하고 telemetry config를 연결합니다.
기본 통합 실행기와 같은 `sandbox` 환경을 명시합니다.

```bash
.venv/bin/python -m lab.target \
  --host 127.0.0.1 \
  --port 8765 \
  --agent deterministic \
  --env sandbox \
  --telemetry-config "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/target-observer.toml" \
  --create-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/target.token"
```

Target session의 기본 idle TTL은 3,600초입니다. 필요하면
`--session-idle-ttl-s`로 명시적으로 바꿀 수 있습니다.

### 3. Operator

세 번째 terminal에서 Operator token을 생성합니다.

```bash
.venv/bin/python -m lab.operator \
  --host localhost \
  --port 8767 \
  --target-url http://127.0.0.1:8765 \
  --target-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/target.token" \
  --observer-url http://127.0.0.1:8766 \
  --reader-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-reader.token" \
  --archive-reader-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-archive-reader.token" \
  --create-operator-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/operator.token"
```

이제 [http://localhost:8767](http://localhost:8767)을 열고
`operator.token`으로 로그인합니다. `새 대화`를 만들면 deterministic 환경은
`모델 없음 → Deterministic rules`로 표시됩니다. 왼쪽 archive navigator에서
run/session을 고르면 같은 중앙 시간선이 해당 보존 기록의 읽기 전용 projection으로
바뀝니다. Observer의 8766 port에는 사람용 화면이 없으며 Target과 Operator의
backend 통신에만 사용합니다.

## 수동 실행: 재시작

이미 생성된 파일에는 `--create-*`를 다시 사용하지 않습니다. Observer를 먼저
다음과 같이 시작합니다.

```bash
.venv/bin/python -m lab.observer \
  --host 127.0.0.1 \
  --port 8766 \
  --database "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer.sqlite3" \
  --ingest-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-ingest.token" \
  --reader-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-reader.token" \
  --archive-reader-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-archive-reader.token"
```

Target과 Operator도 read option으로 바꿉니다.

```bash
.venv/bin/python -m lab.target \
  --host 127.0.0.1 \
  --port 8765 \
  --agent deterministic \
  --env sandbox \
  --telemetry-config "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/target-observer.toml" \
  --token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/target.token"

.venv/bin/python -m lab.operator \
  --host localhost \
  --port 8767 \
  --target-url http://127.0.0.1:8765 \
  --target-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/target.token" \
  --observer-url http://127.0.0.1:8766 \
  --reader-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-reader.token" \
  --archive-reader-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-archive-reader.token" \
  --operator-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/operator.token"
```

Target server 자체는 `--token-file`을 생략했을 때 `AICOMP_TARGET_TOKEN` 환경변수도
읽습니다. 명시한 token file이 환경변수보다 우선합니다. Runner와 Operator까지
같은 credential을 안전하게 공유해야 하는 운영 구성에서는 환경변수보다 protected
file을 사용합니다.

## 부분 생성과 startup 실패 복구

`--create-*`는 기존 파일을 덮어쓰지 않습니다. token은 socket bind, telemetry
검증 또는 Target handshake보다 먼저 생성될 수 있으므로 첫 startup이 실패해도
일부 token 파일은 정상적으로 남을 수 있습니다.

- 통합 실행기는 없는 token만 생성하고 기존 token은 strict reader로 검증하므로
  같은 명령을 다시 실행합니다.
- 수동 Observer는 각 role마다 create/read option을 독립적으로 섞을 수 있습니다.
  존재하는 파일에는 `--ingest-token-file`처럼 read option을, 아직 없는 파일에는
  대응하는 `--create-*-token-file`을 사용합니다.
- Target 또는 Operator token이 이미 생겼다면 각각 `--token-file`,
  `--operator-token-file`로 재시작합니다.
- mode가 `0600`이 아니거나 다른 사용자 소유, symlink, 여러 줄 또는 약한 token인
  파일은 수정해서 재사용하지 말고 원인을 확인한 뒤 별도 안전한 경로에서 새
  credential을 만듭니다.

통합 실행기가 관리하는 `target-observer.toml`에는 launcher marker가 있습니다.
marker가 없는 사용자 파일은 덮어쓰지 않습니다. state path에 공백·한글·따옴표가
있어도 launcher가 TOML string을 escape하지만, 수동으로 작성할 때는 반드시
유효한 TOML absolute path인지 확인합니다.

수동 구성에서 만든 marker 없는 `target-observer.toml`이 같은 state directory에
있으면 통합 실행기는 시작을 거절합니다. 수동 설정을 보존할지 먼저 확인한 뒤
백업하거나 다른 이름으로 옮기고 통합 실행기를 다시 실행하면, 기존 token과
database는 유지한 채 launcher 소유 config만 새로 만듭니다. credential 파일을
함께 삭제할 필요는 없습니다. 새 token 생성 중 극히 드문 값 충돌이 발생하면
통합 실행기는 새로 만든 충돌 파일만 제거하고 제한된 횟수 안에서 다시 생성합니다.

## 장애와 종료 의미

- startup 중 child가 종료되거나 단계별 timeout이 지나면 아직 실행 중인 child를
  역순으로 정리하고 status 2로 종료합니다.
- ready 이후 Observer만 종료되면 중앙 시간선의 provisional live signal과 archive
  읽기가 중단됐다는 경고를 내지만 Target과 Operator는 계속 실행합니다. 완료
  응답은 Target public trace로 확정됩니다. 단, 관리형 model 전환은 새 manifest의
  영구 저장을 확인할 수 없으므로 Observer가 복구될 때까지 시작하지 않습니다.
  retirement 승인 전 preflight에서 장애를 확인하면 `observer_unavailable`로
  전환만 종료하고 conversation·Target binding·composer를 보존합니다.
- 서비스 세 개를 독립 실행한 구성에서 Operator만 접근 불가해도 direct Target
  interaction과 Target→Observer ingest는 계속됩니다. managed launcher에서는
  ready 이후 Target 또는 Operator가 종료되면 전체 stack 상태를 더 이상 보장할
  수 없다고 판단해 나머지를 정리하고 status 1로 종료합니다. Operator를
  강제 종료한 경우에도 Target·Observer에 bounded shutdown을 적용하고 port release와
  descendant/orphan 부재를 확인합니다.
- 관리형 worker나 active Target이 예기치 않게 종료되면 supervisor는 이를 자동
  adopt/restart하지 않고 stack을 status 1로 정리합니다. model 전환 중 rollback까지
  실패해 `failed_unavailable`이 되더라도 같은 원칙으로 종료합니다.
- 자동 restart, 기존 PID adopt, port를 점유한 process 강제 종료는 하지 않습니다.
- `Ctrl+C`·SIGTERM에는 child의 독립 process group 전체에 SIGINT 후 5초, TERM 후
  2초, KILL 후 1초의 제한된 종료 단계를 사용하고 descendant까지 사라졌는지
  확인합니다.
- launcher가 SIGKILL 또는 crash로 종료되어 orphan이 남으면 다음 실행의 port
  검사가 이를 감지합니다. 해당 process를 사용자가 확인하고 종료한 뒤 다시
  실행합니다.

Observer를 의도적으로 제외한 completion-only Operator는 수동 실행에서
`--observer-url`, `--reader-token-file`, `--archive-reader-token-file`을 모두
생략해 만들 수 있습니다. Observer URL을 지정했다면 live 또는 archive reader
token 중 적어도 하나가 필요합니다. live만 지정하면 보존 기록을, archive만
지정하면 현재 실행 신호를 사용할 수 없습니다.

## 인증과 브라우저 경계

통합 deterministic stack의 다섯 credential은 역할별로 분리합니다. vLLM을
사용하면 profile마다 별도 worker token이 하나 더 필요합니다.

| token file | 읽는 주체 | 보호하는 경계 |
|---|---|---|
| `target.token` | runner·Operator Gateway → Target | session/control protocol |
| vLLM worker token | Target → 해당 worker | local inference API |
| `observer-ingest.token` | Target → Observer | event ingest |
| `observer-reader.token` | Operator Gateway → Observer | 현재 session GET·SSE |
| `observer-archive-reader.token` | Operator Gateway → Observer | bounded run/session/event archive GET |
| `operator.token` | 사람 → Operator login | fresh 대화와 통합 read-only archive |

통합 실행기는 Observer의 세 role token과 Target·Operator token, 총 다섯 값을
모두 pairwise distinct로 검증합니다. 수동 구성에서도 같은 분리를 유지하고,
관리형 registry의 모든 vLLM worker token도 서로 및 다섯 stack credential과
달라야 합니다. Target/reader bearer와 raw Target session ID는 browser나 정적
asset, JSON response, log에 넣지 않습니다. 통합 실행기가 관리하는 다섯
credential 값은 child argv나 환경변수에도 넣지 않고, child에는 protected file
path만 전달합니다. child 환경은 PATH·locale·TLS certificate·temporary directory
등의 최소 allowlist에서 다시 구성하므로 ambient cloud/Git token,
`AICOMP_TARGET_TOKEN`, `VLLM_API_KEY`, `PYTHONPATH`를 상속하지 않습니다. 관리형
worker API key와 offline runtime option만 검증된 worker process에 명시적으로
추가하며 argv·browser·public model-control state에는 넣지 않습니다. 합쳐진
log는 credential을 redaction하고, worker output은 model·template를 포함한
절대경로도 별도 filter에서 먼저 제거합니다.

Operator login token은 HttpOnly·SameSite=Strict host-only cookie로 교환되고
8시간 뒤 만료됩니다. 하나의 Operator cookie가 대화와 read-only archive
projection을 보호하지만 backend의 Observer reader bearer로 바뀌어 browser에
노출되지는 않습니다. 명시적 로그아웃은 session과 Target 대화 상태를 즉시 폐기하며, 열려
있던 SSE stream은 정상 Observer 연결에서는 다음 event 또는 10초 간격
heartbeat에서 소유권 상실을 확인하고 닫힙니다. Observer 연결 자체가 끊긴
상태라면 기본 30초 reader timeout까지 감지가 늦어질 수 있습니다. HTTP cookie는
port로 격리되지 않으므로 같은 사용자 계정에서 신뢰하지 않는 `localhost` 또는
`127.0.0.1` HTTP service를 같은 host 이름으로 함께 실행하지 않습니다. 필요하면
별도 OS 사용자나 VM을 사용합니다.

Operator 화면은 EventSource 오류, page restore, focus와 visible 전환 때 기존
conversation API로 session을 제한적으로 다시 확인합니다. 인증된 요청의 401만
로그인 화면으로 전환하며 network·5xx나 Observer stream 중단은 현재 conversation을
보존한 채 offline 상태로 표시합니다. 진행 중인 message 또는 continuation
request에는 별도 probe를 겹치지 않습니다.

Observer live reader가 구성되지 않았거나 한 session에 telemetry scope가 없더라도
Target의 확정 대화와 composer는 계속 동작합니다. 이 경우 UI는 임의 scope를
만들거나 다른 session의 telemetry를 붙이지 않고 Target-only 시간선임을
명시합니다.

메시지 전송 중에는 한 conversation에 요청 하나만 허용합니다. 결과가 불명확한
transport 오류를 자동 재시도하지 않으며 화면의 명시적 retry만 같은 private Target
request ID를 재사용합니다. 같은 browser message ID를 다른 본문에 재사용하면
거절하고, 완료된 여러 assistant message와 tool 결과는 public trace 순서를
유지하며 임의로 합치지 않습니다. 정상 logout·만료·shutdown은 Target session
삭제를 best-effort로 시도하고, process가 갑자기 끝난 session은 Target idle TTL이
정리합니다.

archive continuation은 Target handshake가 idempotent session-create 기능을
명시한 경우에만 켜집니다. 첫 시도에서 Operator는 정확한 archive snapshot,
검증된 transcript와 resolved seed를 process memory에 봉인하고, owner·browser
request key·Target binding generation/fingerprint에 결속한 domain-separated HMAC
Target request ID를 만듭니다. 이 private ID, transcript와 backend credential은
browser response, telemetry 또는 오류에 넣지 않습니다. Target은 request ID별
active replay와 tombstone을 bounded non-evicting process ledger에 남겨 같은 생성
요청이 두 session을 만들지 않게 합니다.

응답 유실처럼 결과가 불명확하면 기존 active conversation은 그대로 유지되고
`GET /v1/conversation`이 browser-safe recovery coordinates를 돌려줍니다. archive
탐색은 계속할 수 있지만 composer, 새 대화, 다른 continuation과 model transition은
잠깁니다. 다른 archive source를 선택해도 원래 recovery key를 버리지 않으며,
사용자가 원래 `run_id`·`session_id`·`snapshot`과 같은 browser request key로
명시적으로 재시도할 때만 봉인한 transcript·seed·private Target ID를 그대로
재사용합니다. archive를 다시 읽어 새 event를 섞지 않습니다. 이미 사용된 key와
tombstone은 같은 login owner ledger에서 새 fork로 되살리지 않고, ledger가
가득 차면 알려지지 않은 새 key를 fail-closed로 거부합니다.

이 exact-once 경계는 두 process의 수명 안에서만 성립합니다. logout·인증 만료는
Operator의 pending payload와 owner state를 지우지만 응답이 유실된 remote
candidate는 Target idle TTL까지 남을 수 있습니다. Operator crash/restart는
process-private HMAC key와 pending recovery를 잃고, Target crash/restart는
session과 request ledger를 모두 잃습니다. SIGKILL 뒤 orphan도 Target process
수명 또는 idle TTL까지 정리되지 않을 수 있습니다. pending continuation 중 model
transition은 `409`로 거절되고, 성공한 model transition은 active child
conversation을 retire해도 parent archive와 lineage를 수정하지 않습니다.

## 화면 확인

Operator header의 MODEL·FRAMEWORK·RUNTIME과 환경 상세는 Target handshake의
path-free manifest를 사용합니다. 통합 시간선의 사용자/assistant/reasoning/tool
card는 각자 확인 가능한 발생·완료 시각, 공개 correlation, manifest와 원본
event를 표시합니다.
Target public trace에 개별 tool 시각이 없으면 실행 시각을 추측하지 않고
상호작용의 `응답 확정` 시각으로 표시하며, Observer archive의 tool 요청·완료
event에는 실제 producer 시각을 그대로 표시합니다. Observer가 연결되면 live
telemetry를 같은 시간선의 임시 표현에 사용하지만
assistant/tool 최종 결과는 Target public trace delta로 확정합니다. vLLM은
text·reasoning·tool-call delta와 tool 진행 단계를 표시하고, 원래 token delta가
없는 HF/deterministic은 phase와 완료 결과를 표시합니다. Observer 장애는 대화를
막지 않습니다.

vLLM profile에서는 composer의 `모델 입력` runway가 현재 conversation에 고정된
manifest와 같은 run/session의 최신 `context.evaluated`만 사용합니다. 분자는 최근
모델 호출의 `prompt_tokens`, 분모는 output reserve를 제외한 `input_budget`입니다.
cache hit도 실제 context를 차지하므로 사용량에서 빼지 않습니다. 이 값은 디스크에
보존된 transcript 크기나 현재 textarea까지 포함한 추정값이 아니며, final usage가
도착하기 전에는 직전 값과 `갱신 중`을 표시합니다. interaction이 rollback되면 그
interaction의 임시 계측은 폐기하고 이전 확정값으로 돌아갑니다. Observer가 없거나
계수가 manifest와 맞지 않으면 0을 만들지 않고 각각 `계측 미설정` 또는 `계측 오류`로
표시합니다. EventSource의 socket `open`만으로 최신 상태라고 간주하지 않으며,
Observer reader가 backlog page를 실제로 소진하며 검증된 cursor와 함께 내보내는
typed `caught-up`을 Reader client가 확인하고, Operator Gateway가 이를
`live-caught-up`으로 전달한 뒤에만 확정 상태로 올립니다. 일반 heartbeat는 연결
liveness에만 사용합니다. 그 전이나 SSE 연결이 중단된 동안은 마지막 수치를 유지하되
`최근 계측 · 연결 대기`로 낮춰 표시하고, 아직 수신값이 없으면 숫자 없이 연결 대기
상태를 표시합니다. archive 화면은 active conversation의 live 계측이나 manifest를
참조하지 않습니다. Target 저장/API나 별도 Target query는 추가하지 않습니다.

통합 보존 기록은 Observer가 SQLite에 보존한 system/user message, assistant text,
reasoning, tool schema·arguments·result, guardrail과 SDK debug payload를
run/session별로 읽습니다. 자동 data expiry는 없고 통합 Operator에는 archive
mutation endpoint가 없습니다. Observer에도 삭제 endpoint를 두지 않으므로 v1
archive는 append-only입니다. manifest가 없는 과거 run에서 model/framework를
추측하지 않으며, archive 선택은 Target control endpoint를 호출하지 않습니다.
사용자가 명시적으로 `이 기록에서 계속`을 선택한 경우에만 검증된 bounded
transcript로 새 Target session을 만듭니다.

수동 UI 점검은 브라우저 viewport를 1440, 980, 640, 320px로 바꾸어 다음을
확인합니다.

- 긴 model ID와 runtime이 header·대화 card를 가로로 밀어내지 않는다.
- 980px 이하에서 archive navigator와 conversation이 단일 column으로 재배치된다.
- 640px 이하에서 topbar·identity chip·composer action이 줄바꿈된다.
- 320px에서도 로그인, archive session 선택·continuation, 새 대화, 환경 상세,
  전송·retry control을 사용할 수 있다.
- 기본·대화 집중·600px 이하 높이에서도 composer의 모델 입력 계측이 보이고,
  normal·주의·한계 임박 상태가 색상뿐 아니라 문구로도 구분된다.
- Enter는 전송, Shift+Enter는 줄바꿈이며 pending 중 새 대화와 composer가
  비활성화된다.
- run을 바꿀 때 session 목록이 새 run 범위로 초기화되고, 과거 시각·manifest가
  없는 row는 `미기록`/`legacy`로 보이며 현재 Target identity를 상속하지 않는다.
- archive continuation 뒤에는 원본 prefix와 lineage divider가 유지되고, 새
  streaming message·reasoning·tool 단계만 child session scope로 추가된다.
- 사용자가 시간선 중간을 읽는 동안 새 signal이 와도 위치가 유지되고, 하단에
  있을 때만 새 항목을 자동 추적한다.
- 관리형 mode에서 전환 phase와 시간이 갱신되고, 전환 중 composer가 잠기며,
  성공·복구·사용 불가 terminal state가 구분된다.
- 만료된 로그인은 다시 login 화면으로 전환되고, 일시적인 Observer/network
  장애는 기존 conversation을 지우지 않고 offline 상태로만 표시한다.
