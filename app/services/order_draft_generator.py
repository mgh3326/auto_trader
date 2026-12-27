"""hk 8546 — fill the order draft box from the latest level plans (D4a).

The newest level-plan batch of a market is read in the v2 shape and written to
the draft box through the draft service only, so this keeps the hk 8543
contract: no order, order proposal, reservation, E1 intent or ledger row.

Decision table (:func:`decide`), one plan row per symbol of the batch:

| plan row | draft |
|---|---|
| ``state=active``, ``side=buy``, ``account_type=live`` | one per live account mode that allows the market (kr, kr_nxt, us: ``kis_live`` and ``toss_live``; upbit: ``upbit_live``). Kind ``add_on`` when the plan's ``inputs.scoring_row_kind`` is ``add_on`` or its ``scoring_board`` is ``sell`` (a held symbol), else ``buy``. ``limit_price`` = ``order_price.lower_bound``; trigger, quantity, session from the plan; target and stop = sell target and stop; ``valid_until`` = plan expiry |
| ``state=active``, ``side=reduce``, live | the same fan-out, kind ``reduce``, side ``sell``; ``limit_price`` = ``sell_target_price``; trigger, stop, quantity from the plan; ``reduce_basis`` = ``held.reason``, else ``held.take_profit.price_basis`` (``swing_resistance`` or ``recent_range_target``; an active reduce row stores no reason); with neither, no draft and ``reduce_basis_unknown`` is reported |
| ``state=active``, ``side=reduce``, **not** live (``account_type`` is not ``live`` or ``mock_only``), in a live batch | held-account override (hk 8583, below): a sell draft per held live account, never one per account that holds nothing |
| ``state=watch``, not live (mock, demo, shadow), expired, or no row | no draft; an open generator draft of that key is withdrawn as ``plan_watch``, ``plan_mock_only``, ``plan_expired`` or ``plan_absent`` (subject to the proof rule below) |

Held-account override (hk 8583): the level-plan producer marks a plan
``account_type=mock`` unless its symbol is on the operator watchlist, yet a reduce
row exists only because a live account holds the symbol (its quantity comes from
the scoring run's holdings snapshot, recorded per account in
``held.quantity.accounts``). So an active, unexpired reduce row of a live batch
(not ``params.account == "kis_mock"``) that is not live itself still makes sell
drafts, one per held account, when every condition holds:

* the account's ``account_ref`` (``<broker>:<digest>``, the form the scoring
  holdings write) names ``kis``, ``toss`` or ``upbit``, which map to ``kis_live``,
  ``toss_live`` and ``upbit_live``, and that mode allows the market; any other ref
  is skipped and reported as ``held_account_unmapped``;
* the account's held quantity is positive.

Quantity = min(plan quantity x the account's share of the held total, the
account's held quantity), rounded down to the market step (whole shares for
equities, 1e-8 for upbit); a zero result makes no draft. ``source_ref`` carries
``"held_account_override": true``. A buy row that is not live still makes no draft,
and a row that is live keeps the fan-out above. When a held account stops holding
the symbol its open draft is withdrawn as ``held_account_absent``.

Keys: ``draft_key`` = ``gen:<market>:<symbol>:<side>:<account_mode>`` and
``group_key`` = ``gen:<market>:<symbol>:<side>``, where side is the draft side.

Versioning: nothing is written while the latest version came from the same
``plan_version``, its kind and reduce basis are unchanged and so are the fields
the plan's execution gives it (session, limit, quantity, trigger, target, stop,
expiry).

Own side (hk 8582): a plan row decides only the drafts of its own side (a
``buy`` row the buy drafts, a ``reduce`` row the sell drafts). A row on the other
side, whatever its state or account type, is no row for a draft: the draft goes
the ``plan_absent`` way, with both protections below.

Unread holdings (hk 8580): a batch that left sell-board symbols out because the
holdings read failed (``params.held``) says nothing about them, so they are not
withdrawn as ``plan_absent``; their open drafts are counted as
``kept_holdings_unread``.

Proof (hk 8581): ``plan_absent`` (no row on the draft's symbol and side) rests on
what the batch does not hold, so the batch must prove its candidate set. A
failed account adds nothing to a run's sell board, so no skipped list names it.

* no ``params.scoring_run_id`` (screener fallback): nothing is withdrawn as
  ``plan_absent``; counted as ``kept_unproven_batch``;
* ``params.holdings_state`` not one of ``ok``, ``confirmed_empty`` or
  ``not_applicable`` (or missing): ``reduce`` and ``add_on`` drafts are not
  withdrawn as ``plan_absent``; counted as ``kept_holdings_unread``;
* otherwise ``plan_absent`` applies, less the skipped symbols above.

The other reasons rest on a row of the draft's own side and are not affected.

Withdrawals are remembered by who made them:

* a draft the generator withdrew (actor ``system:draft_generator``) is saved
  again as a new version when its plan is back, even on the same
  ``plan_version`` (a symbol can leave a batch and return unchanged);
* a draft anybody else withdrew (the operator, dots) is never reopened, whatever
  the plan does next.

A key whose latest version is not ``source='generator'`` is never superseded or
withdrawn. A refused save (or ``reduce_basis_unknown``) is reported for its
symbol and leaves any earlier version of that key as it is.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any, Final, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.level_plans import batch_link
from app.services.level_plans.service import (
    read_batch_v2,
    read_current_v2,
    read_row_kinds,
    read_sell_board_symbols,
)
from app.services.level_plans.vocabulary import (
    CRYPTO_QTY_STEP,
    live_batch_predicate,
)
from app.services.order_drafts import service as draft_service
from app.services.order_drafts.store import StoredVersion
from app.services.order_drafts.vocabulary import (
    ACCOUNT_MARKETS,
    DraftCommand,
    NormalizedDraft,
    OrderDraftRefused,
    normalize,
)

GENERATOR_MARKETS: Final[tuple[str, ...]] = ("kr", "kr_nxt", "us", "upbit")
LIVE_ACCOUNT_MODES: Final[tuple[str, ...]] = ("kis_live", "toss_live", "upbit_live")
SOURCE: Final = "generator"
ACTOR: Final = "system:draft_generator"
WITHDRAW_REASONS: Final[tuple[str, ...]] = (
    "plan_watch",
    "plan_mock_only",
    "plan_absent",
    "plan_expired",
    "held_account_absent",
)

#: The broker part of a scoring-holdings ``account_ref`` and the live account it is.
_BROKER_ACCOUNT_MODES: Final[Mapping[str, str]] = {
    "kis": "kis_live",
    "toss": "toss_live",
    "upbit": "upbit_live",
}
_ACCOUNT_REF: Final = re.compile(r"^(kis|toss|upbit):[0-9a-f]{16}$")
_ZERO: Final = Decimal(0)

#: ``params.holdings_state`` values under which a scoring batch saw all holdings.
_PROVEN_HOLDINGS_STATES: Final[tuple[str, ...]] = (
    "ok",
    "confirmed_empty",
    "not_applicable",
)
#: What a batch's missing rows may prove (see the module docstring).
BatchProof = Literal["proven", "holdings_unproven", "unproven_batch"]

#: One generator run per market at a time, until its transaction ends.
_MARKET_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 8546))")


@dataclass(frozen=True, slots=True)
class Withdrawal:
    draft_key: str
    symbol: str
    reason: str


@dataclass(frozen=True, slots=True)
class Refusal:
    draft_key: str
    symbol: str
    error: str


@dataclass(frozen=True, slots=True)
class Decision:
    saves: tuple[DraftCommand, ...]
    withdrawals: tuple[Withdrawal, ...]
    unchanged: tuple[str, ...]
    #: Keys held by a draft that is not the generator's; left alone.
    foreign: tuple[str, ...]
    #: Keys somebody else withdrew; never reopened.
    kept_withdrawn: tuple[str, ...]
    refused: tuple[Refusal, ...]
    #: Open keys whose absence unread or unproven holdings explain; left alone.
    kept_holdings_unread: tuple[str, ...]
    #: Open keys absent from a batch with no scoring run; left alone.
    kept_unproven_batch: tuple[str, ...]
    #: ``<symbol>:<account_ref>`` of held accounts that map to no live account.
    held_account_unmapped: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Target:
    """One draft a plan row asks for; ``quantity`` is set only by the override."""

    account_mode: str
    quantity: str | None = None
    override: bool = False


def _group_key(market: str, symbol: str, side: str) -> str:
    return f"gen:{market}:{symbol}:{side}"


def _draft_key(market: str, symbol: str, side: str, account_mode: str) -> str:
    return f"{_group_key(market, symbol, side)}:{account_mode}"


def _account_modes(market: str) -> tuple[str, ...]:
    return tuple(m for m in LIVE_ACCOUNT_MODES if market in ACCOUNT_MARKETS[m])


def _draft_side(plan: Mapping[str, Any]) -> str:
    return "sell" if plan["side"] == "reduce" else "buy"


def _blocked_reason(plan: Mapping[str, Any], *, now: datetime) -> str | None:
    """Why this plan row makes no draft, or ``None`` when it does."""
    if plan["state"] != "active":
        return "plan_watch"
    if plan["account_type"] != "live" or plan["mock_only"]:
        return "plan_mock_only"
    expiry = plan["expiry"]
    if expiry is not None and datetime.fromisoformat(expiry) <= now:
        return "plan_expired"
    return None


def _withdraw_reason(plan: Mapping[str, Any] | None, *, now: datetime) -> str:
    """Why a draft goes, given the batch's row of its own side (if any)."""
    if plan is None:
        return "plan_absent"
    return _blocked_reason(plan, now=now) or "plan_absent"


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _expired(plan: Mapping[str, Any], *, now: datetime) -> bool:
    expiry = plan["expiry"]
    return expiry is not None and datetime.fromisoformat(expiry) <= now


