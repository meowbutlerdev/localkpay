<div align="center">

  <h1>localkpay</h1>

  <p>실제 PG 테스트 계정이나 외부 네트워크 없이, 로컬과 CI 환경에서 한국 PG(토스페이먼츠 · 포트원 · 나이스페이먼츠 · 카카오페이 · 네이버페이)의 결제 흐름과 장애·웹훅 엣지 케이스를 재현하는 로컬 샌드박스입니다.</p>

  <p>
    <a href="https://pypi.org/project/localkpay/"><img src="https://img.shields.io/pypi/v/localkpay" alt="PyPI" /></a>
    <a href="https://github.com/meowbutlerdev/localkpay/actions/workflows/ci.yml"><img src="https://github.com/meowbutlerdev/localkpay/actions/workflows/ci.yml/badge.svg" alt="Build Status" /></a>
    <a href="https://pypi.org/project/localkpay/"><img src="https://img.shields.io/pypi/pyversions/localkpay" alt="Python Versions" /></a>
    <a href="https://github.com/meowbutlerdev/localkpay/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License" /></a>
  </p>

  <p>
    <a href="https://github.com/meowbutlerdev/localkpay#빠른-시작">빠른 시작</a> ·
    <a href="https://github.com/meowbutlerdev/localkpay#사용법">사용법</a> ·
    <a href="https://github.com/meowbutlerdev/localkpay/issues">Issues</a> ·
    <a href="https://github.com/meowbutlerdev/localkpay/blob/main/CHANGELOG.md">Changelog</a>
  </p>

</div>

---

## 미리보기

<div align="center">
  <img src="https://raw.githubusercontent.com/meowbutlerdev/localkpay/main/docs/assets/dashboard.png" alt="localkpay 대시보드" width="760" />
</div>

```text
[내 백엔드 앱] ──(1) 승인·취소·조회 API (BASE_URL=localhost:8787)──▶ [localkpay]
      ▲                                                             │
      └──────(2) HMAC/SHA-256 서명 웹훅 (--auto-webhook / trigger)────┘
```

## 주요 기능

- **재현하기 어려운 장애·망취소 검증:** `delay`, `http_error`, `timeout`은 물론 실제 PG 테스트 서버에서 만들기 어려운 **504 망취소(`commit_then_fail`, 결제 승인 후 응답만 끊기는 상황)**를 경로·횟수 단위로 주입합니다.
- **외부 인프라 없는 로컬·CI 즉시 실행:** 테스트 계정 발급이나 ngrok 터널링 없이 SQLite 인메모리 기반으로 로컬과 GitHub Actions에서 일관된 E2E 테스트를 실행합니다.
- **`BASE_URL`만 바꿔 바로 연동:** 앱의 PG 엔드포인트만 `http://localhost:8787`로 변경하면 인증 헤더, 상태 머신, 금액·취소 정합성(`총액 = 공급가액 + 부가세 + 면세액`), 멱등성(`Idempotency-Key` 재응답 및 `409 Conflict`)을 그대로 검증합니다.
- **웹훅 카오스 & 실제 서명 검증:** 실제 HMAC-SHA256 / SHA-256 바이트 서명과 함께 중복(`repeat`), 역순(`out_of_order`), 서명 변조(`corrupt_signature`), 만료 타임스탬프(`stale_timestamp`), 시크릿 로테이션(`rotate_secret`)을 지원합니다.
- **내장 웹 대시보드:** 결제 실시간 모니터링(3초 자동 갱신), 인라인 부분·전액 취소, 카오스 규칙 제어, 웹훅 전달 이력·서명 검증(`VALID` / `INVALID`) 및 실패 웹훅 단건 재전송을 브라우저에서 바로 수행합니다.

### 지원 PG

