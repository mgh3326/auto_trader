"""hk 8543 — draft save/withdraw/list rules against an in-memory store.

The real SQL is exercised by the CI database test; this file drives the service
with the same view builder so version assignment, superseded/withdrawn events
and the open rule are pinned without a database.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.services.order_drafts import service, store
from app.services.order_drafts.vocabulary import DraftCommand, OrderDraftRefused

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
LATER = NOW + timedelta(days=7)


def command(**overrides) -> DraftCommand:
    base = {
        "draft_key": "draft-0001",
        "kind": "buy",
        "account_mode": "kis_live",
        "market": "kr",
        "symbol": "005930",
        "session": "krx_regular",
        "side": "buy",
        "valid_until": LATER,
        "created_by": "dots",
        "limit_price": "70000",
        "quantity": "10",
    }
    return DraftCommand(**{**base, **overrides})


class FakeStore:
    """The same row shape the SQL returns, without PostgreSQL."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, int], dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.locked: list[str] = []
        self._tick = 0

    def _time(self) -> datetime:
        self._tick += 1
        return NOW + timedelta(seconds=self._tick)

    async def lock_key(self, db: Any, draft_key: str) -> None:
        self.locked.append(draft_key)

    async def latest_version(self, db: Any, draft_key: str) -> int | None:
        versions = [v for (k, v) in self.rows if k == draft_key]
        return max(versions) if versions else None

    async def insert_draft(self, db: Any, draft: Any, *, version: int) -> None:
        self.rows[(draft.draft_key, version)] = {
            "draft_key": draft.draft_key,
            "version": version,
            "kind": draft.kind,
            "account_mode": draft.account_mode,
            "market": draft.market,
            "symbol": draft.symbol,
            "session": draft.session,
            "side": draft.side,
            "trigger": draft.trigger,
            "limit_price": draft.limit_price,
            "quantity": draft.quantity,
            "max_notional": draft.max_notional,
            "currency": draft.currency,
            "target_price": draft.target_price,
            "stop_price": draft.stop_price,
            "reduce_basis": draft.reduce_basis,
            "quote_price": draft.quote_price,
            "quote_observed_at": draft.quote_observed_at,
            "valid_until": draft.valid_until,
            "group_key": draft.group_key,
            "source": draft.source,
            "source_ref": draft.source_ref,
            "note": draft.note,
            "created_by": draft.created_by,
            "created_at": self._time(),
        }

    async def insert_event(
        self,
        db: Any,
        *,
        draft_key: str,
        version: int,
        kind: str,
        actor: str,
        reason: str | None,
    ) -> None:
        self.events.append(
            {
                "draft_key": draft_key,
                "version": version,
                "kind": kind,
                "actor": actor,
                "reason": reason,
                "created_at": self._time(),
            }
        )

    def _events(self, draft_key: str, version: int | None = None):
        return [
            store.StoredEvent(
                kind=e["kind"],
                actor=e["actor"],
                reason=e["reason"],
                created_at=e["created_at"].isoformat(),
            )
            for e in self.events
            if e["draft_key"] == draft_key
            and (version is None or e["version"] == version)
        ]

    async def read_version(self, db, draft_key, version, *, now):
        row = self.rows.get((draft_key, version))
        if row is None:
            return None
        return store.version_view(row, events=self._events(draft_key, version), now=now)

    async def read_latest(self, db, draft_key, *, now):
        latest = await self.latest_version(db, draft_key)
        if latest is None:
            return None
        return await self.read_version(db, draft_key, latest, now=now)

    async def read_all(self, db, draft_key, *, now):
        versions = sorted(v for (k, v) in self.rows if k == draft_key)
        if not versions:
            return None
        return [
            await self.read_version(db, draft_key, version, now=now)
            for version in versions
        ]

    async def list_latest(self, db, *, market, account_mode, group_key, now):
        latest: dict[str, dict[str, Any]] = {}
        for (key, _), row in sorted(self.rows.items()):
            latest[key] = row
        groups: dict[str, list[Any]] = {}
        for key in sorted(latest):
            row = latest[key]
            if market is not None and row["market"] != market:
                continue
            if account_mode is not None and row["account_mode"] != account_mode:
                continue
            if group_key is not None and row["group_key"] != group_key:
                continue
            draft = store.version_view(
                row, events=self._events(key, row["version"]), now=now
            )
            groups.setdefault(row["group_key"], []).append(draft)
        return [
            store.DraftGroup(group_key=key, drafts=tuple(drafts))
            for key, drafts in sorted(groups.items())
        ]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake_store = FakeStore()
    for name in (
        "lock_key",
        "latest_version",
        "insert_draft",
        "insert_event",
        "read_version",
        "read_latest",
        "read_all",
        "list_latest",
    ):
        monkeypatch.setattr(store, name, getattr(fake_store, name))
    return fake_store