def _override_eligible(
    plan: Mapping[str, Any], *, live_batch: bool, now: datetime
) -> bool:
    """An active, unexpired, not-live reduce row of a live batch (hk 8583)."""
    return (
        live_batch
        and plan["state"] == "active"
        and plan["side"] == "reduce"
        and (plan["account_type"] != "live" or bool(plan["mock_only"]))
        and not _expired(plan, now=now)
    )


def _positive(value: Any) -> Decimal | None:
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() and parsed > 0 else None


def _held_targets(
    market: str, plan: Mapping[str, Any]
) -> tuple[list[Target], list[str]]:
    """One target per held live account mode, and the refs that map to none."""
    block = ((plan.get("held") or {}).get("quantity")) or {}
    plan_quantity = _positive(plan.get("quantity"))
    held: list[tuple[str, Decimal]] = []
    for entry in block.get("accounts") or ():
        quantity = _positive((entry or {}).get("quantity"))
        ref = (entry or {}).get("account_ref")
        if quantity is not None and isinstance(ref, str):
            held.append((ref, quantity))
    if plan_quantity is None or not held:
        return [], []
    total = sum((quantity for _, quantity in held), _ZERO)
    by_mode: dict[str, Decimal] = {}
    unmapped: list[str] = []
    for ref, held_quantity in held:
        match = _ACCOUNT_REF.match(ref)
        mode = _BROKER_ACCOUNT_MODES[match.group(1)] if match else None
        if mode is None or mode not in _account_modes(market):
            unmapped.append(ref)
            continue
        share = min(plan_quantity * held_quantity / total, held_quantity)
        if market == "upbit":
            share = share.quantize(CRYPTO_QTY_STEP, rounding=ROUND_FLOOR)
        else:
            share = share.to_integral_value(rounding=ROUND_FLOOR)
        by_mode[mode] = by_mode.get(mode, _ZERO) + share
    targets = [
        Target(mode, _plain(quantity), override=True)
        for mode, quantity in by_mode.items()
        if quantity > 0
    ]
    return targets, unmapped


