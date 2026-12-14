"""hk 9036: let barlab write the KR 200-day swing record and label tables.

Operator decision ``decision/2026-12-14/at-signals-screeners-to-barlab`` moves
the KR 200-day breakout record and label (kr_swing, hk 8231) to barlab
(hk 8971). barlab writes the results through the NOLOGIN group
``at_barlab_writer``, the same role that hk 8967 provisioned for the KR signal
tables.

This grants that group ``SELECT, INSERT`` on exactly ``public.kr_swing_signals``,
``public.kr_swing_outcomes``, ``public.kr_swing_entries`` and
``public.kr_swing_sessions``, and ``USAGE, SELECT`` on the two identity
sequences ``public.kr_swing_signals_id_seq`` and
``public.kr_swing_outcomes_id_seq`` — nothing else: no UPDATE, DELETE,
TRUNCATE, schema-wide or default privilege. The tables' insert-only triggers
still reject UPDATE/DELETE/TRUNCATE for every role.

Grants apply only when the ``at_barlab_writer`` group exists, otherwise a
warning and nothing is granted. The migration creates no role and never drops
one: the production runner ``at_migration_owner`` has ``NOCREATEROLE`` and does
not own the admin-created group, so the downgrade only revokes the grants.
"""

# expand-contract: contract-step 9036
from alembic import op

revision = "20261214_hk9036_barlab_swing"
down_revision = "20261214_hk9031_barlab_rating"
branch_labels = None
depends_on = None

ROLE = "at_barlab_writer"

TABLES = (
    "public.kr_swing_signals",
    "public.kr_swing_outcomes",
    "public.kr_swing_entries",
    "public.kr_swing_sessions",
)

SEQUENCES = (
    "public.kr_swing_signals_id_seq",
    "public.kr_swing_outcomes_id_seq",
)


def _statements(verb: str, direction: str, grant: bool) -> str:
    entries = (
        *(("TABLE", "SELECT, INSERT", name) for name in TABLES),
        *(("SEQUENCE", "USAGE, SELECT", name) for name in SEQUENCES),
    )
    return "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} {privileges} ON {kind} {name} {direction} {ROLE};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing barlab writer object {name}';
        END IF;
        """
        for kind, privileges, name in entries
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
            ) THEN
                {_statements("GRANT", "TO", True)}
            ELSE
                RAISE WARNING 'barlab swing writer grants skipped: group is absent';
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