@pytest.mark.asyncio
async def test_save_starts_at_version_one(fake: FakeStore) -> None:
    stored = await service.save_draft(None, command(), now=NOW)

    assert stored.version == 1
    assert stored.open is True
    assert stored.events == ()
    assert stored.limit_price == "70000"
    assert stored.quantity == "10"
    assert fake.locked == ["draft-0001"]


@pytest.mark.asyncio
async def test_save_again_supersedes_the_previous_version(fake: FakeStore) -> None:
    first = await service.save_draft(None, command(), now=NOW)
    second = await service.save_draft(None, command(quantity="20"), now=NOW)

    assert (first.version, second.version) == (1, 2)
    assert second.quantity == "20"
    assert second.events == ()

    history = await service.get_draft(None, "draft-0001", now=NOW)
    assert history is not None
    assert [version.version for version in history] == [1, 2]
    assert [(e.kind, e.reason) for e in history[0].events] == [
        ("superseded", "superseded_by_version_2")
    ]
    assert history[0].open is False
    assert history[1].open is True


@pytest.mark.asyncio
async def test_withdraw_closes_the_latest_version(fake: FakeStore) -> None:
    await service.save_draft(None, command(), now=NOW)

    withdrawn = await service.withdraw_draft(
        None, "draft-0001", actor="operator:robin", reason="picked another", now=NOW
    )

    assert withdrawn.open is False
    assert [(e.kind, e.actor) for e in withdrawn.events] == [
        ("withdrawn", "operator:robin")
    ]
    groups = await service.list_drafts(None, open_only=True, now=NOW)
    assert groups == []


@pytest.mark.asyncio
async def test_withdraw_refuses_missing_and_closed_drafts(fake: FakeStore) -> None:
    with pytest.raises(OrderDraftRefused) as exc:
        await service.withdraw_draft(None, "draft-0001", actor="dots", now=NOW)
    assert exc.value.code == "draft_not_found"

    await service.save_draft(None, command(), now=NOW)
    await service.withdraw_draft(None, "draft-0001", actor="dots", now=NOW)
    with pytest.raises(OrderDraftRefused) as exc:
        await service.withdraw_draft(None, "draft-0001", actor="dots", now=NOW)
    assert exc.value.code == "draft_not_open"


@pytest.mark.asyncio
async def test_withdraw_refuses_an_expired_draft(fake: FakeStore) -> None:
    await service.save_draft(None, command(), now=NOW)

    with pytest.raises(OrderDraftRefused) as exc:
        await service.withdraw_draft(
            None, "draft-0001", actor="dots", now=LATER + timedelta(seconds=1)
        )
    assert exc.value.code == "draft_not_open"


@pytest.mark.asyncio
async def test_withdraw_rejects_a_bad_actor(fake: FakeStore) -> None:
    await service.save_draft(None, command(), now=NOW)

    with pytest.raises(OrderDraftRefused) as exc:
        await service.withdraw_draft(None, "draft-0001", actor="  ", now=NOW)
    assert exc.value.code == "invalid_actor"


