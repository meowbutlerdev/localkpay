# Contributing to localkpay

기여를 환영합니다! 버그 리포트, PG 규격 보완, 새 프로바이더 추가 모두 PR로 제안하실 수 있습니다. 모든 참여자는 [행동 강령(CODE_OF_CONDUCT.md)](CODE_OF_CONDUCT.md)을 준수해야 하며, 보안 취약점은 공개 이슈 대신 [보안 정책(SECURITY.md)](SECURITY.md)에 따라 비공개로 제보해 주세요.

## 브랜치 전략

- **`main`**: 릴리즈 전용 브랜치입니다. 직접 커밋하지 않으며 `dev`에서의 PR 병합 및 버전 태그(`v*`)로 배포합니다.
- **`dev`**: 개발 통합 브랜치입니다.
- **작업 브랜치**: 새 기능·버그 수정·문서 작업은 항상 `dev`에서 별도 브랜치(`feat/...`, `fix/...`, `docs/...`)를 분기해 작업한 뒤 **`dev`를 대상으로 PR**을 생성해 주세요.

## 개발 환경 설정

```bash
uv sync
uv run ruff check .
uv run mypy src
uv run pytest -v
```

## PR 전 필수 체크리스트

1. **정적 분석 & 테스트**: `ruff check .`, `mypy src`, `pytest -v`가 모두 오류 없이 통과해야 합니다.
2. **금액·상태 불변량 유지**:
   - `supplied_amount + vat + tax_free_amount == total_amount`
   - 누적 부분취소는 `total_amount`를 초과할 수 없으며 잔액 `0` 도달 시 전액 취소 상태로 자동 전이
   - `Idempotency-Key` 동일 본문 재응답 / 다른 본문 `409 Conflict` 유지 (`5xx`·`commit_then_fail` 미캐시)
3. **서명 검증 무결성**: 웹훅 테스트에서 HMAC/SHA-256 서명 함수를 모킹하지 않고 실제 바이트 연산으로 검증합니다.

## 새 PG 프로바이더 추가 가이드

1. `src/localkpay/providers/<name>/` 하위에 `schemas.py`, `service.py`, `router.py`를 추가합니다.
2. `src/localkpay/core/repository.py`의 `insert_payment`, `insert_cancel`, `fetch_cancels_for_payment`를 재사용합니다.
3. `src/localkpay/core/models.py`의 `ProviderName` 및 `src/localkpay/core/idempotency.py`의 `infer_provider_and_endpoint`를 업데이트합니다.
4. `src/localkpay/app.py`에 라우터를 마운트하고 `tests/test_<name>.py` 통합 테스트를 추가합니다.
