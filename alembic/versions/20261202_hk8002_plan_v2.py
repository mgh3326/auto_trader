"""hk 8002: level plan v2 plumbing columns on ``public.level_plans``.

Revision ID: 20261202_hk8002_plan_v2
Revises: 20261202_hk8005_plan_excluded

Additive and nullable. A level plan now also stores the fields downstream
consumers (the E1 issuer, Fillwire, retro) join and trade on:

* ``scoring_run_id`` — the candidate-scoring run the plan was built from;
* ``session`` / ``venue`` / ``account_type`` / ``side`` / ``rule_version`` /
  ``horizon`` — one group, all NULL (a row stored before this revision) or all
  set;
* ``trigger_kind`` + ``trigger_params`` stored apart from the order price
  ``price_method`` + ``price_lower`` + ``price_upper`` — set on an ``active`` row,
  NULL on a ``watch`` row;
* ``judgement`` / ``thesis_state`` / ``next_review_date`` — long-horizon rows only.

``quantity``, ``valid_until`` (expiry) and ``invalidation_price`` already exist and
are reused. No rule changes: ``level-plan-v1`` numbers map into the new fields
(``app/services/level_plans/v2.py``). Rows stored earlier keep NULL here and are
mapped on read; the tables stay append-only, so there is no backfill.

No new table, sequence or function, so no new object grant. The idempotent
conditional ``at_app`` grant below repeats the hk 7464 table grant (it covers new
columns) so a database where the role appeared later is still correct
(hard rule 18).

The CHECKs are added ``NOT VALID`` and validated in the same transaction by the
next statement; every existing row has every v2 column NULL, so validation cannot
fail and the ACCESS EXCLUSIVE window is one short scan of an append-only table.

Downgrade refuses while any row carries a v2 value (dropping the columns would
discard it); a table with only pre-v2 rows downgrades.
"""

# expand-contract: contract-step 8002
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261202_hk8002_plan_v2"
down_revision: str | Sequence[str] | None = "20261202_hk8005_plan_excluded"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "level_plans"

SESSIONS = (
    "krx_regular",
    "nxt_pre",
    "nxt_after",
    "us_pre",
    "us_regular",
    "us_post",
    "us_day",
    "crypto_24h",
)
VENUES = ("KRX", "NXT", "US", "US_DAY", "UPBIT", "BINANCE")
ACCOUNT_TYPES = ("live", "mock", "demo", "shadow")
SIDES = ("buy", "reduce")
HORIZONS = ("short", "long")
JUDGEMENTS = ("hold", "reduce", "exit")
THESIS_STATES = ("intact", "weakened", "broken", "unreviewed")
TRIGGER_KINDS = ("price_at_or_below", "price_at_or_above")
PRICE_METHODS = ("limit_zone",)
MARKET_VENUE_SESSIONS = (
    ("kr", "KRX", "krx_regular"),
    ("kr_nxt", "NXT", "nxt_pre"),
    ("kr_nxt", "NXT", "nxt_after"),
    ("us", "US", "us_pre"),
    ("us", "US", "us_regular"),
    ("us", "US", "us_post"),
    ("us_day", "US_DAY", "us_day"),
    ("upbit", "UPBIT", "crypto_24h"),
    ("binance", "BINANCE", "crypto_24h"),
)

GROUP_COLUMNS = ("session", "venue", "account_type", "side", "rule_version", "horizon")
ORDER_COLUMNS = (
    "trigger_kind",
    "trigger_params",
    "price_method",
    "price_lower",
    "price_upper",
)
NEW_COLUMNS = (
    "scoring_run_id",
    *GROUP_COLUMNS,
    *ORDER_COLUMNS,
    "judgement",
    "thesis_state",
    "next_review_date",
)


def _in(column: str, words: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(word) for word in words)})"


def _nullable_in(column: str, words: tuple[str, ...]) -> str:
    return f"{column} IS NULL OR {_in(column, words)}"


def _null(columns: tuple[str, ...]) -> str:
    return " AND ".join(f"{column} IS NULL" for column in columns)


def _not_null(columns: tuple[str, ...]) -> str:
    return " AND ".join(f"{column} IS NOT NULL" for column in columns)


