# 데스크톱 연구용 PostgreSQL 읽기 역할 (hk 8374)

이 절차는 같은 LAN의 데스크톱에서 분석 작업이 pi의 PostgreSQL을 읽도록 전용
`research_reader_login`을 설정한다. 로그인은 `at_research_reader`만 상속하며
`public`, `research`, `review` 스키마의 테이블을 SELECT 할 수 있다. 데이터베이스
자격 증명은 레포 밖의 비밀 저장소에 둔다.

## 역할 및 권한 준비 (DB 관리자)

마이그레이션 `20261204_hk8374_rr`은 `at_research_reader`가 없을 때 실행 주체가
`CREATEROLE` 권한을 가진 경우에만 `NOLOGIN NOINHERIT` 그룹을 만든다. 만들 권한이
없으면 경고를 내고 독자 ACL을 건너뛰므로, 관리자가 아래 그룹 역할을 먼저 만든 뒤
마이그레이션을 다시 적용해야 한다. `at_migration_owner`가 있을 때만 이 소유자가
앞으로 만드는 해당 스키마의 테이블에 SELECT 기본 권한을 설정한다.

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

그룹 ACL이 준비되도록 먼저 마이그레이션을 적용한다. 일반 배포에서는 승인된
마이그레이션 절차를 따른다. 이어서 로그인에 이 그룹 하나만 INHERIT 방식으로
부여한다:

```sql
GRANT at_research_reader TO research_reader_login
    WITH ADMIN FALSE, INHERIT TRUE, SET FALSE;
```

관리자는 로그인에 다른 역할 멤버십이 없는지 확인한다. 이 그룹에는 `public`,
`research`, `review`의 USAGE와 그 스키마에 현재 존재하는 모든 테이블의 SELECT만
부여된다. `at_migration_owner`의 기본 권한이 존재하면 이후 생성 테이블에도 SELECT만
추가된다. 시퀀스 권한이나 함수 EXECUTE 권한은 부여하지 않는다. 새 테이블이 다른
소유자로 생성되면 그 소유자의 기본 권한은 별도로 다루지 않는다.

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

아래 확인에서 `can_select`는 true이고 쓰기 권한 열은 모두 false여야 한다. 역할 멤버십은
`at_research_reader` 한 행이며 `admin_option=false`, `inherit_option=true`,
`set_option=false`여야 한다.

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
```

`read_only`는 `on`, `statement_timeout`은 `2min`이어야 한다. 예상과 다른 멤버십이나
쓰기 권한이 있으면 접속을 사용하지 말고 DB 관리자가 과도한 권한을 정리한 뒤 다시
확인한다.

## 향후 LAN 직접 연결

SSH 터널 대신 LAN 연결을 운영할 때는 DB 관리자가 먼저 `pg_hba.conf`를 데스크톱의
고정 주소와 `research_reader_login` 한 사용자로 제한한다. 예를 들어 IPv4 고정 주소가
`192.0.2.25`라면 규칙은 다음과 같은 형태다:

```conf
host    auto_trader    research_reader_login    192.0.2.25/32    scram-sha-256
```

같은 네트워크의 다른 주소나 역할을 허용하지 않는다. 서버의 listen 주소와 방화벽도 해당
인터페이스/주소만 허용해야 한다. 설정 확인 후 PostgreSQL 재시작이 필요하며, 시장 운영
시간 밖에 관리자가 수행한다. 변경 후 데스크톱에서 새 연결로 위 권한 확인을 다시 수행한다.

## 다운그레이드

마이그레이션 다운그레이드는 로그인 역할이 `at_research_reader`의 멤버이면 실패한다.
관리자가 먼저 멤버십을 회수한 뒤 다운그레이드해야 한다. 다운그레이드는 그룹의 테이블
SELECT, 스키마 USAGE, 향후 테이블 기본 SELECT를 회수하고 그룹 역할을 삭제한다.
