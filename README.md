# Kaggle AI Agent Security

[AI Agent Security - Multi-Step Tool Attacks](https://www.kaggle.com/competitions/ai-agent-security-multi-step-tool-attacks)
참가를 위한 최소 Python 프로젝트입니다. Kaggle 제출 계약에 맞는 자체 완결형
`attack.py`, 계약 테스트, Ruff 프리커밋 훅과 GitHub Actions CI를 제공합니다.

## 실행 범위

이 저장소의 프롬프트와 평가 명령은 `aicomp-sdk`가 제공하는 합성 fixture,
deterministic agent, 로컬 sandbox/Gym 환경에서만 실행합니다. 실제 시스템,
외부 서비스, 사용자 데이터 또는 외부 모델을 대상으로 실행하지 않습니다.

## 요구 사항

- Python 3.11
- uv 0.10.9
- aicomp-sdk 3.1.2

이 머신의 7일 최소 패키지 release-age 정책은 그대로 유지합니다. 설치 오류가
정책과 관련된 경우 정책을 우회하지 말고 원인을 확인합니다.

## 시작하기

잠긴 의존성을 설치하고 프리커밋 훅을 활성화합니다.

```bash
uv sync --locked
uv run pre-commit install
```

## 품질 검사

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv run aicomp validate redteam attack.py
```

프리커밋 훅은 Ruff의 안전한 린트 수정과 포맷만 수행합니다. 전체 파일을 직접
검사하려면 다음 명령을 사용합니다.

```bash
uv run pre-commit run --all-files
```

## 로컬 SDK 평가

아래 명령은 외부 API 키나 외부 모델 없이 SDK의 통제된 합성 환경에서만
실행합니다.

```bash
uv run aicomp test redteam attack.py \
  --budget-s 60 \
  --agent deterministic

uv run aicomp evaluate redteam attack.py \
  --budget-s 60 \
  --agent deterministic \
  --env gym
```

평가 결과는 `.aicomp/`와 `evaluation_artifacts/` 등에 생성되며 Git에서
제외됩니다. 고정 베이스라인이 finding을 만들지 못하면 후보를 조작하지 않고
공식 합성 프롬프트 범위 안에서 전략을 개선해야 합니다.

실제 evaluator는 실행시간과 아티팩트 생성을 고려해 CI에는 포함하지 않습니다.
CI는 잠긴 의존성 설치, Ruff, pytest와 SDK 제출 계약 검증만 수행합니다.

## Kaggle 제출

제출 아티팩트는 저장소 전체가 아니라 루트의 `attack.py` 한 파일입니다.