def _targets(
    market: str, plan: Mapping[str, Any], *, live_batch: bool, now: datetime
) -> tuple[list[Target], list[str]]:
    if _blocked_reason(plan, now=now) is None:
        return [Target(mode) for mode in _account_modes(market)], []
    if _override_eligible(plan, live_batch=live_batch, now=now):
        return _held_targets(market, plan)
    return [], []


def _batch_proof(params: Mapping[str, Any]) -> BatchProof:
    if not params.get("scoring_run_id"):
        return "unproven_batch"
    if params.get("holdings_state") not in _PROVEN_HOLDINGS_STATES:
        return "holdings_unproven"
    return "proven"


def _command(
    market: str,
    plan: Mapping[str, Any],
    account_mode: str,
    *,
    row_kind: str | None,
    quantity: str | None = None,
    override: bool = False,
) -> DraftCommand:
    symbol = plan["symbol"]
    side = _draft_side(plan)
    common: dict[str, Any] = {
        "draft_key": _draft_key(market, symbol, side, account_mode),
        "group_key": _group_key(market, symbol, side),
        "account_mode": account_mode,
        "market": market,
        "symbol": symbol,
        "session": plan["session"],
        "side": side,
        "trigger": plan["trigger"],
        "quantity": quantity if quantity is not None else plan["quantity"],
        "stop_price": plan["stop_price"],
        "valid_until": plan["expiry"],
        "source": SOURCE,
        "source_ref": {
            "scoring_run_id": plan["scoring_run_id"],
            "batch_id": plan["batch_id"],
            "plan_id": plan["plan_id"],
            "plan_version": plan["plan_version"],
            "rule_version": plan["rule_version"],
            **({"held_account_override": True} if override else {}),
        },
        "created_by": ACTOR,
    }
    if side == "sell":
        held = plan.get("held") or {}
        basis = held.get("reason") or (held.get("take_profit") or {}).get("price_basis")
        return DraftCommand(
            kind="reduce",
            limit_price=plan["sell_target_price"],
            reduce_basis=basis,
            **common,
        )
    add_on = row_kind == "add_on" or plan.get("scoring_board") == "sell"
    return DraftCommand(
        kind="add_on" if add_on else "buy",
        limit_price=(plan.get("order_price") or {}).get("lower_bound"),
        target_price=plan["sell_target_price"],
        **common,
    )