@pytest.mark.asyncio
async def test_a_past_valid_until_is_refused(fake: FakeStore) -> None:
    with pytest.raises(OrderDraftRefused) as exc:
        await service.save_draft(
            None, command(valid_until=NOW - timedelta(seconds=1)), now=NOW
        )
    assert exc.value.code == "valid_until_past"
    assert fake.rows == {}


@pytest.mark.asyncio
async def test_expired_drafts_are_not_open(fake: FakeStore) -> None:
    await service.save_draft(None, command(), now=NOW)

    groups = await service.list_drafts(None, open_only=True, now=LATER)
    assert groups == []
    all_groups = await service.list_drafts(None, open_only=False, now=LATER)
    assert len(all_groups) == 1
    assert all_groups[0].drafts[0].open is False


@pytest.mark.asyncio
async def test_list_groups_alternatives_by_group_key(fake: FakeStore) -> None:
    await service.save_draft(
        None,
        command(draft_key="kis-new", group_key="samsung-1"),
        now=NOW,
    )
    await service.save_draft(
        None,
        command(
            draft_key="toss-add",
            kind="add_on",
            account_mode="toss_live",
            group_key="samsung-1",
        ),
        now=NOW,
    )
    await service.save_draft(
        None,
        command(draft_key="other", market="us", symbol="AAPL", session="us_regular"),
        now=NOW,
    )

    groups = await service.list_drafts(None, now=NOW)

    assert [group.group_key for group in groups] == ["other", "samsung-1"]
    alternatives = groups[1].drafts
    assert [draft.draft_key for draft in alternatives] == ["kis-new", "toss-add"]


@pytest.mark.asyncio
async def test_list_filters_by_market_account_and_group(fake: FakeStore) -> None:
    await service.save_draft(None, command(), now=NOW)
    await service.save_draft(
        None,
        command(
            draft_key="us-1",
            market="us",
            symbol="AAPL",
            session="us_regular",
            account_mode="toss_live",
            currency=None,
        ),
        now=NOW,
    )

    assert [
        draft.draft_key
        for group in await service.list_drafts(None, market="us", now=NOW)
        for draft in group.drafts
    ] == ["us-1"]
    assert [
        draft.draft_key
        for group in await service.list_drafts(None, account_mode="kis_live", now=NOW)
        for draft in group.drafts
    ] == ["draft-0001"]
    assert await service.list_drafts(None, group_key="missing", now=NOW) == []


@pytest.mark.asyncio
async def test_list_rejects_unknown_filters(fake: FakeStore) -> None:
    with pytest.raises(OrderDraftRefused) as exc:
        await service.list_drafts(None, market="jp", now=NOW)
    assert exc.value.code == "invalid_market"
    with pytest.raises(OrderDraftRefused) as exc:
        await service.list_drafts(None, account_mode="binance_spot", now=NOW)
    assert exc.value.code == "invalid_account_mode"


@pytest.mark.asyncio
async def test_get_draft_returns_none_for_an_unknown_key(fake: FakeStore) -> None:
    assert await service.get_draft(None, "draft-0001", now=NOW) is None
    with pytest.raises(OrderDraftRefused) as exc:
        await service.get_draft(None, "bad key", now=NOW)
    assert exc.value.code == "invalid_draft_key"


@pytest.mark.asyncio
async def test_versions_of_a_new_key_start_at_one_after_another_key(
    fake: FakeStore,
) -> None:
    await service.save_draft(None, command(draft_key="a"), now=NOW)
    await service.save_draft(None, command(draft_key="a"), now=NOW)
    other = await service.save_draft(None, command(draft_key="b"), now=NOW)

    assert other.version == 1


