"""hk 8214 — the wire form of "issue the E1 v3 intents of one level plan version".

``POST /execution-intents/level-plans/{plan_id}/versions/{version}/intents`` (the
loopback route in ``app/routers/execution_intent_gateway.py``) runs the hk 8004/8063
issuer for one stored plan version and answers with the intent id of every leg. This
module is the part of that endpoint that is not HTTP: the closed request body, the
version check, the call into :func:`issue_level_plan_intents` and the answer.

* **One intent per leg.** A buy row has one (``leg`` null). A reduce row has up to
  two (``target`` and ``stop``), each its own intent, as the issuer builds them.
* **Idempotent.** The intent id is a function of (market, symbol, plan version, KST
  issue day, leg). Issuing the same version again the same day returns the stored
  intent (``status: existing``) with the same id and journal key; it cannot mint a
  second order. A superseded version (a newer version of the symbol exists) is
  ``refused / plan_version_stale`` and stores nothing.
* **Expiry is the session close.** An intent expires at the earlier of the plan's
  own ``valid_until`` and the close of the KRX regular session of the issue day (KST),
  which is never more than 24 hours out, so the E1 insert trigger is untouched. A
  plan is valid for several sessions; its intent is not. While the plan stays
  active the caller asks again on the next session day and gets a new intent (a new
  id, that day's close). A holiday or an already closed session is
  ``refused / session_closed`` or ``calendar_unknown``: nothing is issued. A live
  ``kr_nxt`` buy row (hk 8459) expires at the end of its own NXT session (08:50 or
  20:00 KST) on that day instead, and is refused with closed codes
  (``kis_live_nxt_disabled``, ``pilot_killed``, ``pilot_envelope_refused``,
  ``pilot_order_terms_refused``) when no path could send it.
* **The account is the server's.** The body cannot name one. The account is chosen
  from the stored plan row: a row whose ``account_type`` is ``live`` is issued for
  ``kis_live`` (hk 8352, when the route carries live dependencies) or, when its
  market is ``us`` and the route carries the Toss dependencies, for ``toss_live``
  (hk 8354); every other row for ``kis_mock`` exactly as before. The reference is
  derived from the configured account of that kind, and an unconfigured account is
  ``refused / account_unassigned``. The ``kis_live`` path is the hk 8274 issuer
  unchanged: it issues only for a strategy the registry shows ``live`` for ``kr``,
  funds from the live account's orderable cash, never cancels a live order, and
  refuses with the same closed codes. The ``toss_live`` path is that issuer's US
  shape: registry market ``us``, the broker's cash in whole USD cents, the XNYS
  regular session as the expiry bound, whole shares, and settlement only on
  terminal Toss order detail that still equals the execution ledger.

The mock reduce path can read broker holdings to resolve omitted quantities.
The route places no orders and delegates cancellation of its own working order
to the gateway.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.execution_intent_gateway.binance_demo_issuer import (
    PLAN_MARKET as BINANCE_PLAN_MARKET,
)
from app.services.execution_intent_gateway.binance_demo_issuer import (
    BinanceDemoIssueReads,
    BinanceIntentWriter,
    BinanceIssueRefused,
    BinanceIssueRequest,
    BinancePlanSource,
    issue_binance_intent,
)
from app.services.execution_intent_gateway.decisions import upbit_cap_detail
from app.services.execution_intent_gateway.level_plan_funding import (
    AccountLock,
    Funding,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    ALPACA_PAPER_ACCOUNT,
    LIVE_ACCOUNT,
    REDUCE_SIDE,
    TOSS_LIVE_ACCOUNT,
    UPBIT_LIVE_ACCOUNT,
    BatchEntry,
    CancelSender,
    EvidenceReader,
    IntentWriter,
    IssueRequest,
    LevelPlanRefused,
    LiveFacts,
    PlanSource,
    ReduceQuantityReader,
    TossFacts,
    issue_level_plan_intents,
    krx_session_close,
    krx_session_open,
    strategy_for_account,
    submit_key,
)
from app.services.level_plans import trigger_rules

#: The confirm header of this endpoint must equal this text. Issuing authorizes an
#: order (and may send a cancel), so it needs the same per-call confirmation as a
#: child request, bound to the one version it is for.
CONFIRM_PREFIX: Final = "lp"

#: The plan market whose live rows the Toss issuer acts on.
TOSS_MARKET: Final = "us"


def confirm_text(plan_id: int, version: int) -> str:
    return f"{CONFIRM_PREFIX}:{plan_id}:{version}"


class QuoteBody(BaseModel):
    """One book quote, as the consumer saw it (the trigger rule re-checks it)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session: str = Field(min_length=1, max_length=32)
    venue: str = Field(min_length=1, max_length=32)
    observed_at: datetime | None = None
    best_bid: Decimal | None = None
    best_ask: Decimal | None = None
    bid_depth: Decimal | None = None

    @field_validator("best_bid", "best_ask", "bid_depth")
    @classmethod
    def _finite(cls, value: Decimal | None) -> Decimal | None:
        if value is not None and not value.is_finite():
            raise ValueError("not finite")
        return value

    def to_quote(self) -> trigger_rules.Quote:
        return trigger_rules.Quote(
            session=self.session,
            venue=self.venue,
            observed_at=self.observed_at,
            best_bid=self.best_bid,
            best_ask=self.best_ask,
            bid_depth=self.bid_depth,
        )


