"""Trim stored FnGuide data to what the code reads (hk 8654).

Revision ID: 20261210_hk8654_fnguide_trim
Revises: 20261209_hk8628_tech_rating
Create Date: 2026-12-10

Decision ``decision/2026-12-10/at-store-needed-only``. Data only; no object is
created, altered or dropped, so no grant changes (hard rule 18).

The writer (``app/services/fnguide_consensus/writer.py``) now stores only the cells a
reader asks for (``app/services/fnguide_consensus/kept_items.py``) and does not store a
Finance page equal to the latest stored one. This migration brings the rows already
stored to the same state, in three resumable phases, each in autocommit batches:

0. delete orphan Finance snapshots (status ``parsed`` with no value row) left by an
   interrupted earlier run, before anything else is deleted;
A. delete ``fnguide_values`` rows outside the kept list (keyed by id windows);
B. delete the Finance snapshots whose status, reason and kept cells equal the previous
   Finance snapshot of the same symbol, so the first observation of every value run
   stays (per symbol batches). A snapshot and its values go in ONE statement, so no
   point between batches shows a snapshot without its values;
C. NULL ``raw_embedded`` (``raw_reason='not_stored'``) of Consensus snapshots.

``raw_embedded`` of Finance and Invest snapshots is left as it is on purpose. The
screener reader joins ``fnguide_values.xmin = fnguide_snapshots.xmin`` and filters on
the snapshot's commit timestamp; an UPDATE gives the snapshot a new xmin, which would
detach its values and move its commit time to the migration. Finance raw JSON mostly
disappears with phase B; Invest raw JSON (about 68 MiB at the time of writing) stays.

Refuses (raises, nothing deleted) when the tables or columns are not the expected
shape, when a page outside the three known appears, or when a Finance snapshot is
referenced by ``fnguide_reports``. It also refuses offline (``--sql``) mode: the
batches depend on what the database holds, so no static script can stand in for it.
Re-running after an interruption is safe: phase 0 removes any orphan an earlier
(pre-atomic) run left, and every later phase is idempotent.

Phase 0 limit: a Finance snapshot that is ``parsed`` but holds no value row cannot be
told apart from an orphan, so a (degenerate) one whose cells were all outside the kept
list and already deleted by an earlier run of phase A is removed too. A snapshot
trimmed to zero cells by phase A of THIS run is not touched (phase 0 runs first).

Disk space: deleted rows become dead tuples. The design session runs
``VACUUM (VERBOSE) public.fnguide_values, public.fnguide_snapshots`` afterwards to
reuse the space, and ``VACUUM FULL`` (or ``pg_repack``) only if the file size must
shrink; this migration does not take that lock.

Downgrade is a no-op: the deleted rows are not recoverable and are not needed by any
reader (the unchanged Finance days resolve to the first observation of their run).
"""

