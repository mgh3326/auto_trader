"""``retro_symbol_events`` daily bars proven by first receipt and revisions (hk 7095)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.services.retro_v1 import read_retro_symbol_events
from app.services.retro_v1 import retro_symbol_events as rse
from tests.services.retro_v1.support import operational_error, validate
from tests.services.retro_v1.symbol_events_golden import render
from tests.services.retro_v1.symbol_events_support import (
    AFTER,
    BEFORE,
    CUTOFF,
    DAY,
    bar,
    bar_revision,
    receipt_bar,
    session,
)

pytestmark = pytest.mark.unit

GOLDEN = Path(__file__).parent / "golden/retro_symbol_events_pre_7095.json"
#: The 2026-11-20 KR bar ends at 11:00 UTC; BEFORE (11-21 00:00 UTC) is after it.
FIRST = BEFORE
CHANGED = BEFORE + timedelta(hours=1)


async def read(fake: Any, **kw: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "symbol": "005930",
        "known_cutoff": "2026-11-23T00:00:00Z",
        "from_": DAY,
        "to": DAY,
    }
    params.update(kw)
    response = await read_retro_symbol_events(fake, **params)
    validate(response, "RetroSymbolEventsResponse")
    return response


def bars_of(response: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in response["data"] if r["row_type"] == "bar"]


def counts(response: dict[str, Any]) -> tuple[Any, Any]:
    return (
        response["excluded_after_cutoff"]["bars"],
        response["excluded_unproven"]["bars"],
    )


def revisions_read(fake: Any) -> list[str]:
    return [s for s in fake.statements if "_revisions" in s and "candles" in s]


# --------------------------------------------------------------------------
# rows without the new column read as before
# --------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("with_null_column", [False, True])
async def test_rows_without_a_first_receipt_are_byte_identical_to_the_golden(
    with_null_column: bool,
) -> None:
    assert await render(with_null_column=with_null_column) == GOLDEN.read_text()


@pytest.mark.asyncio
async def test_an_old_row_never_reads_a_revision_log() -> None:
    old = {**bar(stored_at=AFTER), "first_received_at": None}
    fake = session(bars=[old], bar_revisions=operational_error())
    response = await read(fake)
    assert counts(response) == (1, 0)
    assert revisions_read(fake) == []
    assert response["total"] == 0


@pytest.mark.asyncio
async def test_a_bar_the_last_write_proves_needs_no_log() -> None:
    shown = receipt_bar(first_received_at=FIRST, stored_at=BEFORE)
    fake = session(bars=[shown], bar_revisions=operational_error())
    response = await read(fake)
    assert [r["close_price"] for r in bars_of(response)] == ["70500.5000"]
    assert revisions_read(fake) == []


# --------------------------------------------------------------------------
# the value held at the cutoff
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_latest_revision_observed_by_the_cutoff_is_shown() -> None:
    current = receipt_bar(close="300", stored_at=AFTER)
    log = [
        bar_revision(
            current,
            prev_at=FIRST,
            observed_at=CHANGED,
            prev={"close": Decimal("100")},
            new={"close": Decimal("200.0000"), "source": "toss"},
        ),
        bar_revision(
            current,
            prev_at=CHANGED,
            observed_at=AFTER,
            prev={"close": Decimal("200"), "source": "toss"},
        ),
    ]
    fake = session(bars=[current], bar_revisions=log)
    response = await read(fake)
    (row,) = bars_of(response)
    assert row["close_price"] == "200.0000"
    assert row["source"] == "toss"
    assert row["stored_at"] == "2026-11-21T01:00:00Z"
    assert row["availability_basis"] == "last_stored_write"
    assert response["data_as_of"] == "2026-11-21T01:00:00Z"
    assert counts(response) == (0, 0)
    assert response["total"] == 1
    assert "300" not in str(response["data"])
    assert len(revisions_read(fake)) == 1


@pytest.mark.asyncio
async def test_a_revision_observed_exactly_at_the_cutoff_counts() -> None:
    current = receipt_bar(close="300")
    log = [
        bar_revision(
            current,
            prev_at=FIRST,
            observed_at=CUTOFF,
            prev={"close": Decimal("100")},
            new={"close": Decimal("200")},
        ),
        bar_revision(
            current,
            prev_at=CUTOFF,
            observed_at=AFTER,
            prev={"close": Decimal("200")},
        ),
    ]
    (row,) = bars_of(await read(session(bars=[current], bar_revisions=log)))
    assert (row["close_price"], row["stored_at"]) == ("200", "2026-11-23T00:00:00Z")


@pytest.mark.asyncio
async def test_with_no_revision_by_the_cutoff_the_first_value_is_shown() -> None:
    current = receipt_bar(close="300")
    log = [
        bar_revision(
            current,
            prev_at=FIRST,
            observed_at=AFTER,
            prev={"close": Decimal("100"), "volume": Decimal("5")},
        )
    ]
    (row,) = bars_of(await read(session(bars=[current], bar_revisions=log)))
    assert (row["close_price"], row["quantity"]) == ("100", "5")
    assert row["stored_at"] == "2026-11-21T00:00:00Z"


@pytest.mark.asyncio
async def test_each_venue_uses_its_own_log() -> None:
    krx = receipt_bar(venue="KRX", close="300")
    ntx = receipt_bar(venue="NTX", close="900")
    log = [
        bar_revision(
            ntx, prev_at=FIRST, observed_at=AFTER, prev={"close": Decimal("800")}
        ),
        bar_revision(
            krx, prev_at=FIRST, observed_at=AFTER, prev={"close": Decimal("100")}
        ),
    ]
    rows = bars_of(await read(session(bars=[krx, ntx], bar_revisions=log)))
    assert {r["venue"]: r["close_price"] for r in rows} == {
        "KRX": "100",
        "NTX": "800",
    }


@pytest.mark.asyncio
async def test_a_crypto_log_is_matched_by_instrument() -> None:
    spot = {
        **receipt_bar(venue="upbit", symbol="KRW-BTC", close="300"),
        "instrument_id": 7,
    }
    log = [
        {
            **bar_revision(
                spot,
                prev_at=FIRST + timedelta(days=1),
                observed_at=AFTER,
                prev={"close": Decimal("100")},
                bar_key=7,
            ),
            "prev_is_closed": True,
            "new_is_closed": True,
        }
    ]
    spot["first_received_at"] = FIRST + timedelta(days=1)
    response = await read(
        session(bars=[spot], bar_revisions=log, bar_table="public.crypto_candles_1d"),
        symbol="KRW-BTC",
    )
    assert [r["close_price"] for r in bars_of(response)] == ["100"]
    log[0]["prev_is_closed"] = False
    response = await read(
        session(bars=[spot], bar_revisions=log, bar_table="public.crypto_candles_1d"),
        symbol="KRW-BTC",
    )
    # held open at the cutoff: not a daily bar
    assert bars_of(response) == []
    assert counts(response) == (0, 1)


# --------------------------------------------------------------------------
# what a log cannot prove
# --------------------------------------------------------------------------
def _chain(current: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        bar_revision(
            current,
            prev_at=FIRST,
            observed_at=CHANGED,
            prev={"close": Decimal("100")},
            new={"close": Decimal("200")},
        ),
        bar_revision(
            current,
            prev_at=CHANGED,
            observed_at=AFTER,
            prev={"close": Decimal("200")},
        ),
    ]


def _break(how: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    current = receipt_bar(close="300")
    log = _chain(current)
    if how == "no_log":
        log = []
    elif how == "write_before_first_revision":
        log[0]["prev_ingested_at"] = FIRST + timedelta(seconds=1)
    elif how == "write_between_revisions":
        log[1]["prev_ingested_at"] = CHANGED + timedelta(seconds=1)
    elif how == "write_after_last_revision":
        current["ingested_at"] = AFTER + timedelta(seconds=1)
    elif how == "missing_last_revision":
        log = log[:1]
    elif how == "values_between_revisions":
        log[1]["prev_close"] = Decimal("201")
    elif how == "values_after_last_revision":
        current["close"] = Decimal("301")
    elif how == "time_runs_backwards":
        log[0]["observed_at"] = FIRST - timedelta(seconds=1)
        log[1]["prev_ingested_at"] = log[0]["observed_at"]
    return current, log


@pytest.mark.parametrize(
    "how",
    [
        "no_log",
        "write_before_first_revision",
        "write_between_revisions",
        "write_after_last_revision",
        "missing_last_revision",
        "values_between_revisions",
        "values_after_last_revision",
        "time_runs_backwards",
    ],
)
@pytest.mark.asyncio
async def test_an_incomplete_log_proves_nothing(how: str) -> None:
    current, log = _break(how)
    response = await read(session(bars=[current], bar_revisions=log))
    assert bars_of(response) == []
    assert counts(response) == (0, 1)
    assert response["total"] == 0


def test_the_unbroken_chain_is_the_control_for_the_broken_ones() -> None:
    current, log = _break("none")
    held = rse.held_bar(current, log, CUTOFF)
    assert held is not None
    assert (held[0]["close"], held[1]) == (Decimal("200"), CHANGED)


@pytest.mark.asyncio
async def test_a_value_written_before_the_session_ended_is_not_the_days_bar() -> None:
    forming = BEFORE - timedelta(days=1)  # 11-20 00:00 UTC, before the KR end
    current = receipt_bar(first_received_at=forming, close="300")
    log = [
        bar_revision(
            current,
            prev_at=forming,
            observed_at=AFTER,
            prev={"close": Decimal("100")},
        )
    ]
    response = await read(session(bars=[current], bar_revisions=log))
    assert bars_of(response) == []
    assert counts(response) == (0, 1)
    # the same bar with a settled value written after the end is proven
    log = [
        bar_revision(
            current,
            prev_at=forming,
            observed_at=CHANGED,
            prev={"close": Decimal("100")},
            new={"close": Decimal("200")},
        ),
        bar_revision(
            current,
            prev_at=CHANGED,
            observed_at=AFTER,
            prev={"close": Decimal("200")},
        ),
    ]
    response = await read(session(bars=[current], bar_revisions=log))
    assert [r["close_price"] for r in bars_of(response)] == ["200"]


@pytest.mark.asyncio
async def test_a_confirmation_proves_the_value_settled_when_it_was_observed() -> None:
    forming = BEFORE - timedelta(days=1)  # 11-20 00:00 UTC, before the KR end
    current = receipt_bar(first_received_at=forming, close="300")
    confirmation = bar_revision(
        current,
        prev_at=forming,
        observed_at=CHANGED,
        prev={"close": Decimal("100")},
        new={"close": Decimal("100")},
    )
    change = bar_revision(
        current, prev_at=CHANGED, observed_at=AFTER, prev={"close": Decimal("100")}
    )
    response = await read(session(bars=[current], bar_revisions=[confirmation, change]))
    (row,) = bars_of(response)
    assert (row["close_price"], row["stored_at"]) == ("100", "2026-11-21T01:00:00Z")
    assert counts(response) == (0, 0)
    # a cutoff before the confirmation only holds the pre-settle write
    response = await read(
        session(bars=[current], bar_revisions=[confirmation, change]),
        known_cutoff="2026-11-21T00:30:00Z",
    )
    assert bars_of(response) == []
    assert counts(response) == (0, 1)


@pytest.mark.asyncio
async def test_a_bar_first_received_after_the_cutoff_is_after_cutoff() -> None:
    late = receipt_bar(first_received_at=AFTER, stored_at=AFTER)
    fake = session(bars=[late])
    response = await read(fake)
    assert counts(response) == (1, 0)
    assert revisions_read(fake) == []


@pytest.mark.asyncio
async def test_a_bar_not_ended_by_the_cutoff_is_after_cutoff() -> None:
    open_day = receipt_bar(first_received_at=BEFORE - timedelta(days=1))
    fake = session(bars=[open_day])
    response = await read(fake, known_cutoff="2026-11-20T05:00:00Z")
    assert counts(response) == (1, 0)
    assert revisions_read(fake) == []


@pytest.mark.asyncio
async def test_a_failed_log_read_is_unknown_and_keeps_the_proven_bars() -> None:
    proven = receipt_bar(venue="NTX", stored_at=BEFORE)
    needs_log = receipt_bar(venue="KRX", stored_at=AFTER)
    response = await read(
        session(bars=[needs_log, proven], bar_revisions=operational_error())
    )
    assert [r["venue"] for r in bars_of(response)] == ["NTX"]
    assert counts(response) == (None, None)
    assert response["total"] is None
    pairs = {(u["field"], u["reason"]) for u in response["unknowns"]}
    assert ("source.bar_revisions", "upstream_error") in pairs


@pytest.mark.asyncio
async def test_a_capped_log_read_claims_nothing(monkeypatch) -> None:
    current = receipt_bar(close="300")
    log = _chain(current)
    monkeypatch.setattr(rse, "MAX_SOURCE_ROWS", len(log))
    response = await read(session(bars=[current], bar_revisions=log))
    assert bars_of(response) == []
    assert response["total"] is None
    pairs = {(u["field"], u["reason"]) for u in response["unknowns"]}
    assert ("source.bar_revisions", "incomplete_evidence") in pairs