def test_exact_decimal_strings_are_preserved() -> None:
    draft = store.version_view(
        {
            "draft_key": "d",
            "version": 1,
            "kind": "buy",
            "account_mode": "upbit_live",
            "market": "upbit",
            "symbol": "KRW-BTC",
            "session": "crypto_24h",
            "side": "buy",
            "trigger": None,
            "limit_price": Decimal("0.000000000001"),
            "quantity": Decimal("0.000000000000000001"),
            "max_notional": None,
            "currency": "KRW",
            "target_price": None,
            "stop_price": None,
            "reduce_basis": None,
            "quote_price": Decimal("1.10"),
            "quote_observed_at": NOW,
            "valid_until": LATER,
            "group_key": "d",
            "source": "generator",
            "source_ref": None,
            "note": None,
            "created_by": "generator",
            "created_at": NOW,
        },
        events=(),
        now=NOW,
    )

    assert draft.limit_price == "0.000000000001"
    assert draft.quantity == "0.000000000000000001"
    assert draft.quote_price == "1.10"


# --- skip (hk 8577) ------------------------------------------------------


async def _skip(key: str = "draft-0001", **overrides: Any):
    arguments: dict[str, Any] = {
        "version": 1,
        "actor": "operator:robin",
        "reason": "waiting for earnings",
        "now": NOW,
    }
    return await service.skip_draft(None, key, **{**arguments, **overrides})


@pytest.mark.asyncio
async def test_skip_writes_a_skipped_event_and_closes_the_version(
    fake: FakeStore,
) -> None:
    await service.save_draft(None, command(), now=NOW)

    skipped = await _skip()

    assert skipped.version == 1
    assert skipped.open is False
    assert [(e.kind, e.actor, e.reason) for e in skipped.events] == [
        ("skipped", "operator:robin", "waiting for earnings")
    ]
    assert fake.locked == ["draft-0001", "draft-0001"]
    assert await service.list_drafts(None, open_only=True, now=NOW) == []
    for call in (
        _skip(),
        service.withdraw_draft(None, "draft-0001", actor="x", now=NOW),
    ):
        with pytest.raises(OrderDraftRefused) as exc:
            await call
        assert exc.value.code == "draft_not_open"


@pytest.mark.asyncio
async def test_a_new_version_is_open_after_a_skip(fake: FakeStore) -> None:
    await service.save_draft(None, command(), now=NOW)
    await _skip()
    second = await service.save_draft(None, command(quantity="11"), now=NOW)
    assert (second.version, second.open) == (2, True)


@pytest.mark.parametrize(
    ("key", "overrides", "code", "field"),
    [
        ("bad key", {}, "invalid_draft_key", "draft_key"),
        ("draft-0001", {"actor": " "}, "invalid_actor", "actor"),
        ("draft-0001", {"actor": "a" * 129}, "invalid_actor", "actor"),
        ("draft-0001", {"reason": " "}, "invalid_note", "reason"),
        ("draft-0001", {"reason": None}, "invalid_note", "reason"),
        ("draft-0001", {"reason": "a" * 4001}, "invalid_note", "reason"),
        ("draft-0001", {"version": 0}, "draft_not_found", "version"),
        ("draft-0001", {"version": True}, "draft_not_found", "version"),
        ("draft-0001", {"version": 3}, "draft_not_found", "version"),
        ("missing", {"version": 1}, "draft_not_found", "draft_key"),
        # Version 1 was superseded: the operator did not see version 2.
        ("draft-0001", {"version": 1}, "draft_not_open", "version"),
    ],
)
@pytest.mark.asyncio
async def test_skip_refusals_write_nothing(
    fake: FakeStore, key: str, overrides: dict, code: str, field: str
) -> None:
    await service.save_draft(None, command(), now=NOW)
    await service.save_draft(None, command(quantity="11"), now=NOW)
    before = list(fake.events)

    with pytest.raises(OrderDraftRefused) as exc:
        await _skip(key, **{"version": 2, **overrides})

    assert (exc.value.code, exc.value.field) == (code, field)
    assert fake.events == before


@pytest.mark.asyncio
async def test_an_expired_draft_cannot_be_skipped(fake: FakeStore) -> None:
    await service.save_draft(None, command(), now=NOW)
    with pytest.raises(OrderDraftRefused) as exc:
        await _skip(now=LATER)
    assert exc.value.code == "draft_not_open"
