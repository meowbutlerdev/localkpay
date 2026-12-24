# Contributing to localkpay

먼저 **localkpay**에 기여를 고려해 주셔서 감사합니다! 버그 리포트, PG 규격 보완, 새 프로바이더 추가, 문서 개선 등 모든 형태의 기여가 프로젝트를 더 나아지게 만듭니다.

이 가이드를 따라 주시면 메인테이너의 시간을 존중하는 데 큰 도움이 되며, 저희 역시 이슈 검토, 아이디어 논의, Pull Request 마무리 과정에서 동일한 존중으로 보답하겠습니다.

> **큰 변경 작업을 시작하기 전에**, 범위와 방향을 맞추기 위해 먼저 이슈를 열거나 Discussion을 시작해 주세요. 불필요한 재작업을 줄이고 프로젝트 방향에 맞는 기여를 하는 데 도움이 됩니다.

## 행동 강령

이 프로젝트와 모든 참여자는 [행동 강령](https://github.com/meowbutlerdev/localkpay/blob/main/CODE_OF_CONDUCT.md)을 따릅니다. 참여하는 모든 분은 이 강령을 준수해야 하며, 부적절한 행동을 발견한 경우 `meowbutlerdev@gmail.com`으로 비공개 신고해 주세요.

## 기여 방법

코드 외에도 다양한 형태의 기여를 환영합니다:

- 버그 제보 및 기존 이슈 분류·재현 확인
- 문서, 연동 예제(`examples/`), 설명 개선
- PG 규격 보완, 기능 제안 및 피드백 공유
- 버그 수정, 새 기능 구현, 새 PG 프로바이더 추가

### 이슈 트래커에 맞지 않는 내용

일반적인 사용법 질문이나 지원 요청은 GitHub Issues 대신 이 저장소의 [GitHub Discussions](https://github.com/meowbutlerdev/localkpay/discussions)를 이용해 주세요.

## 보안 취약점

**보안 취약점은 공개 GitHub Issues나 Pull Request에 제보하지 마세요.**

보안 문제를 발견한 경우 [보안 정책](https://github.com/meowbutlerdev/localkpay/blob/main/SECURITY.md)의 비공개 제보 절차를 따라 주세요.

## 버그 제보

버그 리포트를 작성하기 전에 중복 여부를 확인하기 위해 기존 이슈를 먼저 검색해 주세요. 새 이슈를 작성할 때는 **Bug Report** 이슈 폼을 사용하고 아래 내용을 포함해 주세요:

1. **버전:** 사용 중인 `localkpay` 버전 (`localkpay --version`)
2. **환경:** 운영체제, Python 버전(3.12+) 또는 Docker 이미지 태그, 관련 설정 정보
3. **재현 절차:** 문제를 재현할 수 있는 최소한의 명확한 단계
4. **기대 동작:** 정상적으로 기대했던 결과
5. **실제 동작:** 실제로 발생한 결과 (에러 메시지, 로그 또는 스크린샷 포함)

## 기능 제안

> **프로젝트 철학:** `localkpay`는 외부 인프라 없이 로컬·CI에서 결정론적으로 동작하는 한국 PG·웹훅 샌드박스를 지향합니다. 모든 변경은 아래 핵심 불변량을 유지해야 합니다:
> - **금액·상태 불변량:** `supplied_amount + vat + tax_free_amount == total_amount`를 유지하고, 누적 부분취소는 `total_amount`를 초과할 수 없으며 잔액 `0` 도달 시 전액 취소 상태로 자동 전이해야 합니다.
> - **멱등성 보장:** `Idempotency-Key`는 동일 본문 재응답, 다른 본문 `409 Conflict`를 유지하며 `5xx`와 `commit_then_fail`은 캐시하지 않습니다.
> - **서명 검증 무결성:** 웹훅 테스트에서 HMAC/SHA-256 서명 함수를 모킹하지 않고 실제 바이트 연산으로 검증합니다.

새 기능이나 개선 사항을 제안할 때는 **Feature Request** 이슈 폼을 사용해 아래 내용을 담아 이슈를 열어 주세요:

- **문제 또는 사용 사례:** 이 변경이 왜 필요한가요?
- **제안하는 해결 방법:** 사용자 관점에서 어떻게 동작하면 좋을까요?
- **고려한 대안:** 검토해 본 우회 방법이나 다른 접근 방식이 있다면 공유해 주세요.

## 첫 기여 시작하기

어디서부터 시작할지 고민된다면 아래 라벨이 붙은 이슈를 살펴보세요:

- `good first issue` — 처음 기여하는 분께 적합한 독립적인 작업
- `help wanted` — 커뮤니티의 추가 도움이 필요한 이슈

### 새 PG 프로바이더 추가 가이드

1. `src/localkpay/providers/<name>/` 하위에 `schemas.py`, `service.py`, `router.py`를 추가합니다.
2. `src/localkpay/core/repository.py`의 `insert_payment`, `insert_cancel`, `fetch_cancels_for_payment`를 재사용합니다.
3. `src/localkpay/core/models.py`의 `ProviderName` 및 `src/localkpay/core/idempotency.py`의 `infer_provider_and_endpoint`를 업데이트합니다.
4. `src/localkpay/app.py`에 라우터를 마운트하고 `tests/test_<name>.py` 통합 테스트를 추가합니다.
5. `scripts/pg_spec_watch.py`의 `PG_SPEC_TARGETS`에 공식 문서 URL을 등록하고 `.github/pg-watch-state.json` 기준 해시를 갱신합니다.

### 사소하고 명백한 수정

오타, 문법, 깨진 링크, 포매팅, 주석 정리 등 기능에 영향을 주지 않는 작은 수정은 별도 이슈를 열지 않고 바로 `main` 대상 Pull Request를 보내셔도 됩니다.

## Pull Request 절차

### 브랜치 전략

이 저장소는 **단일 브랜치(`main`) 워크플로우**를 사용합니다:

- **`main`:** 최신 개발 통합 브랜치이자 릴리즈 브랜치입니다. 항상 배포 가능한 상태를 유지합니다.
- **`main` 보호 규칙:** 직접 푸시와 강제 푸시가 차단되어 있습니다. 메인테이너의 변경을 포함한 모든 작업은 `main`에서 분기한 짧은 수명의 작업 브랜치에서 진행하고 Pull Request로 병합합니다.
- 작업 브랜치는 `feat/`, `fix/`, `docs/`, `refactor/`, `test/`, `chore/` 접두사를 사용합니다 (예: `feat/add-toss-billing`).

### 단계별 워크플로우

1. **저장소 포크 및 클론** 후 최신 `main`에서 작업 브랜치를 생성합니다:
   ```bash
   git checkout main
   git pull origin main
   git checkout -b feat/short-description
   ```
2. **개발 환경 구성 및 변경 작업**을 진행합니다:
   ```bash
   uv sync
   ```
3. **정적 분석 및 테스트 실행**으로 모든 검증이 오류 없이 통과하는지 확인합니다:
   ```bash
   uv run ruff check .
   uv run mypy src
   uv run pytest -v
   ```
4. **문서 업데이트:** 공개 API, CLI 옵션, 환경변수, 지원 PG 또는 설정이 바뀌었다면 [README.md](https://github.com/meowbutlerdev/localkpay/blob/main/README.md), `examples/`, `skills/localkpay/SKILL.md`를 함께 업데이트합니다. 패키지 버전 번호와 `CHANGELOG.md`는 Release Please가 자동으로 관리하므로 수동으로 수정하지 마세요.
5. **Pull Request 생성:** PR 템플릿을 사용해 Conventional Commits 형식의 PR 제목, 변경 내용과 이유 요약, 관련 이슈 링크(예: `Closes #123`)를 포함해 `main` 브랜치 대상으로 PR을 제출합니다.

### PR 체크리스트

리뷰를 요청하기 전에 아래 항목을 확인해 주세요:

- [ ] 최신 `main`에서 분기한 브랜치이며 `main`을 대상으로 합니다.
- [ ] PR이 하나의 명확한 범위에 집중되어 있습니다.
- [ ] PR 제목 및 커밋이 [Conventional Commits](https://www.conventionalcommits.org/) 규칙을 따릅니다.
- [ ] 불필요한 빌드 산출물, 디버그 로그, 미사용 의존성이 남아 있지 않습니다.
- [ ] `uv run ruff check .`, `uv run mypy src`, `uv run pytest -v`가 로컬에서 모두 통과합니다.
- [ ] 금액·상태 불변량, 멱등성 규칙, 실제 바이트 단위 웹훅 서명 검증 무결성이 유지됩니다.
- [ ] 관련 문서([README.md](https://github.com/meowbutlerdev/localkpay/blob/main/README.md), `examples/`, `skills/localkpay/SKILL.md`)가 함께 업데이트되었습니다(`CHANGELOG.md`와 버전 번호는 Release Please에 맡겨 주세요).

### 코드 리뷰 및 병합 정책

- 메인테이너는 보통 **영업일 기준 5일 이내**에 새 Pull Request를 검토합니다.
- 이 저장소는 1인 메인테이너 기준으로 운영되며, `main` 보호 규칙(`Required approvals: 0`)에 따라 모든 PR은 필수 CI 체크(`verify`) 및 코드 스캐닝(CodeQL) 통과와 메인테이너 검토 후 병합됩니다.
- PR은 **`Squash and merge`** 방식으로 `main`에 병합합니다. Release Please가 정확한 릴리즈 노트와 SemVer 버전을 계산할 수 있도록 PR 제목을 Conventional Commits 형식으로 작성해 주세요.
- 피드백 요청 후 **14일** 동안 응답이 없으면 PR이 stale 상태로 닫힐 수 있습니다(준비가 되면 언제든 다시 열 수 있습니다).
- 버전 관리는 [SemVer](https://semver.org/)를 따르며, 버전 번호와 `CHANGELOG.md`는 `main`에서 Release Please가 자동으로 관리하므로 PR에서 수동으로 수정하지 마세요.

## 컨벤션

- **코드 스타일:** `pyproject.toml`에 정의된 Ruff 및 Mypy(`strict = true`) 설정을 따릅니다. 커밋 전 `uv run ruff check .`와 `uv run mypy src`를 실행하세요.
- **커밋 및 릴리즈:** 커밋 메시지는 [Conventional Commits](https://www.conventionalcommits.org/) 규칙을 따릅니다(`feat:`, `fix:`, `perf:`, `deprecated:`, `removed:`, `security:` 등 — 호환성이 깨지는 변경은 `!` 또는 `BREAKING CHANGE:` 사용). 패키지 버전 번호와 `CHANGELOG.md`는 Release Please가 자동으로 관리하므로 수동으로 수정하지 마세요.
- **라이선스:** 기여를 제출함으로써 해당 기여물이 프로젝트의 [MIT License](https://github.com/meowbutlerdev/localkpay/blob/main/LICENSE)에 따라 배포되는 것에 동의합니다.

## 커뮤니티

질문이 있거나 다른 기여자와 아이디어를 나누고 싶다면 이 저장소의 [GitHub Discussions](https://github.com/meowbutlerdev/localkpay/discussions)를 이용해 주세요.