| PG | 기본 경로 (프리픽스 별칭) | 인증 헤더 | 지원 기능 | 웹훅 / Mock 결제창 |
|---|---|---|---|---|
| **토스페이먼츠 v2** | `/v1/...` (`/toss/v1/...`) | `Basic base64(secretKey + ":")` | 승인, 조회(key/orderId), 부분·전액 취소, 가상계좌, 빌링키 발급·결제 | HMAC-SHA256 (`v1:...`) + 자동 발송 |
| **포트원 V2** | `/payments/...`, `/billing-keys/...`, `/payment-schedules/...` (`/portone/...`) | `PortOne {apiSecret}` | 사전등록, 조회, 부분·전액 취소, 빌링키 발급·조회·삭제·결제, 결제 예약·조회·취소 | Standard Webhooks (`whsec_`, `v1,...`) + 자동 발송 |
| **나이스페이먼츠 v1** | `/nicepay/v1/...` | `Basic base64(clientKey + ":" + secretKey)` | 승인(`{tid}`), 조회(tid/orderId), 부분·전액 취소, 가상계좌(`vbank`), 빌키 발급·확정·승인·만료(`/v1/subscribe/...`) | SHA-256 `signature` + 자동 발송 |
| **카카오페이 v1** | `/online/v1/payment/...` (`/kakaopay/...`) | `SECRET_KEY {secretKey}` (구 `KakaoAK` 차단) | `ready`, `approve`(1회용 `pg_token`), `cancel`, `order`, `subscription`, `manage/subscription/{status,inactive}` | Mock 결제창 (`/_mock/kakaopay/checkout/{tid}`, 상태 변경 `POST`) |
| **네이버페이 결제형** | `/payments/v2/...`, `/payments/v1/cancel`, `/payments/v2.2/list/history`, `/payments/recurrent/...` (`/naverpay/...`) | `X-Naver-Client-Id`, `X-Naver-Client-Secret` | `reserve`, `apply`(1회용 `paymentId`), `cancel`, `list/history`, 정기결제(`recurrent` 등록·예약·승인·조회·해지) | Mock 결제창 (`/_mock/naverpay/checkout/{reserveId}`, `/_mock/naverpay/recurrent/{reserveId}`, 상태 변경 `POST`) |

> 로컬 개발·자동화 테스트 전용 샌드박스입니다. 실제 카드사·은행 정산, 실명 환불계좌 검증, 카카오페이·네이버페이 외부 웹훅 콜백은 지원 범위에서 제외됩니다.

## 설치

### 패키지 매니저 (Python 3.12+)

```bash
# pip로 설치
pip install localkpay

# 또는 uv로 설치 없이 바로 실행
uvx localkpay serve
```

### Docker

Python 없이 Node·Java·Go 환경에서도 바로 실행할 수 있습니다. (로컬·CI 전용, 외부 노출 금지)

```bash
docker run --rm -p 127.0.0.1:8787:8787 ghcr.io/meowbutlerdev/localkpay:latest
```

### 소스에서 설치

```bash
git clone https://github.com/meowbutlerdev/localkpay
cd localkpay
uv sync
uv run localkpay serve
```

## 빠른 시작

```bash
# 1. 샌드박스 서버 실행
localkpay serve
```

서버가 켜지면 아래 주소에서 바로 확인할 수 있습니다.

- **로컬 웹 대시보드**: `http://localhost:8787`
- **Swagger API 문서**: `http://localhost:8787/docs`
- **Health Check**: `http://localhost:8787/health`

내 백엔드 앱의 PG `BASE_URL`만 로컬 주소로 변경하면 됩니다. (나이스페이먼츠는 `/nicepay` 프리픽스 포함)

```bash
# .env 예시 (토스페이먼츠 v2)
TOSS_BASE_URL=http://localhost:8787
TOSS_SECRET_KEY=test_sk_localkpay
```

서버가 켜진 상태에서 아래 `curl`을 실행하면 첫 결제 승인이 기록되고 대시보드(`http://localhost:8787`)에 즉시 표시됩니다.

```bash
curl -X POST http://localhost:8787/v1/payments/confirm \
  -u "test_sk_localkpay:" \
  -H "Content-Type: application/json" \
  -d '{"paymentKey":"tgen_demo_1","orderId":"ord_demo_1","amount":10000}'
```

### 연동 예제 (`examples/`)