class LegBody(BaseModel):
    """One price leg of a reduce row."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    leg: str
    #: The broker-proven sellable quantity for this leg.
    sellable: int | None = Field(default=None, ge=0, le=10_000_000)
    #: The quote that fired the leg; not needed for a resting take-profit.
    quote: QuoteBody | None = None


class IssueBody(BaseModel):
    """The request body. Every field the issuer needs from the caller, no more."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: The broker-confirmed holding the intent assumes.
    position: int = Field(default=0, ge=0, le=10_000_000)
    #: A reduce row only: ``pre_submit`` or ``trigger``.
    delivery: str | None = None
    #: A reduce row only: the legs to issue. A buy row takes none.
    legs: list[LegBody] | None = Field(default=None, max_length=2)


@dataclass(frozen=True, slots=True)
class LiveIssueDeps:
    """hk 8352: what a ``kis_live`` issuance needs besides the shared stores.

    The live account has its own cash, its own lock identity (the lock is keyed by
    the account reference) and its own reference, and reads the registry stage and
    the rule-A settlement through ``facts``.
    """

    funding: Funding
    account_ref: Callable[[], str | None]
    facts: LiveFacts


@dataclass(frozen=True, slots=True)
class TossLiveIssueDeps:
    """hk 8354: what a ``toss_live`` issuance needs, on the same pattern.

    Its own cash (USD, read in whole cents), its own lock identity and account
    reference (Toss's account sequence), and the registry stage plus the Toss
    settlement through ``facts``.
    """

    funding: Funding
    account_ref: Callable[[], str | None]
    facts: TossFacts


@dataclass(frozen=True, slots=True)
class UpbitLiveIssueDeps:
    """Upbit's own account, funding, strategy facts and broker quantities."""

    funding: Funding
    account_ref: Callable[[], str | None]
    facts: LiveFacts
    reduce_quantities: ReduceQuantityReader
    enabled: Callable[[], bool]


@dataclass(frozen=True, slots=True)
class AlpacaPaperIssueDeps:
    funding: Funding
    account_ref: Callable[[], Awaitable[str | None]]
    facts: TossFacts
    reduce_quantities: Callable[
        [str, str, int | None, int | None], Awaitable[tuple[int, int]]
    ]