def _same_execution(latest: StoredVersion, new: NormalizedDraft) -> bool:
    def number(value: str | None) -> Decimal | None:
        return None if value is None else Decimal(value)

    return (
        latest.kind == new.kind
        and latest.reduce_basis == new.reduce_basis
        and latest.session == new.session
        and number(latest.limit_price) == new.limit_price
        and number(latest.quantity) == new.quantity
        and latest.trigger == new.trigger
        and number(latest.target_price) == new.target_price
        and number(latest.stop_price) == new.stop_price
        and datetime.fromisoformat(latest.valid_until) == new.valid_until
    )


def _withdrawn_by_generator(draft: StoredVersion) -> bool:
    return any(e.kind == "withdrawn" and e.actor == ACTOR for e in draft.events)


def _withdrawn_by_other(draft: StoredVersion) -> bool:
    return any(e.kind == "withdrawn" and e.actor != ACTOR for e in draft.events)


def _candidate_keys(
    market: str,
    plans: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    live_batch: bool = True,
) -> set[str]:
    return {
        _draft_key(market, plan["symbol"], _draft_side(plan), target.account_mode)
        for plan in plans
        for target in _targets(market, plan, live_batch=live_batch, now=now)[0]
    }


def decide(
    market: str,
    plans: Sequence[Mapping[str, Any]],
    row_kinds: Mapping[int, str],
    drafts: Sequence[StoredVersion],
    *,
    now: datetime,
    proof: BatchProof,
    skipped: frozenset[str] = frozenset(),
    live_batch: bool = True,
) -> Decision:
    """Pure rule: what to save and withdraw for one market (table above).

    ``plans`` are the v2 rows of the market's latest batch, ``row_kinds`` maps a
    plan id to its ``inputs.scoring_row_kind``, ``drafts`` is the latest version
    of every stored draft of the market, ``proof`` says what the batch's missing
    rows may prove, ``skipped`` names the symbols it left out because
    holdings were unread and ``live_batch`` is false for a mock-account batch
    (which never makes held-account override drafts).
    """
    latest = {draft.draft_key: draft for draft in drafts}
    by_side = {(plan["symbol"], _draft_side(plan)): plan for plan in plans}
    saves: list[DraftCommand] = []
    unchanged: list[str] = []
    foreign: list[str] = []
    kept_withdrawn: list[str] = []
    refused: list[Refusal] = []
    unmapped: list[str] = []

    for plan in sorted(plans, key=lambda row: row["symbol"]):
        targets, plan_unmapped = _targets(market, plan, live_batch=live_batch, now=now)
        unmapped.extend(f"{plan['symbol']}:{ref}" for ref in plan_unmapped)
        for target in targets:
            command = _command(
                market,
                plan,
                target.account_mode,
                row_kind=row_kinds.get(plan["plan_id"]),
                quantity=target.quantity,
                override=target.override,
            )
            existing = latest.get(command.draft_key)
            if existing is not None and existing.source != SOURCE:
                if existing.source == "operator":
                    refused.append(
                        Refusal(command.draft_key, command.symbol, "operator_owned")
                    )
                else:
                    foreign.append(command.draft_key)
                continue
            if existing is not None and _withdrawn_by_other(existing):
                kept_withdrawn.append(command.draft_key)
                continue
            if command.kind == "reduce" and not command.reduce_basis:
                refused.append(
                    Refusal(command.draft_key, plan["symbol"], "reduce_basis_unknown")
                )
                continue
            try:
                new = normalize(command, now=now)
            except OrderDraftRefused as exc:
                refused.append(Refusal(command.draft_key, plan["symbol"], exc.code))
                continue
            if (
                existing is not None
                and not _withdrawn_by_generator(existing)
                and (existing.source_ref or {}).get("plan_version")
                == plan["plan_version"]
                and _same_execution(existing, new)
            ):
                unchanged.append(command.draft_key)
                continue
            saves.append(command)

    wanted = _candidate_keys(market, plans, now=now, live_batch=live_batch)
    withdrawals: list[Withdrawal] = []
    kept_holdings_unread: list[str] = []
    kept_unproven_batch: list[str] = []
    for draft in drafts:
        if not (
            draft.source == SOURCE
            and draft.open
            and draft.market == market
            and draft.draft_key not in wanted
            and draft.draft_key
            == _draft_key(market, draft.symbol, draft.side, draft.account_mode)
        ):
            continue
        plan = by_side.get((draft.symbol, draft.side))
        if plan is None and draft.symbol in skipped:
            kept_holdings_unread.append(draft.draft_key)
            continue
        reason = _withdraw_reason(plan, now=now)
        if plan is not None and _override_eligible(
            plan, live_batch=live_batch, now=now
        ):
            reason = "held_account_absent"
        if reason == "plan_absent":
            if proof == "unproven_batch":
                kept_unproven_batch.append(draft.draft_key)
                continue
            if proof == "holdings_unproven" and draft.kind in ("reduce", "add_on"):
                kept_holdings_unread.append(draft.draft_key)
                continue
        withdrawals.append(Withdrawal(draft.draft_key, draft.symbol, reason))
    return Decision(
        saves=tuple(saves),
        withdrawals=tuple(withdrawals),
        unchanged=tuple(unchanged),
        foreign=tuple(foreign),
        kept_withdrawn=tuple(kept_withdrawn),
        refused=tuple(refused),
        kept_holdings_unread=tuple(kept_holdings_unread),
        kept_unproven_batch=tuple(kept_unproven_batch),
        held_account_unmapped=tuple(unmapped),
    )