```bash
# Python — 토스 v2 승인 → 부분취소 → 조회
uv run python examples/python_toss_quickstart.py

# Python — 504 망취소(commit_then_fail) 복구 + 웹훅 HMAC-SHA256 검증
uv run python examples/python_net_cancel_and_webhook.py

# Node 20+ (내장 fetch, 외부 패키지 없음) — 포트원 V2 사전등록 → 빌링키 결제 → 부분취소 → 조회
node examples/node_portone_quickstart.mjs
```

## 사용법

### 서버 실행 옵션

```bash
localkpay serve [options]
```

기본값은 인메모리(`:memory:`)로 동작해 서버 종료 시 데이터가 초기화됩니다. `--db`에 파일 경로를 지정하면 재시작 후에도 결제·카오스·웹훅 기록이 유지됩니다. 전체 옵션은 `localkpay serve --help`로 확인할 수 있습니다.

| **옵션** | **환경변수** | **설명** | **기본값** |
|---|---|---|---|
| `--port` | `LOCALKPAY_PORT` | 샌드박스 서버 포트 | `8787` |
| `--db` | `LOCALKPAY_DB_PATH` | `memory`(종료 시 초기화) 또는 SQLite 파일 경로 | `memory` |
| `--webhook-url` | `LOCALKPAY_WEBHOOK_URL` | 웹훅을 전달받을 내 백엔드 서버 URL | 없음 |
| `--auto-webhook` | `LOCALKPAY_AUTO_WEBHOOK` | 승인·취소 시 서명된 웹훅 자동 발송 | `false` |
| `--cors-origins` | `LOCALKPAY_CORS_ORIGINS` | 브라우저 직접 호출을 허용할 프론트엔드 주소(쉼표 구분) | 없음 |
| `--webhook-allowed-hosts` | `LOCALKPAY_WEBHOOK_ALLOWED_HOSTS` | 로컬 루프백·`host.docker.internal`·`*.local` 외 추가로 허용할 웹훅 대상 호스트(쉼표 구분) | 없음 |
| `--config`, `-c` | `LOCALKPAY_CONFIG` | 서버 기동 시 자동 적용할 YAML/JSON 시나리오 파일 경로 | 없음 |

```bash
# SQLite 파일에 상태 저장 + 프론트엔드(3000) CORS 허용
localkpay serve --db ./sandbox.db --port 8787 --cors-origins http://localhost:3000

# 승인·취소 성공 시 내 백엔드 서버(3000)로 웹훅 자동 발송
localkpay serve --webhook-url http://localhost:3000/webhooks/payment --auto-webhook

# 환경변수로 설정 주입 (CI / Docker Compose)
LOCALKPAY_DB_PATH=./sandbox.db \
LOCALKPAY_WEBHOOK_URL=http://localhost:3000/webhooks/payment \
LOCALKPAY_AUTO_WEBHOOK=true \
localkpay serve
```

### CLI 서브커맨드

모든 서브커맨드는 스크립트·에이전트 연동을 위해 `--json` 출력을 지원합니다.

