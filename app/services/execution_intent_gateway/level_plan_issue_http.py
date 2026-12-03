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
  ``refused / session_closed`` or ``calendar_unknown``: nothing is issued.
* **The account is the server's.** The account reference is derived from the
  configured kis_mock account; the body cannot name one, and an unconfigured
  account is ``refused / account_unassigned``.

Nothing here sends an order. The issuer's one broker-facing act is the cancel it
hands to the gateway for an order of its own that is still working.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.execution_intent_gateway.level_plan_funding import Funding
from app.services.execution_intent_gateway.level_plan_issuer import (
    REDUCE_SIDE,
    BatchEntry,
    CancelSender,
    EvidenceReader,
    IntentWriter,
    IssueRequest,
    PlanSource,
    issue_level_plan_intents,
    krx_session_close,
    krx_session_open,
    submit_key,
)
from app.services.level_plans import trigger_rules

#: The confirm header of this endpoint must equal this text. Issuing authorizes an
#: order (and may send a cancel), so it needs the same per-call confirmation as a
#: child request, bound to the one version it is for.
CONFIRM_PREFIX: Final = "lp"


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

    account: Literal["kis_mock", "kis_live"] = "kis_mock"

    #: The broker-confirmed holding the intent assumes.
    position: int = Field(default=0, ge=0, le=10_000_000)
    #: A reduce row only: ``pre_submit`` or ``trigger``.
    delivery: str | None = None
    #: A reduce row only: the legs to issue. A buy row takes none.
    legs: list[LegBody] | None = Field(default=None, max_length=2)


@dataclass(frozen=True, slots=True)
class LiveIssueDeps:
    source: PlanSource
    evidence: EvidenceReader
    funding: Funding
    account_ref: Callable[[], str | None]
    environment: Mapping[str, str]
    refusal: Callable[[str], Awaitable[str | None]]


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
    live: LiveIssueDeps | None = None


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


class LiveIssueRefused(Exception):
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
    body: IssueBody, *, plan_id: int, side: str | None, account_ref: str | None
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
                    account=body.account,
                    delivery=body.delivery,
                    leg=legs[0].leg if legs else None,
                )
            ]
        return [
            IssueRequest(
                plan_id=plan_id,
                position=body.position,
                account_ref=account_ref,
                account=body.account,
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
                account=body.account,
                delivery=body.delivery,
                leg=item.leg,
                sellable=item.sellable,
                quote=item.quote.to_quote() if item.quote is not None else None,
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
        max_quantity=result.snapshot.max_quantity,
        limit_price_krw=result.snapshot.limit_price_krw,
        order_price=result.order_price,
    )
    return out


async def issue_version(
    deps: IssueDeps, *, plan_id: int, version: int, body: IssueBody
) -> dict[str, Any]:
    """Issue the intents of one plan version; the answer lists every leg.

    Raises :class:`VersionNotFound` for a plan that does not exist or whose stored
    version is not ``version`` (the path names one row of one version) and
    :class:`InvalidIssueRequest` for a leg named twice. Anything the
    issuer refuses is an entry with ``status: refused`` and its closed code.
    """
    live = deps.live if body.account == "kis_live" else None
    if body.account == "kis_live":
        from app.services.execution_intent_gateway.live_authority import (
            kis_live_enabled,
        )

        if live is None or not kis_live_enabled(live.environment):
            raise LiveIssueRefused("kis_live_disabled")
    row = await deps.source.plan(plan_id)
    if row is None:
        raise VersionNotFound("plan_not_found")
    if row.plan_version != version:
        raise VersionNotFound("plan_version_not_found")
    source, evidence, funding = deps.source, deps.evidence, deps.funding
    session_close, session_open = deps.session_close, deps.session_open
    if live is not None:
        if row.venue == "NXT":
            from app.services.kis_live_p2_dispatch import GATE
            from app.services.kis_live_p2_evidence import KST, session_deadlines
            from app.services.kis_live_p2_runner import ENDS

            if live.environment.get(GATE) != "true":
                raise LiveIssueRefused("venue_unavailable")
            if row.session not in {"nxt_pre", "nxt_after"}:
                raise LiveIssueRefused("venue_unavailable")

            def nxt_close(day: date) -> tuple[str, datetime | None]:
                status, _ = deps.session_close(day)
                if status != "open" or day > ENDS:
                    return status if status != "open" else "closed", None
                moment = datetime(day.year, day.month, day.day, tzinfo=KST)
                return "open", session_deadlines(row.session, moment).new_order_cutoff

            def nxt_open(day: date) -> datetime | None:
                if deps.session_close(day)[0] != "open" or day > ENDS:
                    return None
                moment = datetime(day.year, day.month, day.day, tzinfo=KST)
                return session_deadlines(row.session, moment).opens

            session_close, session_open = nxt_close, nxt_open
        refusal = await live.refusal(f"level_plan.{row.rule_version or ''}")
        if refusal is not None:
            raise LiveIssueRefused(refusal)
        source, evidence, funding = live.source, live.evidence, live.funding
    account_ref = live.account_ref() if live is not None else deps.account_ref()
    requests = _requests(body, plan_id=plan_id, side=row.side, account_ref=account_ref)
    entries: Sequence[BatchEntry] = await issue_level_plan_intents(
        source,
        evidence,
        deps.writer,
        requests=requests,
        now=deps.clock(),
        funding=funding,
        cancel=deps.cancel,
        session_close=session_close,
        session_open=session_open,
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
    "InvalidIssueRequest",
    "IssueDeps",
    "LiveIssueDeps",
    "LiveIssueRefused",
    "LegBody",
    "QuoteBody",
    "VersionNotFound",
    "confirm_text",
    "issue_version",
]