# expand-contract: contract-step 8658
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261210_hk8654_fnguide_trim"
down_revision: str | Sequence[str] | None = "20261209_hk8628_tech_rating"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A literal copy of app/services/fnguide_consensus/kept_items.py (a migration must not
# follow later edits to it); tests/services/fnguide_consensus/test_trim_migration.py
# pins the two together.
_WHOLE_SECTIONS = ["consensus"]
_KEPT_ITEMS = {
    "finIncome": [
        "매출액(수익)",
        "매출액",
        "매출총이익",
        "영업이익",
        "(지배주주지분)당기순이익",
        "당기순이익",
        "법인세비용차감전계속사업이익",
        "법인세비용",
    ],
    "finBalance": [
        "자산총계",
        "지배주주지분",
        "자본총계",
        "부채총계",
        "유동자산",
        "유동부채",
        "현금및현금성자산",
        "단기차입금",
        "장기차입금",
        "사채",
        "유동성장기부채",
    ],
    "finCashFlow": ["영업활동으로인한현금흐름"],
    "invValueIndex": [
        "EPS",
        "EBITDA",
        "EV/EBITDA",
        "CAPEX",
        "FCF",
        "매출액",
        "당기순이익(지배)",
        "자본총계(지배)",
    ],
    "invDividend": ["DPS"],
}
_SKIP_UNCHANGED_PAGES = ["Finance"]
_RAW_NOT_STORED = "not_stored"

_ID_WINDOW = 50_000
_SYMBOL_BATCH = 100

_EXPECTED_COLUMNS = {
    "fnguide_snapshots": {
        "id",
        "symbol",
        "page",
        "observed_date",
        "status",
        "reason",
        "raw_embedded",
        "raw_reason",
    },
    "fnguide_values": {
        "id",
        "snapshot_id",
        "section",
        "item_name",
        "item_code",
        "item_qualifier",
        "column_key",
        "column_label",
        "value_text",
        "value_reason",
        "unit",
        "digit",
    },
}

# The kept cells: a whole section, or a section with a closed item list.
_KEPT_PREDICATE = (
    "(v.section = ANY(:whole) OR "
    + " OR ".join(
        f"(v.section = :sec_{index} AND v.item_name = ANY(:items_{index}))"
        for index in range(len(_KEPT_ITEMS))
    )
    + ")"
)

# One signature per snapshot over exactly what the writer compares: status, reason and
# the kept cells. NULL and '' stay distinct (chr(1) stands for NULL).
_SIGNATURE = """
    SELECT s.id, s.symbol, s.page, s.observed_date,
           md5(s.status || chr(31) || coalesce(s.reason, chr(1)) || chr(31)
               || coalesce(a.cells, '')) AS sig
    FROM public.fnguide_snapshots AS s
    LEFT JOIN LATERAL (
        SELECT string_agg(
                   concat_ws(chr(31), v.section, v.item_name, v.item_code,
                             v.item_qualifier, v.column_key,
                             coalesce(v.column_label, chr(1)),
                             coalesce(v.value_text, chr(1)),
                             coalesce(v.value_reason, chr(1)),
                             coalesce(v.unit, chr(1)),
                             coalesce(v.digit::text, chr(1))),
                   chr(30)
                   ORDER BY v.section, v.item_name, v.item_code, v.item_qualifier,
                            v.column_key) AS cells
        FROM public.fnguide_values AS v
        WHERE v.snapshot_id = s.id
    ) AS a ON true
    WHERE s.page = ANY(:pages) AND s.symbol = ANY(:symbols)
"""

# Finance snapshots that claim values (status 'parsed', value_count > 0) but have none.
_ORPHAN_SNAPSHOTS = (
    "DELETE FROM public.fnguide_snapshots AS s "
    "WHERE s.page = ANY(:pages) AND s.status = 'parsed' AND s.value_count > 0 "
    "AND s.id >= :low AND s.id < :high "
    "AND NOT EXISTS (SELECT 1 FROM public.fnguide_values AS v "
    "WHERE v.snapshot_id = s.id)"
)

# One statement: the values and their snapshots are deleted together or not at all.
_DELETE_SNAPSHOTS_WITH_VALUES = (
    "WITH gone AS ("
    "    DELETE FROM public.fnguide_values WHERE snapshot_id = ANY(:ids)"
    ") DELETE FROM public.fnguide_snapshots WHERE id = ANY(:ids)"
)

_UNCHANGED_IDS = (
    "SELECT id FROM ("
    "    SELECT id, sig = lag(sig) OVER ("
    "        PARTITION BY symbol, page ORDER BY observed_date, id)"
    "           AS same FROM (" + _SIGNATURE + ") AS signed"
    ") AS marked WHERE same"
)


def _kept_params() -> dict[str, object]:
    params: dict[str, object] = {"whole": _WHOLE_SECTIONS}
    for index, (section, items) in enumerate(_KEPT_ITEMS.items()):
        params[f"sec_{index}"] = section
        params[f"items_{index}"] = items
    return params


def _check_shape(conn: sa.Connection) -> None:
    """Refuse anything but the table shape this migration was written for."""
    for table, expected in _EXPECTED_COLUMNS.items():
        found = {
            row[0]
            for row in conn.execute(
                sa.text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = :table"
                ),
                {"table": table},
            )
        }
        if not expected <= found:
            raise RuntimeError(
                f"hk 8654 refuses: public.{table} is missing columns "
                f"{sorted(expected - found)}"
            )
    raw_reason_length = conn.execute(
        sa.text(
            "SELECT character_maximum_length FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'fnguide_snapshots' "
            "AND column_name = 'raw_reason'"
        )
    ).scalar_one()
    if raw_reason_length is None or raw_reason_length < len(_RAW_NOT_STORED):
        raise RuntimeError("hk 8654 refuses: fnguide_snapshots.raw_reason is too short")
    unknown_pages = conn.execute(
        sa.text(
            "SELECT count(*) FROM public.fnguide_snapshots "
            "WHERE page NOT IN ('Consensus', 'Invest', 'Finance')"
        )
    ).scalar_one()
    if unknown_pages:
        raise RuntimeError(
            f"hk 8654 refuses: {unknown_pages} snapshots on an unknown page"
        )
    referenced = conn.execute(
        sa.text(
            "SELECT count(*) FROM public.fnguide_reports AS r "
            "JOIN public.fnguide_snapshots AS s ON s.id = r.snapshot_id "
            "WHERE s.page = ANY(:pages)"
        ),
        {"pages": _SKIP_UNCHANGED_PAGES},
    ).scalar_one()
    if referenced:
        raise RuntimeError(
            f"hk 8654 refuses: {referenced} reports belong to a page whose "
            "unchanged snapshots would be deleted"
        )


