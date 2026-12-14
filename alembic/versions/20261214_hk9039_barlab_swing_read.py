"""hk 9039: let the barlab reader read the KR 200-day swing tables.

barlab (hk 8971) reads ``public.kr_swing_signals``, ``public.kr_swing_outcomes``,
``public.kr_swing_entries`` and ``public.kr_swing_sessions`` through
``at_barlab_reader`` for ``--compare`` and for label. hk 8716 moved those tables
from ``research`` to ``public``, leaving security-invoker compatibility views
under ``research``; the reader has no grant on the public base tables, so every
kr_swing read fails on pi. hk 9036 granted the writer group ``SELECT, INSERT``
on the same four tables.

This grants ``SELECT`` only, and only on the four relations below, to the
``at_barlab_reader`` group. No write, sequence, schema or future-table grant.
Schema ``USAGE`` on ``public`` is already granted by ``20261213_hk8897_barlab_reader``.

Grants follow hk 9005: applied only when both the group and ``barlab_reader_login``
exist, otherwise a warning and nothing is granted. The migration creates no role (the
production runner has ``NOCREATEROLE``); see ``docs/runbooks/barlab-postgres-reader.md``.
Downgrade revokes exactly these four grants.
"""

# expand-contract: contract-step 9039
from alembic import op

revision = "20261214_hk9039_barlab_swing_read"
down_revision = "20261214_hk9036_barlab_swing"
branch_labels = None
depends_on = None

ROLE = "at_barlab_reader"
LOGIN_ROLE = "barlab_reader_login"

TABLES = (
    "public.kr_swing_signals",
    "public.kr_swing_outcomes",
    "public.kr_swing_entries",
    "public.kr_swing_sessions",
)


def _statements(verb: str, direction: str, grant: bool) -> str:
    return "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} SELECT ON TABLE {name} {direction} {ROLE};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing barlab reader object {name}';
        END IF;
        """
        for name in TABLES
    )


def _acl(*, grant: bool) -> None:
    if grant:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles
                WHERE rolname = '{ROLE}'
                  AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
                       OR rolcreaterole OR rolreplication OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION '{ROLE} must be a NOLOGIN NOINHERIT unprivileged group';
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{LOGIN_ROLE}'
            ) THEN
                {_statements("GRANT", "TO", True)}
            ELSE
                RAISE WARNING 'barlab reader public grants skipped: group or login is absent';
            END IF;
        """
    else:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                {_statements("REVOKE", "FROM", False)}
            END IF;
        """
    op.execute(f"""
        DO $$
        BEGIN
            {body}
        END $$;
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
