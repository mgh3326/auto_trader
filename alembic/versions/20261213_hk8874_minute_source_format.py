"""hk 8874: minute bar ``source`` is a format check, not a closed list.

Operator decision 2026-12-13: KRX/NXT minute bars from different brokers are the
same exchange data, so ``source`` records provenance only. The closed CHECK
lists on the operational KR/US minute tables (``public``, hk 8715) and on their
research staging tables refuse new brokers (NH, KB) and fail fillwire's whole
batch. Each list is replaced by one format check. The column, the unique key
``(time, symbol, venue)`` and first-writer-wins are unchanged.

Additive: each new CHECK is added NOT VALID and then VALIDATE. Downgrade restores
the old list only while no row holds a value outside it; otherwise it refuses.
The KR futures minute table keeps its own closed list (not in this migration).
"""

# expand-contract: contract-step 8874

from alembic import op

revision = "20261213_hk8874_minute_source_format"
down_revision = "20261214_hk8865_ft_minute_grants"
branch_labels = None
depends_on = None

#: Postgres form of ``app.services.research_candles.minute_ingest.SOURCE_FORMAT``.
SOURCE_FORMAT = "^[A-Z][A-Z0-9_]{1,23}$"

KR_OLD = ("KIWOOM", "KIS", "TOSS", "UNKNOWN")
US_OLD = ("KIS", "TOSS", "YAHOO", "UNKNOWN")

#: (table, closed list it had, constraint name it had, new format constraint name)
TABLES = (
    (
        "public.kr_candles_1m",
        KR_OLD,
        "kr_candles_1m_source_check",
        "ck_public_kr_candles_1m_source_format",
    ),
    (
        "public.us_candles_1m",
        US_OLD,
        "us_candles_1m_source_check",
        "ck_public_us_candles_1m_source_format",
    ),
    (
        "research.kr_candles_1m",
        KR_OLD,
        "ck_research_kr_candles_1m_source",
        "ck_research_kr_candles_1m_source_format",
    ),
    (
        "research.us_candles_1m",
        US_OLD,
        "ck_research_us_candles_1m_source",
        "ck_research_us_candles_1m_source_format",
    ),
)


def _literals(values: tuple[str, ...]) -> str:
    # Plain SQL literals, for statements that run directly inside the DO block.
    return ", ".join(f"'{value}'" for value in values)


def _execute_literals(values: tuple[str, ...]) -> str:
    # The same list for a statement passed as a string to EXECUTE (quotes doubled).
    return ", ".join(f"''{value}''" for value in values)


def _drop_source_checks(table: str) -> str:
    # Drops every CHECK that mentions ``source`` (the closed list, whatever its name).
    return f"""
    FOR c IN SELECT conname FROM pg_constraint
             WHERE conrelid = to_regclass('{table}')
               AND contype = 'c'
               AND pg_get_constraintdef(oid) ILIKE '%source%' LOOP
        EXECUTE format('ALTER TABLE {table} DROP CONSTRAINT %I', c.conname);
    END LOOP;
    """


def _upgrade_sql(table: str, new_name: str) -> str:
    return f"""
DO $source$
DECLARE
    c record;
BEGIN
    IF to_regclass('{table}') IS NULL THEN
        RETURN;
    END IF;
    {_drop_source_checks(table)}
    EXECUTE 'ALTER TABLE {table} ADD CONSTRAINT {new_name} CHECK (source ~ ''{SOURCE_FORMAT}'') NOT VALID';
    EXECUTE 'ALTER TABLE {table} VALIDATE CONSTRAINT {new_name}';
END
$source$;
"""


def _downgrade_sql(
    table: str, old: tuple[str, ...], old_name: str, new_name: str
) -> str:
    return f"""
DO $source$
DECLARE
    c record;
BEGIN
    IF to_regclass('{table}') IS NULL THEN
        RETURN;
    END IF;

    LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE;
    IF EXISTS (
        SELECT 1 FROM {table}
        WHERE source IS NOT NULL AND source NOT IN ({_literals(old)})
    ) THEN
        RAISE EXCEPTION 'Cannot restore the closed source list on {table}: a row holds another source';
    END IF;

    {_drop_source_checks(table)}
    EXECUTE 'ALTER TABLE {table} ADD CONSTRAINT {old_name} CHECK (source IN ({_execute_literals(old)}))';
END
$source$;
"""


def upgrade() -> None:
    for table, _old, _old_name, new_name in TABLES:
        op.execute(_upgrade_sql(table, new_name))


def downgrade() -> None:
    for table, old, old_name, new_name in TABLES:
        op.execute(_downgrade_sql(table, old, old_name, new_name))