```bash
# 버전 확인
localkpay --version

# 1. 결제 사전 시드 (toss | portone | nicepay | kakaopay | naverpay)
localkpay seed --provider toss --amount 10000 --order-id ord-1 --status READY --json
localkpay seed --provider nicepay --amount 18000 --order-id np-ord-1 --status READY --json
localkpay seed --provider naverpay --amount 12000 --order-id nv-1 --status ADMISSION --json

# 2. 카오스 장애 주입 (승인 커밋 후 504 → 망취소 테스트)
localkpay fault add --path "/v1/payments/confirm" --mode commit_then_fail --status 504 --times 1 --json
localkpay fault list --json
localkpay fault clear --json

# 3. 웹훅 트리거 (toss | portone | nicepay) 및 단건 재전송
localkpay trigger --provider toss --event deposit.done --id ord-1 --repeat 3 --json
localkpay trigger --provider portone --event payment.paid --id pay-1 --out-of-order --json
localkpay trigger --provider nicepay --event payment.paid --id np-ord-1 --json
localkpay replay --id whd_xxx --json
localkpay replay --id whd_xxx --no-resign --url http://localhost:3000/webhooks --json

# 4. YAML/JSON 선언형 시나리오 프리셋 일괄 적용
# 주의: 내장 프리셋과 examples/scenario_net_cancel.yaml은 모두 reset: true이므로
# 기존 결제·취소·장애 규칙·웹훅 이력을 삭제합니다. (--db 파일 사용 시 serve --config 재시작마다 초기화)
# 기존 상태를 유지하려면 scenario apply에 --no-reset을 붙이거나, 파일의 reset을 false로 변경하세요.
localkpay scenario list --json
localkpay scenario apply --preset net-cancel-504 --json
localkpay scenario apply --preset net-cancel-504 --no-reset --json
localkpay scenario apply --file examples/scenario_net_cancel.yaml --json
localkpay serve --config examples/scenario_net_cancel.yaml

# 5. 상태·웹훅 전달 이력 조회 및 초기화
localkpay inspect --json
localkpay inspect --provider naverpay --json
localkpay inspect --deliveries --json
localkpay inspect --requests --json
localkpay inspect --idempotency --json
localkpay reset --json

# 6. 로컬 웹훅 서명 검증 (toss | portone | nicepay)
localkpay verify-webhook --provider toss --secret <SECRET> --headers '<JSON>' --body '<RAW>' --json
```

> **시나리오 예제 파일 및 초기화 안내:** `pip install localkpay`로 설치한 wheel 패키지에는 `examples/` 디렉터리가 포함되지 않습니다. 저장소 밖에서 실행할 경우 [GitHub 저장소](https://github.com/meowbutlerdev/localkpay)의 `examples/scenario_net_cancel.yaml` 파일을 직접 내려받거나 저장소를 클론해 사용하세요. 또한 `serve --config`에는 `--no-reset` 옵션이 없으므로, 파일 DB(`--db`)의 기존 기록을 유지하려면 YAML의 `reset`을 `false`로 바꾸거나 `--config` 없이 서버를 띄운 뒤 `localkpay scenario apply --no-reset`으로 적용하세요.

**종료 코드:** `0`(성공) · `2`(인자·옵션·요청 오류) · `3`(샌드박스 서버 연결 실패) · `4`(웹훅 서명 또는 타임스탬프 검증 실패)

### 기본 테스트 시크릿 키

| PG | 인증 헤더 | 기본값 |
|---|---|---|
| 토스페이먼츠 v2 | `Authorization: Basic base64(KEY + ":")` | `test_sk_localkpay` |
| 포트원 V2 | `Authorization: PortOne KEY` | `test_portone_secret_localkpay` |
| 나이스페이먼츠 v1 | `Authorization: Basic base64(ID + ":" + KEY)` | `S2_test_nicepay_client` / `test_nicepay_secret_localkpay` |
| 카카오페이 v1 | `Authorization: SECRET_KEY KEY` | `test_kakaopay_secret_localkpay` |
| 네이버페이 결제형 | `X-Naver-Client-Id` / `X-Naver-Client-Secret` | `test_npay_client_id` / `test_npay_client_secret` |
| 웹훅 HMAC | 토스 v2 / Standard Webhooks | `whsec_dGVzdF93ZWJob29rX3NlY3JldF9sb2NhbGtwYXk=` |

### 개발 및 CI 검증

GitHub Actions(`.github/workflows/ci.yml`)에서 push/PR마다 Python 3.12 · 3.13 검증, wheel 패키징, Docker 컨테이너 스모크 테스트를 실행합니다.

```bash
uv run ruff check .
uv run mypy src
uv run pytest -v
uv build
```

## 라이선스

[MIT License](https://github.com/meowbutlerdev/localkpay/blob/main/LICENSE)에 따라 배포됩니다.

기여 가이드, 행동 강령 및 보안 정책은 [CONTRIBUTING.md](https://github.com/meowbutlerdev/localkpay/blob/main/CONTRIBUTING.md), [CODE_OF_CONDUCT.md](https://github.com/meowbutlerdev/localkpay/blob/main/CODE_OF_CONDUCT.md), [SECURITY.md](https://github.com/meowbutlerdev/localkpay/blob/main/SECURITY.md)를 참고해 주세요.