@dataclass(frozen=True, slots=True)
class BinanceDemoIssueDeps:
    """hk 8793: the Binance Spot Demo (mock) account's issuer reads and writer."""

    source: BinancePlanSource
    reads: BinanceDemoIssueReads
    writer: BinanceIntentWriter
    #: Serializes a buy's cash read through its intent commit, per demo account.
    lock: AccountLock | None = None


@dataclass(frozen=True, slots=True)
class IssueDeps:
    """Everything the issuance needs; the route builds it, a test replaces it."""

    source: PlanSource
    evidence: EvidenceReader
    writer: IntentWriter
    funding: Funding
    cancel: CancelSender | None
    account_ref: Callable[[], str | None]
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    session_close: Callable[[date], tuple[str, datetime | None]] = krx_session_close
    session_open: Callable[[date], datetime | None] = krx_session_open
    #: ``None``: the route issues for ``kis_mock`` only, as it did before hk 8352.
    live: LiveIssueDeps | None = None
    #: ``None``: a live US regular plan row is not a Toss issuance here. It is then
    #: a ``kis_live`` request, which refuses ``market_not_supported`` as before.
    toss: TossLiveIssueDeps | None = None
    reduce_quantities: ReduceQuantityReader | None = None
    upbit: UpbitLiveIssueDeps | None = None
    alpaca: AlpacaPaperIssueDeps | None = None
    binance_demo: BinanceDemoIssueDeps | None = None


class VersionNotFound(Exception):
    """The plan row does not exist, or is not the requested version of its plan."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class InvalidIssueRequest(Exception):
    """The body is well formed but names a leg twice."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (UUID, Decimal, datetime, date)):
        return str(value)
    return value


def _requests(
    body: IssueBody,
    *,
    plan_id: int,
    side: str | None,
    account_ref: str | None,
    account: str,
) -> list[IssueRequest]:
    if side != REDUCE_SIDE:
        # A buy takes no leg, delivery, sellable or quote; the issuer refuses a
        # request that carries one (``delivery_not_applicable``).
        legs = body.legs or []
        if body.delivery is not None or legs:
            return [
                IssueRequest(
                    plan_id=plan_id,
                    position=body.position,
                    account_ref=account_ref,
                    delivery=body.delivery,
                    leg=legs[0].leg if legs else None,
                    account=account,
                )
            ]
        return [
            IssueRequest(
                plan_id=plan_id,
                position=body.position,
                account_ref=account_ref,
                account=account,
            )
        ]
    legs = body.legs or [LegBody(leg="target"), LegBody(leg="stop")]
    seen: set[str] = set()
    requests: list[IssueRequest] = []
    for item in legs:
        if item.leg in seen:
            raise InvalidIssueRequest("duplicate_leg")
        seen.add(item.leg)
        requests.append(
            IssueRequest(
                plan_id=plan_id,
                position=body.position,
                account_ref=account_ref,
                delivery=body.delivery,
                leg=item.leg,
                sellable=item.sellable,
                resolve_position="position" not in body.model_fields_set,
                quote=item.quote.to_quote() if item.quote is not None else None,
                account=account,
            )
        )
    return requests


def _entry_json(request: IssueRequest, entry: BatchEntry) -> dict[str, Any]:
    out: dict[str, Any] = {"leg": request.leg}
    if entry.refusal is not None:
        out.update(
            status="refused",
            reason=entry.refusal.code,
            detail=_jsonable(entry.refusal.detail),
        )
        return out
    result = entry.result
    assert result is not None
    out.update(
        status="issued" if result.created else "existing",
        intent_id=str(result.intent_id),
        journal_key=submit_key(result.intent_id),
        expires_at=result.snapshot.expires_at.astimezone(UTC).isoformat(),
        max_quantity=(
            format(result.snapshot.max_quantity_decimal, "f")
            if result.snapshot.account == UPBIT_LIVE_ACCOUNT
            and result.snapshot.max_quantity_decimal is not None
            else result.snapshot.max_quantity
        ),
        limit_price_krw=result.snapshot.limit_price_krw,
        order_price=result.order_price,
    )
    if result.snapshot.account == UPBIT_LIVE_ACCOUNT:
        out["max_quantity_decimal"] = out["max_quantity"]
        detail = upbit_cap_detail(result.snapshot)
        if detail is not None:
            out["detail"] = detail
    return out


