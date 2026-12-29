# Changelog

`localkpay`의 주요 변경 사항을 이 파일에 기록합니다.

이 문서는 [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) 형식을 따르며, 이 프로젝트는 [Semantic Versioning](https://semver.org/spec/v2.0.0.html)을 준수합니다.

## [2.0.0](https://github.com/meowbutlerdev/localkpay/compare/v1.3.0...v2.0.0) (2026-12-29)


### ⚠ BREAKING CHANGES

* 코드 리뷰 리팩터링 및 보안 감사 취약점 일괄 수정 ([#25](https://github.com/meowbutlerdev/localkpay/issues/25))

### Fixed

* 코드 리뷰 리팩터링 및 보안 감사 취약점 일괄 수정 ([#25](https://github.com/meowbutlerdev/localkpay/issues/25)) ([561c373](https://github.com/meowbutlerdev/localkpay/commit/561c37382f1152d40bef96b95d089398beed1de6))

## [1.3.0](https://github.com/meowbutlerdev/localkpay/compare/v1.2.0...v1.3.0) (2026-12-29)


### Added

* **inspector:** 대시보드 요청 헤더·Idempotency-Key 이력 조회 API·UI·CLI 추가 ([#24](https://github.com/meowbutlerdev/localkpay/issues/24)) ([2d7abae](https://github.com/meowbutlerdev/localkpay/commit/2d7abae8f12cb5555f8615427a06af44a2886bf4))
* **scenarios:** YAML/JSON 선언형 시나리오 프리셋 API·CLI·--config 구현 ([#22](https://github.com/meowbutlerdev/localkpay/issues/22)) ([52d0a10](https://github.com/meowbutlerdev/localkpay/commit/52d0a10f7b77d7796dcba1b155f5a657ba170e8b))
* **webhooks:** 실패 웹훅 단건 재전송 API·CLI·대시보드 구현 ([#21](https://github.com/meowbutlerdev/localkpay/issues/21)) ([93b4357](https://github.com/meowbutlerdev/localkpay/commit/93b4357fb5668be5a52bfe3f5de812eb72d1f5e7))

## [1.2.0](https://github.com/meowbutlerdev/localkpay/compare/v1.1.0...v1.2.0) (2026-12-26)


### Added

* **kakaopay:** 정기결제 상태 조회·비활성화 API 추가 ([#13](https://github.com/meowbutlerdev/localkpay/issues/13)) ([f28a145](https://github.com/meowbutlerdev/localkpay/commit/f28a1458576890402d7b82197bfca404589ece45))
* **naverpay:** 정기·반복결제(recurrent) 등록·결제·조회·해지 흐름 추가 ([#14](https://github.com/meowbutlerdev/localkpay/issues/14)) ([e027b3c](https://github.com/meowbutlerdev/localkpay/commit/e027b3c64bcc011c3bb86a83202346cafa3e9435))
* **nicepay:** 빌키 발급·확정·승인·만료 및 가상계좌 흐름 추가 ([#12](https://github.com/meowbutlerdev/localkpay/issues/12)) ([6bf153d](https://github.com/meowbutlerdev/localkpay/commit/6bf153d4b10b9d3069d54b459a1c1999e1fec948))


### Fixed

* v1.2.0 릴리즈 전 감사 결함 수정 (취소 과세 불변식, TOCTOU, signData, Base64 검증) ([#16](https://github.com/meowbutlerdev/localkpay/issues/16)) ([e3c5b00](https://github.com/meowbutlerdev/localkpay/commit/e3c5b00bfff55838bf1e0c5e10da29bd28146ae9))

## [1.1.0](https://github.com/meowbutlerdev/localkpay/compare/v1.0.2...v1.1.0) (2026-12-24)


### Added

* PG 공식 문서·스펙 변경 감지 워크플로우 복구 ([#9](https://github.com/meowbutlerdev/localkpay/issues/9)) ([6df2c6e](https://github.com/meowbutlerdev/localkpay/commit/6df2c6ed0c44027392b4e68464a1fe596483ca17))
* **portone:** 빌링키 발급·조회·삭제 및 결제 예약 API 추가 ([#11](https://github.com/meowbutlerdev/localkpay/issues/11)) ([95f405b](https://github.com/meowbutlerdev/localkpay/commit/95f405b1a077e33e2ab9f8b9f50fcbe573c8589c))

## [1.0.2](https://github.com/meowbutlerdev/localkpay/compare/v1.0.1...v1.0.2) (2026-12-23)


### Fixed

* **kakaopay:** use stored payment_key in mock checkout redirect URL ([#5](https://github.com/meowbutlerdev/localkpay/issues/5)) ([5f50df9](https://github.com/meowbutlerdev/localkpay/commit/5f50df9274865652607a23f189398dee621410d8))

## [1.0.1] - 2026-12-22

### Fixed
- `CORSMiddleware` 등록 순서를 조정하고 `OPTIONS` 프리플라이트를 미들웨어에서 즉시 통과시켜, 카오스·`409` 응답에도 CORS 헤더가 정상 포함되고 프리플라이트가 카오스 `times` 카운터를 소모하지 않도록 수정
- `401`, `403`, `422` 실패 응답이 `Idempotency-Key` 캐시에 저장되어 수정 후 재시도를 막던 문제 수정
- `GET /_sandbox/webhooks/deliveries`의 서명 검증이 현재 시각이 아닌 각 웹훅 발송 시각(`created_at`)을 기준으로 타임스탬프를 검사하도록 수정해 5분 경과 후 정상 이력이 `INVALID`로 오탐되던 문제 해결
- `POST /_sandbox/seed`에서 카카오페이 상태(`DONE`/`PAID` → `SUCCESS_PAYMENT`, `CANCELED` → `CANCEL_PAYMENT` 등)를 정규화하고, 전액 취소 상태 시드 시 `balance_amount == 0` 불변량을 유지하도록 수정
- 카카오페이·네이버페이 Mock 결제창이 `READY` 상태가 아닌 결제에 대한 액션(`approve`/`cancel`/`fail`)을 차단하도록 상태 검증 추가
- 나이스페이먼츠 웹훅 트리거 시 `ready` 결제의 DB 상태(`paid`/`cancelled`)와 `approved_at`이 함께 갱신되도록 수정

### Security
- 카카오페이·네이버페이 Mock 결제창 리다이렉트 URL에 `http://`, `https://`, 안전한 상대 경로(`/...`)만 허용하도록 스킴 검증 추가
- `SECURITY.md`에 대응·공개 절차, 상세 보안 범위, 세이프 하버(Safe Harbor) 조항 보강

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