#: Constraint short name -> expression. The model carries the same text.
CHECKS: dict[str, str] = {
    "v2_session": _nullable_in("session", SESSIONS),
    "v2_venue": _nullable_in("venue", VENUES),
    "v2_account_type": _nullable_in("account_type", ACCOUNT_TYPES),
    "v2_side": _nullable_in("side", SIDES),
    "v2_horizon": _nullable_in("horizon", HORIZONS),
    "v2_judgement": _nullable_in("judgement", JUDGEMENTS),
    "v2_thesis_state": _nullable_in("thesis_state", THESIS_STATES),
    "v2_trigger_kind": _nullable_in("trigger_kind", TRIGGER_KINDS),
    "v2_price_method": _nullable_in("price_method", PRICE_METHODS),
    "v2_market_venue_session": (
        "session IS NULL OR (market, venue, session) IN ("
        + ", ".join(
            f"({market!r}, {venue!r}, {session!r})"
            for market, venue, session in MARKET_VENUE_SESSIONS
        )
        + ")"
    ),
    "v2_group": f"({_null(GROUP_COLUMNS)}) OR ({_not_null(GROUP_COLUMNS)})",
    "v2_account_mock": (
        "account_type IS NULL OR ((account_type = 'live') = (NOT mock_only))"
    ),
    "v2_order_fields": (
        f"side IS NULL OR (state = 'active' AND {_not_null(ORDER_COLUMNS)}) "
        f"OR (state = 'watch' AND {_null(ORDER_COLUMNS)})"
    ),
    "v2_price_bounds": (
        "(price_lower IS NULL OR price_lower > 0) AND "
        "(price_upper IS NULL OR price_upper >= price_lower)"
    ),
    "v2_trigger_params": (
        "trigger_params IS NULL OR jsonb_typeof(trigger_params) = 'object'"
    ),
    "v2_long_horizon": (
        "horizon IS NULL OR (horizon = 'long' AND thesis_state IS NOT NULL AND "
        "next_review_date IS NOT NULL) OR (horizon = 'short' AND "
        "judgement IS NULL AND thesis_state IS NULL AND next_review_date IS NULL)"
    ),
}

GRANT_DDL = """DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
    GRANT SELECT, INSERT ON public.level_plans TO at_app;
    END IF; END $$"""


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("scoring_run_id", sa.Uuid(), nullable=True))
    op.add_column(TABLE, sa.Column("session", sa.String(12), nullable=True))
    op.add_column(TABLE, sa.Column("venue", sa.String(8), nullable=True))
    op.add_column(TABLE, sa.Column("account_type", sa.String(8), nullable=True))
    op.add_column(TABLE, sa.Column("side", sa.String(8), nullable=True))
    op.add_column(TABLE, sa.Column("rule_version", sa.String(40), nullable=True))
    op.add_column(TABLE, sa.Column("horizon", sa.String(8), nullable=True))
    op.add_column(TABLE, sa.Column("trigger_kind", sa.String(24), nullable=True))
    op.add_column(
        TABLE,
        sa.Column(
            "trigger_params", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
    )
    op.add_column(TABLE, sa.Column("price_method", sa.String(16), nullable=True))
    op.add_column(TABLE, sa.Column("price_lower", sa.Numeric(38, 12), nullable=True))
    op.add_column(TABLE, sa.Column("price_upper", sa.Numeric(38, 12), nullable=True))
    op.add_column(TABLE, sa.Column("judgement", sa.String(8), nullable=True))
    op.add_column(TABLE, sa.Column("thesis_state", sa.String(12), nullable=True))
    op.add_column(TABLE, sa.Column("next_review_date", sa.Date(), nullable=True))
    # The constraint names are written final (``ck_<table>_<name>``): passing the
    # short name through the naming convention would depend on it being applied.
    for name, expression in CHECKS.items():
        # expand-contract: contract-step 8002
        op.execute(
            f"ALTER TABLE public.{TABLE} ADD CONSTRAINT ck_{TABLE}_{name} "
            f"CHECK ({expression}) NOT VALID"
        )
        # expand-contract: contract-step 8002
        op.execute(f"ALTER TABLE public.{TABLE} VALIDATE CONSTRAINT ck_{TABLE}_{name}")
    op.create_index(
        "ix_level_plans_scoring_run",
        TABLE,
        ["scoring_run_id"],
        postgresql_where=sa.text("scoring_run_id IS NOT NULL"),
    )
    # expand-contract: contract-step 8002
    op.execute(GRANT_DDL)


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(sa.text(f"LOCK TABLE public.{TABLE} IN ACCESS EXCLUSIVE MODE"))
    populated = " OR ".join(f"{column} IS NOT NULL" for column in NEW_COLUMNS)
    count = connection.execute(
        sa.text(f"SELECT count(*) FROM public.{TABLE} WHERE {populated}")
    ).scalar_one()
    if count:
        raise RuntimeError(
            f"refusing to downgrade: {TABLE} has {count} rows with v2 values"
        )
    op.drop_index("ix_level_plans_scoring_run", table_name=TABLE)
    for name in reversed(tuple(CHECKS)):
        # expand-contract: contract-step 8002
        op.execute(
            f"ALTER TABLE public.{TABLE} DROP CONSTRAINT IF EXISTS ck_{TABLE}_{name}"
        )
    for column in reversed(NEW_COLUMNS):
        op.drop_column(TABLE, column)