async def _skipped_symbols(
    db: AsyncSession, params: Mapping[str, Any]
) -> frozenset[str]:
    """Symbols the batch says it left out because holdings were unread."""
    block = params.get("held") or {}
    listed = block.get("skipped_symbols")
    if listed is not None:
        return frozenset(listed)
    if not block.get("skipped_reason"):
        return frozenset()
    return await read_sell_board_symbols(db, params["scoring_run_id"])


def _save_line(command: DraftCommand) -> dict[str, Any]:
    return {
        "draft_key": command.draft_key,
        "symbol": command.symbol,
        "kind": command.kind,
        "account_mode": command.account_mode,
        "limit_price": command.limit_price,
        "quantity": command.quantity,
        "valid_until": command.valid_until,
        "plan_version": (command.source_ref or {}).get("plan_version"),
    }


async def _read_drafts(
    db: AsyncSession, market: str, *, now: datetime
) -> list[StoredVersion]:
    groups = await draft_service.list_drafts(db, market=market, now=now)
    return [draft for group in groups for draft in group.drafts]


class BatchLinkRefused(Exception):
    """hk 9129: the batch is not a verified scoring batch; nothing is written."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def _verify_batch(
    db: AsyncSession, batch_id: int, market: str, run_id: str | None
) -> str | None:
    """The batch/run link of :mod:`app.services.level_plans.batch_link`."""
    return await batch_link.verify(
        db, batch_id, plan_market=market, expected_run_id=run_id
    )


#: The newest scored live batch of a market, in the order the current-batch
#: reader uses (``observed_at DESC, id DESC``).
_NEWEST_SCORED = text(
    f"""
    SELECT id FROM public.level_plan_batches
     WHERE market = :market AND {live_batch_predicate()}
       AND NULLIF(params ->> 'scoring_run_id', '') IS NOT NULL
     ORDER BY observed_at DESC, id DESC
     LIMIT 1
    """
)


async def _newest_scored_batch(db: AsyncSession, market: str) -> int | None:
    """hk 9129: the only batch drafts may come from, read under the market lock."""
    value = (await db.execute(_NEWEST_SCORED, {"market": market})).scalar()
    return None if value is None else int(value)


async def generate_market(
    db: AsyncSession,
    market: str,
    *,
    now: datetime,
    commit: bool,
    batch_id: int | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Plan (and with ``commit`` apply) one market. The caller owns the transaction.

    hk 9129: with ``batch_id`` that stored batch is read (never "the newest"),
    without it the newest live batch. Either way, under the market lock and in
    this transaction, the batch must name its scoring run in ``params``, on every
    plan row, and as a stored run of the mapped scoring market (and be that
    ``run_id`` when one is given), and it must be the market's newest scored
    live batch by ``(observed_at, id)``. Otherwise
    :class:`BatchLinkRefused` is raised before any save or withdrawal.
    """
    if market not in GENERATOR_MARKETS:
        raise ValueError(f"unknown generator market {market!r}")
    if commit:
        await db.execute(
            _MARKET_LOCK, {"key": f"review.order_drafts:generator:{market}"}
        )
    if batch_id is not None:
        batch = await read_batch_v2(db, batch_id)
        if batch is None or batch.get("market", market) != market:
            raise BatchLinkRefused(
                "batch_not_found" if batch is None else "batch_market_mismatch"
            )
    else:
        batch = await read_current_v2(db, market)
    if batch is None:
        # No batch at all says nothing about any symbol: nothing is withdrawn.
        return {"batch_id": None, "reason": "no_batch"}
    error = await _verify_batch(db, batch["batch_id"], market, run_id)
    if error is not None:
        raise BatchLinkRefused(error)
    # A batch that a newer scored batch supersedes (by observation, then id) is
    # never processed, whether or not that newer batch already wrote drafts.
    if await _newest_scored_batch(db, market) != batch["batch_id"]:
        raise BatchLinkRefused("batch_superseded")
    drafts = await _read_drafts(db, market, now=now)
    plans = batch["plans"]
    row_kinds = await read_row_kinds(db, batch["batch_id"])
    skipped = await _skipped_symbols(db, batch["params"])
    live_batch = (batch["params"] or {}).get("account") != "kis_mock"
    if commit:
        # Hold every key this run may write, then read again, so a withdrawal or
        # a save made by somebody else meanwhile is seen before we write.
        keys = _candidate_keys(market, plans, now=now, live_batch=live_batch)
        keys.update(draft.draft_key for draft in drafts if draft.source == SOURCE)
        for key in sorted(keys):
            await draft_service.lock_draft_key(db, key)
        drafts = await _read_drafts(db, market, now=now)
    decision = decide(
        market,
        plans,
        row_kinds,
        drafts,
        now=now,
        proof=_batch_proof(batch["params"]),
        skipped=skipped,
        live_batch=live_batch,
    )

    saves: list[DraftCommand] = list(decision.saves)
    withdrawals: list[Withdrawal] = list(decision.withdrawals)
    refused: list[Refusal] = list(decision.refused)
    if commit:
        saves, withdrawals = [], []
        for command in decision.saves:
            try:
                await draft_service.save_draft(db, command, now=now)
            except OrderDraftRefused as exc:
                refused.append(Refusal(command.draft_key, command.symbol, exc.code))
            else:
                saves.append(command)
        for item in decision.withdrawals:
            try:
                await draft_service.withdraw_draft(
                    db, item.draft_key, actor=ACTOR, reason=item.reason, now=now
                )
            except OrderDraftRefused as exc:
                refused.append(Refusal(item.draft_key, item.symbol, exc.code))
            else:
                withdrawals.append(item)

    return {
        "batch_id": batch["batch_id"],
        "saves": [_save_line(command) for command in saves],
        "withdrawals": [
            {"draft_key": w.draft_key, "symbol": w.symbol, "reason": w.reason}
            for w in withdrawals
        ],
        "refused": [
            {"symbol": r.symbol, "draft_key": r.draft_key, "error": r.error}
            for r in refused
        ],
        "foreign": list(decision.foreign),
        "kept_withdrawn": list(decision.kept_withdrawn),
        "unchanged": len(decision.unchanged),
        "kept_holdings_unread": len(decision.kept_holdings_unread),
        "kept_unproven_batch": len(decision.kept_unproven_batch),
        "held_account_unmapped": len(decision.held_account_unmapped),
        "held_account_unmapped_accounts": list(decision.held_account_unmapped),
    }