def _id_windows(conn: sa.Connection, table: str) -> list[tuple[int, int]]:
    low, high = conn.execute(
        sa.text(f"SELECT min(id), max(id) FROM public.{table}")
    ).one()
    if low is None:
        return []
    return [(start, start + _ID_WINDOW) for start in range(low, high + 1, _ID_WINDOW)]


def _delete_values_outside_kept_list(conn: sa.Connection) -> None:
    statement = sa.text(
        "DELETE FROM public.fnguide_values AS v "
        "WHERE v.id >= :low AND v.id < :high AND NOT " + _KEPT_PREDICATE
    )
    for low, high in _id_windows(conn, "fnguide_values"):
        conn.execute(statement, {"low": low, "high": high, **_kept_params()})


def _delete_unchanged_snapshots(conn: sa.Connection) -> None:
    symbols = [
        row[0]
        for row in conn.execute(
            sa.text(
                "SELECT DISTINCT symbol FROM public.fnguide_snapshots "
                "WHERE page = ANY(:pages) ORDER BY symbol"
            ),
            {"pages": _SKIP_UNCHANGED_PAGES},
        )
    ]
    for start in range(0, len(symbols), _SYMBOL_BATCH):
        ids = [
            row[0]
            for row in conn.execute(
                sa.text(_UNCHANGED_IDS),
                {
                    "pages": _SKIP_UNCHANGED_PAGES,
                    "symbols": symbols[start : start + _SYMBOL_BATCH],
                },
            )
        ]
        if not ids:
            continue
        conn.execute(sa.text(_DELETE_SNAPSHOTS_WITH_VALUES), {"ids": ids})


def _delete_orphan_finance_snapshots(conn: sa.Connection) -> None:
    """Remove snapshots an interrupted earlier run left without their values."""
    statement = sa.text(_ORPHAN_SNAPSHOTS)
    for low, high in _id_windows(conn, "fnguide_snapshots"):
        conn.execute(
            statement, {"pages": _SKIP_UNCHANGED_PAGES, "low": low, "high": high}
        )


def _null_consensus_raw(conn: sa.Connection) -> None:
    statement = sa.text(
        "UPDATE public.fnguide_snapshots SET raw_embedded = NULL, "
        "raw_reason = :reason WHERE page = 'Consensus' AND raw_embedded IS NOT NULL "
        "AND id >= :low AND id < :high"
    )
    for low, high in _id_windows(conn, "fnguide_snapshots"):
        conn.execute(statement, {"low": low, "high": high, "reason": _RAW_NOT_STORED})


def _verify(conn: sa.Connection) -> None:
    left = conn.execute(
        sa.text(
            "SELECT count(*) FROM public.fnguide_values AS v WHERE NOT "
            + _KEPT_PREDICATE
        ),
        _kept_params(),
    ).scalar_one()
    if left:
        raise RuntimeError(f"hk 8654: {left} values outside the kept list remain")


def _trim(conn: sa.Connection) -> None:
    _check_shape(conn)
    conn.execute(sa.text("SET lock_timeout = '5s'"))
    try:
        _delete_orphan_finance_snapshots(conn)
        _delete_values_outside_kept_list(conn)
        _delete_unchanged_snapshots(conn)
        _null_consensus_raw(conn)
        _verify(conn)
    finally:
        conn.execute(sa.text("RESET lock_timeout"))


def upgrade() -> None:
    migration = op.get_context()
    if migration.as_sql:
        # The batches depend on what the database holds; a silent no-op would let an
        # operator believe the trim was applied.
        raise RuntimeError(
            "hk 8654 refuses offline (--sql) mode: this data migration must run "
            "against the database (alembic upgrade head)"
        )
    with migration.autocommit_block():
        _trim(op.get_bind())


def downgrade() -> None:
    # No-op: the deleted values and unchanged Finance snapshots are not recoverable and
    # no reader needs them. Nothing to restore.
    pass
