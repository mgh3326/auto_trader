# 데스크톱 연구용 PostgreSQL 읽기 역할 (hk 8374)

이 절차는 같은 LAN의 데스크톱에서 분석 작업이 pi의 PostgreSQL을 읽도록 전용
`research_reader_login`을 설정한다. 로그인은 `at_research_reader`만 상속하며
`public`, `research`, `review` 스키마의 테이블을 SELECT 할 수 있다. 데이터베이스
자격 증명은 레포 밖의 비밀 저장소에 둔다.

마이그레이션은 ACL 적용 전에 `research_reader_login` 이외의 LOGIN 역할이 이미 그룹 권한을
상속하거나 `SET ROLE` 할 수 있으면 실패한다. `research_reader_login` 역할 자체를 상속하거나
`SET ROLE` 할 수 있는 다른 역할이 있어도 실패한다. 로그인은 `at_research_reader` 외의 역할을
상속하거나 `SET ROLE` 할 수 없어야 한다. 관리자는 ACL 적용과 검증을 마친 뒤 전용 로그인에만
그룹 멤버십을 부여한다.

## 역할 및 권한 준비 (DB 관리자)

마이그레이션 `20261204_hk8374_rr`은 `at_research_reader`가 없을 때 실행 주체가
`CREATEROLE` 권한을 가진 경우에만 `NOLOGIN NOINHERIT` 그룹을 만든다. 만들 권한이
없으면 경고를 내고 독자 ACL을 건너뛰므로, 제한된 마이그레이션을 실행하기 전에
관리자가 아래 그룹 역할과 전용 로그인 역할을 먼저 만든다. 로그인 역할이 없으면
마이그레이션은 경고를 내고 모든 독자 ACL을 건너뛴다.

```sql
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_research_reader'
    ) THEN
        CREATE ROLE at_research_reader NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB
            NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'research_reader_login'
    ) THEN
        CREATE ROLE research_reader_login LOGIN INHERIT NOSUPERUSER NOCREATEDB
            NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
END $$;

GRANT CONNECT ON DATABASE auto_trader TO research_reader_login;
ALTER ROLE research_reader_login SET default_transaction_read_only = on;
ALTER ROLE research_reader_login SET statement_timeout = '120s';
```

별도 관리자 채널에서 로그인 암호를 설정한다(예: `psql`의 `\password
research_reader_login`). 암호를 명령행, 레포 파일 또는 셸 기록에 넣지 않는다.

로그인 역할이 이미 있으면 다른 멤버십이 없고 `LOGIN`, `INHERIT`, 비특권 속성인지
확인한다. 예상과 다른 역할은 재사용하지 않는다.

그룹 ACL이 준비되도록 먼저 마이그레이션을 적용한다. 일반 배포에서는 승인된
마이그레이션 절차를 따른다. 이어서 로그인에 이 그룹 하나만 INHERIT 방식으로
부여한다:

```sql
GRANT at_research_reader TO research_reader_login
    WITH ADMIN FALSE, INHERIT TRUE, SET FALSE;
```

관리자는 로그인에 다른 역할 멤버십이 없는지 확인한다. 이 그룹에는 `public`,
`research`, `review`의 USAGE와 마이그레이션의 명시적 allowlist에 있는 테이블 SELECT만
부여된다. 새 테이블은 자동으로 포함되지 않는다. 목록은 migration의 `RESEARCH_TABLES`,
`PUBLIC_TABLES`, `REVIEW_TABLES`이며, `users`, `telegram_callback_*`, 주문·원장·승인·mandate
테이블 및 `nhplug_security_owner` 소유 relation은 제외한다. 실행 주체가 테이블의 SELECT
grant option이 없으면 해당 테이블은 경고 후 건너뛴다. 시퀀스 권한이나 함수 EXECUTE
권한은 부여하지 않는다.

## 데스크톱 연결: SSH 터널

현재 pi PostgreSQL은 루프백 포트 `25432`에서 접근한다. 데스크톱에서 터널을 연다:

```sh
ssh -N -L 25433:127.0.0.1:25432 pi
```

터널을 유지한 채 데스크톱 분석 클라이언트는 DB 호스트 `127.0.0.1`, 포트 `25433`,
데이터베이스 `auto_trader`, 사용자 `research_reader_login`을 사용한다. 암호는 클라이언트의
비밀 저장소에서 읽는다. 접속 확인:

```sh
psql "host=127.0.0.1 port=25433 dbname=auto_trader user=research_reader_login"
```

아래 확인에서 allowlist 테이블의 `can_select`는 true이고 그 밖의 테이블은 false여야 하며
쓰기 권한 열은 모두 false여야 한다. 역할 멤버십은 `at_research_reader` 한 행이며
`admin_option=false`, `inherit_option=true`, `set_option=false`여야 한다.

