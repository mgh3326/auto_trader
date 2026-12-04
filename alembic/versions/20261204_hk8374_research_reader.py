"""Grant read-only access to public, research, and review tables."""

from alembic import op

revision = "20261204_hk8374_rr"
down_revision = "20261204_hk8274_final_fill"
branch_labels = None
depends_on = None

ROLE = "at_research_reader"
OWNER_ROLE = "at_migration_owner"
SCHEMAS = "public, research, review"


def _acl(*, grant: bool) -> None:
    if grant:
        role_bootstrap = f"""
            IF NOT EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                IF EXISTS (
                    SELECT 1 FROM pg_catalog.pg_roles
                    WHERE rolname = current_user AND (rolsuper OR rolcreaterole)
                ) THEN
                    CREATE ROLE {ROLE} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB
                        NOCREATEROLE NOREPLICATION NOBYPASSRLS;
                ELSE
                    RAISE WARNING 'Research reader grants skipped: cannot create {ROLE}';
                    RETURN;
                END IF;
            END IF;
        """
        grant_sql = f"""
            GRANT USAGE ON SCHEMA {SCHEMAS} TO {ROLE};
            GRANT SELECT ON ALL TABLES IN SCHEMA {SCHEMAS} TO {ROLE};
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{OWNER_ROLE}'
            ) THEN
                ALTER DEFAULT PRIVILEGES FOR ROLE {OWNER_ROLE}
                    IN SCHEMA {SCHEMAS} GRANT SELECT ON TABLES TO {ROLE};
            END IF;
        """
        final_sql = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles
                WHERE rolname = '{ROLE}'
                  AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
                       OR rolcreaterole OR rolreplication OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION '{ROLE} must be a NOLOGIN NOINHERIT unprivileged group';
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_auth_members m
                JOIN pg_catalog.pg_roles granted ON granted.oid = m.roleid
                WHERE m.member = (
                    SELECT oid FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
                )
            ) THEN
                RAISE EXCEPTION '{ROLE} must not inherit another role';
            END IF;
            {grant_sql}
        """
    else:
        role_bootstrap = ""
        final_sql = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                IF EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_auth_members m
                    JOIN pg_catalog.pg_roles member ON member.oid = m.member
                    WHERE m.roleid = (
                        SELECT oid FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
                    )
                      AND member.rolcanlogin
                ) THEN
                    RAISE EXCEPTION 'Cannot drop {ROLE}: a login role is a member';
                END IF;

                REVOKE SELECT ON ALL TABLES IN SCHEMA {SCHEMAS} FROM {ROLE};
                REVOKE USAGE ON SCHEMA {SCHEMAS} FROM {ROLE};
                IF EXISTS (
                    SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{OWNER_ROLE}'
                ) THEN
                    ALTER DEFAULT PRIVILEGES FOR ROLE {OWNER_ROLE}
                        IN SCHEMA {SCHEMAS} REVOKE SELECT ON TABLES FROM {ROLE};
                END IF;
                DROP ROLE {ROLE};
            END IF;
        """

    op.execute(f"""
        DO $$
        BEGIN
            {role_bootstrap}
            {final_sql}
        END $$;
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