async def _issue_binance_version(
    deps: IssueDeps, row: Any, body: IssueBody
) -> dict[str, Any]:
    """hk 8793: the intents of one ``binance`` plan version, in decimal USDT.

    A buy row takes no leg, delivery or quote. A reduce row issues one intent per leg
    (both by default), each with the delivery of its version and, for a triggered leg,
    the quote that fired it. ``position`` and ``sellable`` of the body are not read:
    the position is the demo account's own (free + locked) and what it may sell is
    bounded by the fills it has proven.
    """
    binance = deps.binance_demo
    now = deps.clock()
    if row.side == REDUCE_SIDE:
        legs = body.legs or [LegBody(leg="target"), LegBody(leg="stop")]
        seen: set[str] = set()
        for item in legs:
            if item.leg in seen:
                raise InvalidIssueRequest("duplicate_leg")
            seen.add(item.leg)
        requests = [
            BinanceIssueRequest(
                plan_id=row.plan_id,
                leg=item.leg,
                delivery=body.delivery,
                quote=item.quote.to_quote() if item.quote is not None else None,
            )
            for item in legs
        ]
    else:
        legs = body.legs or []
        requests = [
            BinanceIssueRequest(
                plan_id=row.plan_id,
                leg=legs[0].leg if legs else None,
                delivery=body.delivery,
                quote=legs[0].quote.to_quote() if legs and legs[0].quote else None,
            )
        ]
    intents: list[dict[str, Any]] = []
    for request in requests:
        entry: dict[str, Any] = {"leg": request.leg}
        if binance is None:
            entry.update(status="refused", reason="strategy_unavailable", detail={})
            intents.append(entry)
            continue
        try:
            result = await issue_binance_intent(
                binance.source,
                binance.reads,
                binance.writer,
                row=row,
                request=request,
                now=now,
                lock=binance.lock,
            )
        except BinanceIssueRefused as refused:
            entry.update(
                status="refused",
                reason=refused.code,
                detail=_jsonable(refused.detail),
            )
        else:
            entry.update(
                status="issued" if result.created else "existing",
                intent_id=str(result.intent_id),
                journal_key=result.journal_key,
                expires_at=result.expires_at.astimezone(UTC).isoformat(),
                max_quantity=result.max_quantity_decimal,
                max_quantity_decimal=result.max_quantity_decimal,
                limit_price_usdt=result.limit_price_usdt,
                order_price_usdt=result.order_price_usdt,
            )
        intents.append(entry)
    return {
        "plan_id": row.plan_id,
        "plan_version": row.plan_version,
        "market": row.market,
        "symbol": row.symbol,
        "side": row.side,
        "intents": intents,
    }


