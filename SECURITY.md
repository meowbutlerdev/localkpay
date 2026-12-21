# Security Policy

## 지원 버전 (Supported Versions)

현재 보안 업데이트가 지원되는 `localkpay` 버전은 다음과 같습니다.

| 버전 | 지원 여부 |
|---|---|
| `1.x` | 지원 |
| `< 1.0` | 미지원 |

## 취약점 제보 방법 (Reporting a Vulnerability)

보안 취약점을 발견하신 경우, **공개 GitHub Issue나 Pull Request에 올리지 마시고** 아래 비공개 경로로 제보해 주세요.

1. **GitHub Security Advisories (권장)**: 저장소 상단의 **Security → Advisories → Report a vulnerability** 메뉴를 통해 비공개 제보
2. **이메일**: `meowbutlerdev@gmail.com` (제목에 `[SECURITY]` 포함)

제보 시 다음 정보를 함께 남겨 주시면 신속한 확인에 도움이 됩니다.

- 취약점 설명 및 영향 범위
- 재현 단계 또는 최소 재현 코드(PoC)
- 실행 환경 (`localkpay` 버전, Python 버전 또는 Docker 이미지 태그, OS)

제보 접수 후 영업일 기준 **3일 이내**에 확인 회신을 드리며, 수정 일정 및 공개 시점을 함께 조율합니다.

## 보안 범위 및 전제 (Security Scope)

`localkpay`는 **로컬 개발 환경 및 CI 자동화 테스트 전용** 결제·웹훅 샌드박스입니다.

- **지원 범위 내**: 기본 로컬 실행 환경에서의 의도치 않은 원격 코드 실행, 대시보드 XSS/인젝션, 웹훅 서명 검증 로직 결함, 의존성 취약점, 패키징/배포 파이프라인 문제
- **지원 범위 외**:
  - `localkpay` 서버를 프로덕션 환경이나 공용 인터넷(`0.0.0.0` 등)에 직접 노출해 발생하는 무단 접근 또는 남용 (`127.0.0.1` 바인딩 사용을 권장합니다)
  - README 및 코드에 기본값으로 포함된 테스트 전용 키(`test_sk_localkpay`, `whsec_...` 등) — 로컬 테스트 편의를 위한 공개 기본값이며 실제 PG 비밀키가 아닙니다
