# Changelog

`localkpay`의 주요 변경 사항을 이 파일에 기록합니다.

이 문서는 [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) 형식을 따르며, 이 프로젝트는 [Semantic Versioning](https://semver.org/spec/v2.0.0.html)을 준수합니다.

## [1.0.0] - 2026-12-21

### Added
- SQLite(인메모리 또는 파일 영속화) 기반의 상태 유지형 로컬 PG·웹훅 모의 샌드박스 서버(`localkpay serve`) 추가
- 한국 5대 PG 호환 라우팅 및 결제 상태 머신 지원:
  - 토스페이먼츠 v2 (`/v1/...`, `/toss/v1/...`)
  - 포트원 V2 (`/payments/...`, `/portone/payments/...`)
  - 나이스페이먼츠 REST API v1 (`/nicepay/v1/...`)
  - 카카오페이 온라인 결제 v1 (`/online/v1/payment/...`, `/kakaopay/...`) + 로컬 Mock 결제창
  - 네이버페이 결제형 REST API (`/payments/v2/...`, `/payments/v1/cancel`, `/payments/v2.2/list/history`, `/naverpay/...`) + 로컬 Mock 결제창
- 정수 기반 부가세 계산 및 부분·전액 취소 잔액 불변량(`공급가액 + 부가세 + 면세액 == 총액`) 보장
- `Idempotency-Key` 영속 저장, 동일 본문 재응답 및 다른 본문 `409 Conflict` 충돌 감지
- `seed` 및 프로바이더 엔드포인트 전반에서 중복 `order_id` / `payment_key` 차단 및 구조화된 `409 Conflict`(`DUPLICATED_PAYMENT`) 응답
- 카오스 장애 주입(`delay`, `http_error`, `timeout`, 504 망취소 테스트용 `commit_then_fail`)
- 실제 HMAC-SHA256(토스 v2, 포트원 V2 Standard Webhooks) 및 SHA-256(나이스페이먼츠 v1) 웹훅 서명, 짧은 타임아웃 자동 발송, 웹훅 카오스(`repeat`, `out_of_order`, `corrupt_signature`, `stale_timestamp`, `rotate_secret`) 및 로컬 서명 검증 CLI
- 내장 로컬 웹 대시보드(`GET /`) 및 커스텀 Swagger UI(`GET /docs`)
- Typer CLI(`serve`, `seed`, `trigger`, `fault`, `inspect`, `reset`, `verify-webhook`, `--version`), `--json` 출력, 환경변수(`LOCALKPAY_*`), 선택적 CORS(`--cors-origins`), 구조화된 종료 코드(`0/2/3/4`) 지원
