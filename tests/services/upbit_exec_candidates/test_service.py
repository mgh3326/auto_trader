"""End-to-end snapshot assembly with the DB reads and book GET faked (hk 7356)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.services.upbit_exec_candidates import contracts as c
from app.services.upbit_exec_candidates import events as ev
from app.services.upbit_exec_candidates import service
from app.services.upbit_market_event import classify_market_event
from tests.services.upbit_exec_candidates._fixtures import (
    ANCHOR,
    NOW,
    book_row,
    price_inputs,
)

pytestmark = pytest.mark.unit


class _Session:
    def __init__(self) -> None:
        self.rollbacks = 0

    async def rollback(self) -> None:
        self.rollbacks += 1


def _patch_reads(monkeypatch, *, previous=None, notices=(), feed_newest=NOW):
    async def prices(session, *, anchor):
        assert anchor == ANCHOR
        return [
            price_inputs(
                "KRW-BTC", end="102", start_1h="101", start_24h="100", value="900"
            ),
            price_inputs(
                "KRW-AAA", end="110", start_1h="100", start_24h="100", value="10"
            ),
            price_inputs(
                "KRW-DASH", end="100", start_1h="100", start_24h="100", value="500"
            ),
            price_inputs("bad market", end="1", start_1h="1", start_24h="1"),
        ]

    async def market_events(session, *, quote_currency, now):
        return {
            market: classify_market_event(
                market=market,
                market_event={"warning": False, "caution": {}},
                observed_at=NOW - timedelta(hours=1),
                now=now,
            )
            for market in ("KRW-BTC", "KRW-AAA", "KRW-DASH")
        }

    async def load_notices(session, *, now):
        return list(notices)

    async def newest(session, *, now):
        return feed_newest

    async def prev(session, *, now):
        return previous

    monkeypatch.setattr(service.reader, "load_price_inputs", prices)
    monkeypatch.setattr(service, "load_market_event_states", market_events)
    monkeypatch.setattr(service.reader, "load_notices", load_notices)
    monkeypatch.setattr(service.reader, "load_newest_notice_received_at", newest)
    monkeypatch.setattr(service.reader, "load_previous_event_reasons", prev)


def _fetcher(seen: list):
    async def fetch(markets):
        seen.append(list(markets))
        rows = {
            "KRW-BTC": (
                book_row(
                    "KRW-BTC", bid="100000000", ask="100001000", size="5", step="1000"
                ),
                NOW,
            ),
            "KRW-DASH": (
                book_row("KRW-DASH", bid="10000", ask="10001", size="1000"),
                NOW,
            ),
        }
        return rows, {"KRW-AAA": "HTTPStatusError"}

    return fetch


@pytest.mark.asyncio
async def test_snapshot_separates_book_and_event_reasons(monkeypatch) -> None:
    suspend = ev.Notice(
        base="DASH",
        kind="deposit_withdrawal_suspend",
        released_at=NOW - timedelta(hours=1),
        source_event_id="9",
        first_received_at=NOW - timedelta(hours=1),
    )
    _patch_reads(monkeypatch, notices=[suspend])
    seen: list = []
    built = await service.build_snapshot(
        _Session(), limit=3, now=NOW, fetch_books=_fetcher(seen)
    )
    assert seen == [["KRW-AAA", "KRW-BTC", "KRW-DASH"]]
    payload = built.as_dict()
    rows = {row["market"]: row for row in payload["candidates"]}
    assert [row["market"] for row in payload["candidates"]] == sorted(rows)

    assert rows["KRW-BTC"]["executable"] is True
    assert rows["KRW-BTC"]["reasons"] == []

    dash = rows["KRW-DASH"]
    assert dash["executable"] is False
    assert dash["executable_on_book"] is True
    assert dash["event_changed_judgement"] is True
    assert dash["reasons"] == [c.REASON_DEPOSIT_WITHDRAWAL_SUSPENDED]
    assert dash["events"]["trading_halt_inferred_from_deposit_withdrawal"] is False
    assert dash["book"]["best_bid"] == "10000"

    aaa = rows["KRW-AAA"]
    assert aaa["book_reasons"] == [c.REASON_BOOK_UNAVAILABLE]
    assert aaa["event_reasons"] == []
    assert aaa["price"]["strength_rank"] == {"1h": 1, "24h": 1}
    assert aaa["price"]["value_rank_24h"] == 3
    assert aaa["events"]["token_unlock"]["state"] == "unknown"
    assert aaa["event_change_since_previous"] == {"previous": None}

    assert payload["candidate_count"] == 3
    assert payload["executable_count"] == 1
    assert payload["universe_size"] == 3
    assert payload["benchmark"] == {"market": "KRW-BTC", "known": True}
    assert payload["params"]["rules_version"] == c.RULES_VERSION
    assert payload["anchor_at"] == ANCHOR.isoformat()


@pytest.mark.asyncio
async def test_stale_notice_feed_and_previous_snapshot(monkeypatch) -> None:
    _patch_reads(
        monkeypatch,
        previous={"KRW-BTC": [], "KRW-DASH": [c.REASON_CAUTION]},
        feed_newest=NOW - timedelta(days=3),
    )
    built = await service.build_snapshot(
        _Session(), limit=3, now=NOW, fetch_books=_fetcher([])
    )
    payload = built.as_dict()
    assert "notice_feed_stale" in payload["warnings"]
    rows = {row["market"]: row for row in payload["candidates"]}
    assert rows["KRW-BTC"]["reasons"] == [c.REASON_UNKNOWN_EVENT_STATE]
    assert rows["KRW-DASH"]["event_change_since_previous"] == {
        "previous": "present",
        "added": [c.REASON_UNKNOWN_EVENT_STATE],
        "removed": [c.REASON_CAUTION],
    }


@pytest.mark.asyncio
async def test_a_failed_book_read_makes_every_candidate_unavailable(
    monkeypatch,
) -> None:
    _patch_reads(monkeypatch)

    async def broken(markets):
        raise RuntimeError("boom")

    built = await service.build_snapshot(
        _Session(), limit=3, now=NOW, fetch_books=broken
    )
    assert all(row.book_reasons == (c.REASON_BOOK_UNAVAILABLE,) for row in built.rows)
    assert built.as_dict()["executable_count"] == 0


@pytest.mark.asyncio
async def test_unreadable_event_sources_are_unknown_not_none(monkeypatch) -> None:
    _patch_reads(monkeypatch)

    async def boom(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(service, "load_market_event_states", boom)
    monkeypatch.setattr(service.reader, "load_notices", boom)
    session = _Session()
    built = await service.build_snapshot(
        session, limit=3, now=NOW, fetch_books=_fetcher([])
    )
    assert session.rollbacks == 2
    payload = built.as_dict()
    assert payload["notice_feed"]["state"] == ev.NOTICE_FEED_UNREADABLE
    assert any(w.startswith("market_event_unreadable") for w in payload["warnings"])
    for row in built.rows:
        assert row.event_reasons == (c.REASON_UNKNOWN_EVENT_STATE,)
        assert row.events.deposit_withdrawal == ev.DEPOSIT_UNKNOWN


@pytest.mark.parametrize("limit", [0, 31, True, "5"])
def test_limit_is_validated(limit) -> None:
    with pytest.raises(ValueError):
        service.validate_limit(limit)


def test_anchor_is_the_last_closed_minute() -> None:
    assert service.anchor_for(NOW) == ANCHOR