async def issue_version(
    deps: IssueDeps, *, plan_id: int, version: int, body: IssueBody
) -> dict[str, Any]:
    """Issue the intents of one plan version; the answer lists every leg.

    Raises :class:`VersionNotFound` for a plan that does not exist or whose stored
    version is not ``version`` (the path names one row of one version) and
    :class:`InvalidIssueRequest` for a leg named twice. Anything the
    issuer refuses is an entry with ``status: refused`` and its closed code.
    """
    row = await deps.source.plan(plan_id)
    if row is None:
        raise VersionNotFound("plan_not_found")
    if row.plan_version != version:
        raise VersionNotFound("plan_version_not_found")
    if row.market == BINANCE_PLAN_MARKET:
        return await _issue_binance_version(deps, row, body)
    # The account is the stored row's, never the caller's: a live US regular row
    # is a ``toss_live`` issuance when this route carries the Toss dependencies
    # (hk 8354), any other ``live`` row a ``kis_live`` one when it carries the KIS
    # dependencies, and every other row a ``kis_mock`` one exactly as before.
    upbit_row = row.account_type == "live" and row.market == "upbit"
    upbit = deps.upbit if upbit_row else None
    toss = (
        deps.toss if row.account_type == "live" and row.market == TOSS_MARKET else None
    )
    live = (
        deps.live
        if row.account_type == "live" and toss is None and not upbit_row
        else None
    )
    alpaca_row = row.account_type == "mock" and row.market == "us"
    alpaca = deps.alpaca if alpaca_row else None
    reduce_quantities = deps.reduce_quantities
    if alpaca is not None:
        strategy = strategy_for_account(ALPACA_PAPER_ACCOUNT, row.rule_version or "")

        async def alpaca_quantities(
            symbol: str, position: int | None, sellable: int | None
        ):
            return await alpaca.reduce_quantities(strategy, symbol, position, sellable)

        reduce_quantities = alpaca_quantities
    if alpaca is not None:
        account = ALPACA_PAPER_ACCOUNT
        resolved_ref = await alpaca.account_ref()

        def account_ref() -> str | None:
            return resolved_ref

        funding = alpaca.funding
    elif upbit_row:
        account = UPBIT_LIVE_ACCOUNT
        account_ref = upbit.account_ref if upbit is not None else lambda: None
        funding = upbit.funding if upbit is not None else deps.funding
    elif toss is not None:
        account, account_ref, funding = (
            TOSS_LIVE_ACCOUNT,
            toss.account_ref,
            toss.funding,
        )
    elif live is not None:
        account, account_ref, funding = LIVE_ACCOUNT, live.account_ref, live.funding
    else:
        account, account_ref, funding = "kis_mock", deps.account_ref, deps.funding
    requests = _requests(
        body,
        plan_id=plan_id,
        side=row.side,
        account_ref=account_ref(),
        account=account,
    )
    if upbit_row and (upbit is None or not upbit.enabled()):
        reason = "strategy_unavailable" if upbit is None else "upbit_live_disabled"
    else:
        reason = None
    if reason is not None:
        entries = [
            BatchEntry(request, refusal=LevelPlanRefused(reason))
            for request in requests
        ]
        return {
            "plan_id": plan_id,
            "plan_version": version,
            "market": row.market,
            "symbol": row.symbol,
            "side": row.side,
            "intents": [
                _entry_json(request, entry)
                for request, entry in zip(requests, entries, strict=True)
            ],
        }
    entries: Sequence[BatchEntry] = await issue_level_plan_intents(
        deps.source,
        deps.evidence,
        deps.writer,
        requests=requests,
        now=deps.clock(),
        funding=funding,
        cancel=deps.cancel,
        session_close=deps.session_close,
        session_open=deps.session_open,
        live=upbit.facts
        if upbit is not None
        else live.facts
        if live is not None
        else None,
        toss=alpaca.facts
        if alpaca is not None
        else toss.facts
        if toss is not None
        else None,
        reduce_quantities=upbit.reduce_quantities
        if upbit is not None
        else reduce_quantities,
        clock=deps.clock,
    )
    return {
        "plan_id": plan_id,
        "plan_version": version,
        "market": row.market,
        "symbol": row.symbol,
        "side": row.side,
        "intents": [
            _entry_json(request, entry)
            for request, entry in zip(requests, entries, strict=True)
        ],
    }


__all__ = [
    "CONFIRM_PREFIX",
    "IssueBody",
    "BinanceDemoIssueDeps",
    "InvalidIssueRequest",
    "IssueDeps",
    "LegBody",
    "LiveIssueDeps",
    "QuoteBody",
    "TOSS_MARKET",
    "TossLiveIssueDeps",
    "UpbitLiveIssueDeps",
    "VersionNotFound",
    "confirm_text",
    "issue_version",
]