async def generate(
    session_factory: Callable[[], Any],
    markets: Sequence[str],
    *,
    commit: bool,
    now: datetime | None = None,
    batches: Mapping[str, int] | None = None,
    runs: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run each market in its own transaction; one failure leaves the others.

    ``batches`` and ``runs`` (hk 9129) pin each market to the batch a plan build
    just committed and the scoring run it came from. When ``batches`` is given a
    market it does not name is refused (``batch_not_pinned``) rather than read
    from "the newest batch".
    """
    now = now or datetime.now(UTC)
    reports: dict[str, Any] = {}
    failures: dict[str, str] = {}
    for market in markets:
        batch_id = None if batches is None else batches.get(market)
        run_id = None if runs is None else runs.get(market)
        if batches is not None and batch_id is None:
            failures[market] = "batch_link:batch_not_pinned"
            continue
        try:
            async with session_factory() as db, db.begin():
                if not commit:
                    await db.execute(text("SET TRANSACTION READ ONLY"))
                result = await generate_market(
                    db,
                    market,
                    now=now,
                    commit=commit,
                    batch_id=batch_id,
                    run_id=run_id,
                )
        except BatchLinkRefused as exc:
            failures[market] = f"batch_link:{exc.code}"
        except Exception as exc:  # noqa: BLE001 - class name only, never hidden
            failures[market] = type(exc).__name__
        else:
            # Only after the commit: a rolled-back market reports no writes.
            reports[market] = result
    return {
        "mode": "commit" if commit else "dry_run",
        "markets": reports,
        "failures": failures,
    }


__all__ = [
    "ACTOR",
    "GENERATOR_MARKETS",
    "BatchLinkRefused",
    "LIVE_ACCOUNT_MODES",
    "SOURCE",
    "WITHDRAW_REASONS",
    "Decision",
    "Refusal",
    "Withdrawal",
    "decide",
    "generate",
    "generate_market",
]