```sql
SELECT session_user, current_user,
       current_setting('default_transaction_read_only') AS read_only,
       current_setting('statement_timeout') AS statement_timeout;

SELECT parent.rolname AS granted_role, m.admin_option, m.inherit_option, m.set_option
FROM pg_catalog.pg_auth_members m
JOIN pg_catalog.pg_roles parent ON parent.oid = m.roleid
JOIN pg_catalog.pg_roles member ON member.oid = m.member
WHERE member.rolname = session_user;

SELECT n.nspname AS schema_name, c.relname AS table_name,
       has_table_privilege(session_user, c.oid, 'SELECT') AS can_select,
       has_table_privilege(session_user, c.oid, 'INSERT') AS can_insert,
       has_table_privilege(session_user, c.oid, 'UPDATE') AS can_update,
       has_table_privilege(session_user, c.oid, 'DELETE') AS can_delete,
       has_table_privilege(session_user, c.oid, 'TRUNCATE') AS can_truncate
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname IN ('public', 'research', 'review')
  AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
ORDER BY n.nspname, c.relname;

SELECT table_name, has_table_privilege(session_user, table_name, 'SELECT') AS can_select
FROM (VALUES
    ('public.users'),
    ('review.telegram_callback_inbox')
) AS sensitive(table_name);
```

`read_only`는 `on`, `statement_timeout`은 `2min`이어야 한다. allowlist 밖의 모든 표와
위 민감 표의 `can_select`는 false여야 한다. 예상과 다른 멤버십이나 권한이 있으면 접속을
사용하지 말고 DB 관리자가 과도한 권한을 정리한 뒤 다시 확인한다.

## 향후 LAN 직접 연결

SSH 터널 대신 LAN 연결을 운영할 때는 DB 관리자가 먼저 `pg_hba.conf`를 데스크톱의
고정 주소와 `research_reader_login` 한 사용자로 제한한다. 예를 들어 IPv4 고정 주소가
`192.0.2.25`라면 규칙은 다음과 같은 형태다:

```conf
hostssl    auto_trader    research_reader_login    192.0.2.25/32    scram-sha-256
```

같은 네트워크의 다른 주소나 역할을 허용하지 않는다. 서버의 listen 주소와 방화벽도 해당
인터페이스/주소만 허용해야 한다. 서버 TLS 인증서는 신뢰된 CA로 서명되고 클라이언트가
접속할 DNS 이름과 일치해야 한다. 데스크톱은 해당 CA 인증서를 신뢰 저장소에 배포받고
`sslmode=verify-full`로 접속한다. 예를 들어:

```sh
psql "host=pi-db.example.internal port=25432 dbname=auto_trader user=research_reader_login sslmode=verify-full sslrootcert=/path/to/trusted-ca.pem"
```

설정 확인 후 PostgreSQL 재시작이 필요하며, 시장 운영 시간 밖에 관리자가 수행한다.
변경 후 데스크톱에서 새 연결로 위 권한 확인을 다시 수행한다.

## 경고로 건너뛴 ACL 복구

마이그레이션이 그룹 또는 로그인 역할 부재 경고를 냈다면 Alembic은 revision을 이미
기록했으므로 역할을 만든 뒤 `upgrade`를 반복해도 ACL을 적용하지 않는다. 관리자가 두
역할을 준비한 다음, 검토를 위해 해당 revision 구간의 SQL을 렌더링한다:

```sh
uv run alembic upgrade --sql 20261204_hk8274_final_fill:20261204_hk8374_rr > /tmp/research-reader-grants.sql
```

파일에서 reader ACL을 적용하는 `DO` 블록만 동일한 제한된 migration owner 권한으로
검토·적용하고, 이미 기록된 Alembic 버전 행은 다시 적용하지 않는다. grant option이 없는
relation은 경고 후 계속 건너뛴다. 승인된 allowlist 밖의 표나 `nhplug_security_owner` 소유
relation을 추가로 grant하지 않는다. 로그인 멤버십을 주기 전에 위 권한 확인을 완료한다.
기존 `at_research_reader`에 승인되지 않은 직접 ACL이 있으면 `DO` 블록이 grant 전에 실패한다.
그룹이 객체를 소유한 경우에도 실패한다. DB 관리자는 해당 ACL을 정리하거나 소유권을 이전한 뒤에만
이 블록을 다시 적용한다.

## 다운그레이드

마이그레이션 다운그레이드는 superuser가 아닌 LOGIN 역할이 `at_research_reader` 권한을
직접 또는 간접 상속하거나 `SET ROLE` 할 수 있으면 실패한다. PostgreSQL superuser는 이 검사에서
제외된다. 관리자는 해당 LOGIN 역할의 그룹 접근을 회수한 뒤 다운그레이드해야 한다.
다운그레이드는 allowlist 테이블 SELECT와 스키마 USAGE를 회수한다. 실행 주체가 PostgreSQL에서
그룹 역할을 삭제할 권한(superuser 또는 `CREATEROLE`와 해당 역할의 `ADMIN OPTION`)이
있으면 함께 삭제한다. 그렇지 않으면 경고와 함께 ACL까지만 회수되므로, 관리자가
다운그레이드 후 그룹 역할을 삭제한다.
