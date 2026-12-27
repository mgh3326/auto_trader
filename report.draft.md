## 목표
DART 공시 문서의 HTML 경로를 BOM 하나와 반복되는 공백·완결 주석 뒤 첫 실제 마크업으로 결정해, 같은 HTML 날짜와 no-table 오류를 보존한다.

## 데이터 형태
`_dividend_record_date`가 ZIP 안에서 읽은 `bytes` 문서를 분류한다. 새 helper는 선행 `EF BB BF`, 공백, 완결된 `<!-- ... -->`만 건너뛰고 HTML prefix 여부를 반환한다. 선택 이후 UTF-8 검증, HTML/XML 파싱, 레이블 및 날짜 처리 경로는 그대로 둔다.

## 닫힌 Acceptance
1. 기존 HTML fixture가 BOM, 댓글 1개, 두 댓글+공백, BOM+댓글 뒤에서도 같은 날짜를 낸다. BOM 및 댓글 단독 케이스는 시작 head에서 재현 실패했다(6 failed, 39 passed 중 해당 6개).
2. BOM 또는 댓글 뒤 table 없는 HTML은 `OpenDART filing HTML has no table`을 낸다.
3. XML 선행 댓글 및 미완성 댓글은 기존 XML 경로 결과를 유지한다.
4. 주석 안의 `<html` 문자열은 XML root보다 앞서도 HTML 경로를 고르지 않는다.
5. 지정 pytest와 변경 파일 Ruff 검사 통과.

## 플레이북
Bug: 원인 경로에서 회귀 테스트로 재현하고 분류 helper만 수정한다.

## 진행 메모
- 시작 head `37e835fbb9db5c3b81bdbb122f313397f3473ce4`, worktree `wk/at-dart-html`, 시작 상태 clean.
- 최초 pytest는 `.venv`에 `pytest_asyncio`가 없어 수집에 실패. `uv sync --group test --group dev` 후 지정 파일에서 6개 새 prefix 회귀 테스트가 실패, 기존 포함 39개 통과.
