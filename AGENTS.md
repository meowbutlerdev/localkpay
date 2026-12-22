# AGENTS.md — `localkpay` 개발·테스트 가이드

## 1. 개발·검증 명령어

```bash
uv sync                     # 의존성 설치
uv run ruff check .         # 린트 (0 errors 필수)
uv run mypy src             # strict 타입 체크 (0 errors 필수)
uv run pytest -v            # 전체 단위·통합·E2E·CLI 테스트
uv run localkpay serve      # 로컬 샌드박스 서버 실행 (기본 8787, --auto-webhook 지원)
```

## 2. 아키텍처 경계

- `src/localkpay/core/`: SQLite(`db.py`), 공통 결제·취소 CRUD(`repository.py`), 금액·취소 불변량(`models.py`), 멱등성(`idempotency.py`), 자가 복구형 에러(`errors.py`)
- `src/localkpay/chaos/`: 장애 규칙 매칭·카운터(`engine.py`, `models.py`)
- `src/localkpay/webhooks/`: 실제 HMAC-SHA256 서명·검증(`signer.py`) 및 비동기·자동 발송·카오스(`dispatcher.py`)
- `src/localkpay/providers/{toss,portone,nicepay,kakaopay,naverpay}/`: PG별 라우터·서비스·스키마 (루트 경로 및 `/<provider>` 프리픽스 마운트; NicePay는 `/nicepay/v1/...`, NaverPay는 PortOne보다 먼저 마운트)
- `src/localkpay/admin/`: `/_sandbox/*` 제어 플레인(`router.py`: `reset`, `state`, `seed`, `faults`, `webhooks/{trigger,deliveries,verify}`) 및 로컬 웹 대시보드(`dashboard.py`, `static/dashboard.html`)
- `src/localkpay/cli/main.py`: Typer CLI (모든 명령어 `--json` + 종료 코드 `0/2/3/4` 준수)

## 3. 절대 깨뜨리지 말아야 할 불변량

1. **금액 정합성**: 모든 결제는 `supplied_amount + vat + tax_free_amount == total_amount`를 유지한다. 누적 부분취소는 `total_amount`를 초과할 수 없으며, `balance_amount == 0`이면 전액 취소 상태로 자동 전이된다.
2. **상태 머신 엄격성**: 미승인 결제 취소 불가, 기승인/만료 결제 재승인 불가, 카카오페이 `pg_token`·네이버페이 `paymentId`는 1회 승인 후 즉시 무효화.
3. **멱등성**: `POST` + `Idempotency-Key`는 `(provider, normalized_endpoint, key)` 기준으로 동일 본문 재응답, 다른 본문 `409 Conflict`를 반환한다. `401`/`403`/`422`, `5xx`, 및 `commit_then_fail` 응답은 캐시하지 않는다.
4. **서명 무결성**: 웹훅 서명 테스트 및 검증 엔드포인트에서 서명 함수를 모킹하지 말 것. 실제 HMAC-SHA256 바이트 연산과 독립 검증으로 증명한다.
5. **No Anti-Cheat**: 실패한 테스트에 `skip`을 달거나 어서션을 완화하지 말고 원인을 수정한다.
