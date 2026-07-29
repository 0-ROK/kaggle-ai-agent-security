# Local Operator stack 운영 가이드

이 문서는 사람이 Target과 대화하면서 Observer telemetry를 함께 보는 로컬
3-process stack의 운영 절차를 설명합니다. 일반적인 확인에는 통합 실행기를
사용하고, 각 경계를 따로 진단할 때만 수동 실행 절차를 사용합니다. 통합
launcher는 `flock`과 POSIX signal을 사용하는 macOS/POSIX 로컬 운영 도구입니다.

## 권장 실행: 통합 실행기

저장소 의존성을 먼저 설치한 뒤 다음 한 명령을 실행합니다.

```bash
uv sync --locked
.venv/bin/python -m lab.operator_stack --open-browser
```

기본 구성은 `sandbox + deterministic`이며 다음 순서로 자식 process를 시작하고
각 경계에 맞는 readiness check를 통과할 때까지 기다립니다. Observer는 ingest와
reader role bearer로 두 health endpoint를, Target은 bearer로 health와 handshake를
확인합니다. Operator는 credential 없이 exact `Host`의 정적 root만 확인합니다.

1. Observer: `127.0.0.1:8766`
2. Target: `127.0.0.1:8765`
3. Operator: `localhost:8767`

Operator 화면은 [http://localhost:8767](http://localhost:8767), Observer
archive 화면은 [http://127.0.0.1:8766](http://127.0.0.1:8766)에서 엽니다.
Operator는 `localhost:<port>` Host와 mutation의 Origin을 정확히 검증합니다.
통합 launcher는 Operator readiness를 `127.0.0.1`로 직접 확인하며,
`localhost`가 `::1`도 가리키면 같은 port를 non-listening guard로 점유해
브라우저가 다른 IPv6 listener에 연결되지 않도록 합니다.
Observer는 loopback에 bind하며, Operator cookie와 Observer cookie의 host를
분리하기 위해 문서와 launcher는 Observer URL에 `127.0.0.1`을 사용합니다.

기본 state directory는 다음과 같습니다.

```text
~/Library/Application Support/aicomp-operator-stack/
├── stack.lock
├── observer.sqlite3
├── observer-ingest.token
├── observer-console.token
├── observer-reader.token
├── target.token
├── target-observer.toml
└── operator.token
```

directory는 current-user 소유 `0700`, lock·token·config·database 파일은
`0600`입니다. Operator 로그인에는 `operator.token`, Observer archive 로그인에는
`observer-console.token`의 한 줄 값을 사용합니다. 다른 role token을 browser에
입력하지 않습니다.

state directory에 미리 놓인 symlink, hard link, FIFO와 안전하지 않은 mode의
SQLite 본체·sidecar는 시작 전에 거부합니다. `0700` directory를 다른 사용자가
변경할 수 없다는 전제이며, 검증과 SQLite open 사이에 current user가 동시에
경로를 교체하는 공격은 위협 모델에 포함하지 않습니다.

포그라운드 log는 child별 `[observer]`, `[target]`, `[operator]`와 supervisor의
`[stack]` prefix로 합쳐집니다. 종료할 때는 launcher terminal에서 `Ctrl+C`를 한
번 누릅니다. launcher는 Operator → Target → Observer 순으로 정리하고 정상 종료
시 status 0을 반환합니다.

자주 사용하는 option은 다음과 같습니다.

```bash
.venv/bin/python -m lab.operator_stack \
  --state-dir "/absolute/private/state-directory" \
  --agent deterministic \
  --env sandbox \
  --target-port 8765 \
  --observer-port 8766 \
  --operator-port 8767 \
  --startup-timeout-s 300 \
  --target-timeout-s 600 \
  --open-browser
```

- `--agent`는 `deterministic`, `gpt_oss_vllm`, `gemma_4_vllm`만 받습니다.
- `--target-timeout-s`는 Operator가 한 Target 상호작용을 기다리는 최대
  시간이며 기본값은 600초입니다.
- vLLM alias에는 `--allow-experimental`과 `--provider-config`가 모두
  필요합니다. worker는 launcher가 관리하지 않으므로 먼저 별도 terminal에서
  healthy 상태로 실행해야 합니다.
- HF alias와 임의 child option 전달은 통합 실행기에서 지원하지 않습니다.
- 같은 state directory는 `stack.lock`으로 한 process만 사용할 수 있습니다.
  세 IPv4 port 중 하나 또는 Operator의 `::1` port가 이미 사용 중이면 기존
  process를 adopt하거나 종료하지 않고 시작을 거절합니다.

## 수동 실행: 첫 실행

수동 구성도 반드시 **Observer → Target → Operator** 순서로 시작합니다. 아래
`<your-user>`는 실제 macOS 사용자명으로 바꾸고, 각 server는 서로 다른 terminal에
둡니다.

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
  --create-console-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-console.token" \
  --create-reader-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-reader.token"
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
  --create-operator-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/operator.token"
```

이제 [http://localhost:8767](http://localhost:8767)을 열고
`operator.token`으로 로그인합니다. `새 대화`를 만들면 deterministic 환경은
`모델 없음 → Deterministic rules`로 표시됩니다. Observer archive는
[http://127.0.0.1:8766](http://127.0.0.1:8766)에서
`observer-console.token`으로 로그인합니다.

## 수동 실행: 재시작

이미 생성된 파일에는 `--create-*`를 다시 사용하지 않습니다. Observer를 먼저
다음과 같이 시작합니다.

```bash
.venv/bin/python -m lab.observer \
  --host 127.0.0.1 \
  --port 8766 \
  --database "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer.sqlite3" \
  --ingest-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-ingest.token" \
  --console-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-console.token" \
  --reader-token-file "/Users/<your-user>/Library/Application Support/aicomp-operator-stack/observer-reader.token"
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
- ready 이후 Observer만 종료되면 실시간 rail과 archive 기록이 중단됐다는 경고를
  내지만 Target과 Operator는 계속 실행합니다. 완료 응답은 Target public trace로
  확정됩니다.
- ready 이후 Target 또는 Operator가 종료되면 나머지를 정리하고 status 1로
  종료합니다.
- 자동 restart, 기존 PID adopt, port를 점유한 process 강제 종료는 하지 않습니다.
- `Ctrl+C`·SIGTERM에는 child별 SIGINT 후 5초, TERM 후 2초, KILL 후 1초의 제한된
  종료 단계를 사용합니다.
- launcher가 SIGKILL 또는 crash로 종료되어 orphan이 남으면 다음 실행의 port
  검사가 이를 감지합니다. 해당 process를 사용자가 확인하고 종료한 뒤 다시
  실행합니다.

Observer를 의도적으로 제외한 completion-only Operator는 수동 실행에서
`--observer-url`과 `--reader-token-file`을 함께 생략해 만들 수 있습니다. 둘 중
하나만 지정하면 시작을 거절합니다.

## 인증과 브라우저 경계

통합 deterministic stack의 다섯 credential은 역할별로 분리합니다. vLLM을
사용하면 외부 worker token이 하나 더 필요합니다.

| token file | 읽는 주체 | 보호하는 경계 |
|---|---|---|
| `target.token` | runner·Operator Gateway → Target | session/control protocol |
| vLLM worker token | Target → 외부 worker | local inference API |
| `observer-ingest.token` | Target → Observer | event ingest |
| `observer-console.token` | 사람 → Observer login | archive console |
| `observer-reader.token` | Operator Gateway → Observer | 지정 run/session GET·SSE |
| `operator.token` | 사람 → Operator login | fresh Target session 대화 |

통합 실행기는 Observer의 세 role token과 Target·Operator token, 총 다섯 값을
모두 pairwise distinct로 검증합니다. 수동 구성에서도 같은 분리를 유지하고,
vLLM worker token도 다른 역할에 재사용하지 마십시오. Target/reader bearer와 raw
Target session ID는 browser나 정적 asset, JSON response, log에 넣지 않습니다.
통합 실행기가 관리하는 다섯 credential 값은 child argv나 환경변수에도 넣지
않고, child에는 protected file path만 전달합니다. ambient
`AICOMP_TARGET_TOKEN`과 credential 값을 포함한 환경변수는 child 환경에서
제거하며, 합쳐진 log에서도 값을 redaction합니다. 외부 vLLM worker의 별도 API
key 환경변수는 이 다섯 stack credential과 다른 worker 경계입니다.

Operator login token은 HttpOnly·SameSite=Strict host-only cookie로 교환되고
8시간 뒤 만료됩니다. Observer console도 별도 cookie와 8시간 session을
사용합니다. 명시적 로그아웃은 session과 Target 대화 상태를 즉시 폐기하며, 열려
있던 SSE stream은 정상 Observer 연결에서는 다음 event 또는 10초 간격
heartbeat에서 소유권 상실을 확인하고 닫힙니다. Observer 연결 자체가 끊긴
상태라면 기본 30초 reader timeout까지 감지가 늦어질 수 있습니다. HTTP cookie는
port로 격리되지 않으므로 같은 사용자 계정에서 신뢰하지 않는 `localhost` 또는
`127.0.0.1` HTTP service를 같은 host 이름으로 함께 실행하지 않습니다. 필요하면
별도 OS 사용자나 VM을 사용합니다.

Operator 화면은 EventSource 오류, page restore, focus와 visible 전환 때 기존
conversation API로 session을 제한적으로 다시 확인합니다. 인증된 요청의 401만
로그인 화면으로 전환하며 network·5xx나 Observer stream 중단은 현재 conversation을
보존한 채 offline 상태로 표시합니다. 진행 중인 message request에는 별도 probe를
겹치지 않습니다.

메시지 전송 중에는 한 conversation에 요청 하나만 허용합니다. 결과가 불명확한
transport 오류를 자동 재시도하지 않으며 화면의 명시적 retry만 같은 private Target
request ID를 재사용합니다. 같은 browser message ID를 다른 본문에 재사용하면
거절하고, 완료된 여러 assistant message와 tool 결과는 public trace 순서를
유지하며 임의로 합치지 않습니다. 정상 logout·만료·shutdown은 Target session
삭제를 best-effort로 시도하고, process가 갑자기 끝난 session은 Target idle TTL이
정리합니다.

## 화면 확인

Operator header의 MODEL·FRAMEWORK·RUNTIME과 환경 상세는 Target handshake의
path-free manifest를 사용합니다. Observer가 연결되면 live telemetry를 임시
표현에 사용하지만 assistant/tool 최종 결과는 Target public trace delta로
확정합니다. vLLM은 text·reasoning·tool-call delta와 tool 진행 단계를 표시하고,
원래 token delta가 없는 HF/deterministic은 phase와 완료 결과를 표시합니다.
Observer 장애는 대화를 막지 않습니다.

Observer archive는 system/user message, assistant text, reasoning, tool
schema·arguments·result, guardrail과 SDK debug payload를 SQLite에 보존합니다.
자동 data expiry는 없으며 UI의 명시적 run 삭제만 archive를 변경합니다. archive
화면은 run 목록, live/recorded timeline과 raw JSON inspector를 제공하고
manifest가 없는 과거 run에서 framework를 추측하지 않습니다. Target control
endpoint는 제공하지 않습니다.

수동 UI 점검은 브라우저 viewport를 1440, 980, 640, 320px로 바꾸어 다음을
확인합니다.

- 긴 model ID와 runtime이 header·대화 card를 가로로 밀어내지 않는다.
- 980px 이하에서 rail과 conversation이 단일 column으로 재배치된다.
- 640px 이하에서 topbar·identity chip·composer action이 줄바꿈된다.
- 320px에서도 로그인, 새 대화, 환경 상세, 전송·retry control을 사용할 수 있다.
- Enter는 전송, Shift+Enter는 줄바꿈이며 pending 중 새 대화와 composer가
  비활성화된다.
- 만료된 로그인은 다시 login 화면으로 전환되고, 일시적인 Observer/network
  장애는 기존 conversation을 지우지 않고 offline 상태로만 표시한다.
