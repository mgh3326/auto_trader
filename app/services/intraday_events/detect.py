"""Pure KR minute detection and evidence matching."""

import tomllib
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from app.services.intraday_events.model import (
    KST,
    Event,
    Revision,
    fingerprint,
    price_event_id,
)

MINUTE = timedelta(minutes=1)
SESSIONS = {
    "KRX": {"KRX_REGULAR": (9, 0), "KRX_AFTER": (16, 0)},
    "NXT": {"NXT_PRE": (8, 0), "NXT_OVERLAP": (9, 0), "NXT_POST": (15, 40)},
}


@dataclass(frozen=True)
class Policy:
    version: str
    watch_pct: Decimal
    alert_pct: Decimal
    receipt_seconds: int
    book_seconds: int
    link_after_minutes: int

    @classmethod
    def load(cls, path: Path) -> "Policy":
        with path.open("rb") as stream:
            values = tomllib.load(stream)
        policy = cls(
            **(
                values
                | {key: Decimal(values[key]) for key in ("watch_pct", "alert_pct")}
            )
        )
        if not (
            policy.watch_pct.is_finite()
            and policy.alert_pct.is_finite()
            and 0 < policy.watch_pct < policy.alert_pct
            and min(
                policy.receipt_seconds, policy.book_seconds, policy.link_after_minutes
            )
            > 0
        ):
            raise ValueError("Invalid intraday recorder policy")
        return policy


@dataclass(frozen=True)
class PriceContext:
    verified_close: Decimal | None
    comparison_close: Decimal | None
    session_open: Decimal | None
    opener_id: str | None
    opener_received_at: datetime | None
    member: bool
    evaluated_at: datetime | None = None


@dataclass(frozen=True)
class Bar:
    symbol: str
    venue: str
    session: str
    start: datetime
    received_at: datetime | None
    source: str
    source_id: str
    opening: Decimal
    close: Decimal
    volume: Decimal
    turnover: Decimal | None
    backfilled: bool = False
    correction: dict | None = None
    context: PriceContext | None = None

    @property
    def normalized_venue(self) -> str:
        return "NXT" if self.venue == "NTX" else self.venue

    @property
    def stream(self) -> tuple[str, str, str, date, str]:
        return self.symbol, self.normalized_venue, self.session, self.day, self.source

    @property
    def is_opener(self) -> bool:
        local = self.start.astimezone(KST)
        return (
            SESSIONS.get(self.normalized_venue, {}).get(self.session)
            == (local.hour, local.minute)
            and self.received_at is not None
            and self.received_at >= self.start + MINUTE
            and not self.backfilled
            and self.volume > 0
            and self.opening > 0
        )

    @property
    def day(self) -> date:
        return self.start.astimezone(KST).date()


def percent(price: Decimal, basis: Decimal | None) -> Decimal | None:
    if basis is None or basis <= 0 or price <= 0:
        return None
    return (price - basis) * 100 / basis


def _basis_at(
    basis: Decimal | tuple[Decimal, datetime] | None, received: datetime | None
) -> Decimal | None:
    if isinstance(basis, tuple):
        value, available_at = basis
        return value if received is not None and available_at <= received else None
    return basis


def price_context(bar, opener, previous, comparison, eligibility, available_at):
    received = bar.received_at
    if opener is not None and (
        available_at is None
        or opener.received_at is None
        or opener.received_at > available_at
    ):
        opener = None
    member = eligibility is None or (
        received is not None
        and any(
            start <= received and (stop is None or received < stop)
            for start, stop in eligibility.get(bar.symbol, ())
        )
    )
    return PriceContext(
        _basis_at(previous.get(bar.symbol), available_at),
        _basis_at(comparison.get(bar.symbol), available_at),
        opener.opening if opener else None,
        opener.source_id if opener else None,
        opener.received_at if opener else None,
        member,
    )


def price_events(
    bars: list[Bar],
    previous_closes: dict[str, Decimal | tuple[Decimal, datetime]],
    evaluated_at: datetime,
    policy: Policy,
    *,
    scope: str = "prospective",
    replay_prior_minute: bool = False,
    eligibility: dict[str, list[tuple[datetime, datetime | None]]] | None = None,
    comparison_closes: dict[str, Decimal | tuple[Decimal, datetime]] | None = None,
    evaluations: list[tuple[str, datetime, str]] | None = None,
) -> tuple[list[Event], list[Revision]]:
    if replay_prior_minute and scope == "prospective":
        raise ValueError("Prior-minute fixture rule requires a replay scope")
    events: list[Event] = []
    revisions: list[Revision] = []
    opens: dict[tuple, Bar] = {}
    policy_hash = fingerprint(asdict(policy))
    prior: dict[tuple, Bar] = {}
    active: dict[tuple, tuple[Event, bool]] = {}

    for bar in sorted(bars, key=lambda item: (item.start, item.symbol, item.venue)):
        venue = bar.normalized_venue
        stream = bar.stream
        series = stream[:-1]
        opened = SESSIONS.get(venue, {}).get(bar.session)
        end = bar.start + MINUTE
        received = bar.received_at
        if received is not None and received > evaluated_at:
            continue
        deadline = end + timedelta(seconds=policy.receipt_seconds)
        closed_receipt = received is not None and end <= received
        fresh_receipt = closed_receipt and received <= deadline
        if bar.is_opener:
            opens[stream] = bar
        context = bar.context or price_context(
            bar,
            opens.get(stream),
            previous_closes,
            comparison_closes if comparison_closes is not None else previous_closes,
            eligibility,
            received,
        )
        verified_close = context.verified_close
        close_basis = context.comparison_close
        open_basis = context.session_open
        close_change = percent(bar.close, close_basis)
        open_change = percent(bar.close, open_basis)
        previous = prior.get(stream)
        prior[stream] = bar
        if replay_prior_minute:
            if previous is None or bar.start - previous.start != MINUTE:
                continue
            changes = {"prior_minute_close": percent(bar.close, previous.close)}
        else:
            changes = {"session_open": open_change}
            if venue == "KRX":
                changes["previous_close"] = percent(bar.close, verified_close)

        reason = None
        if opened is None:
            reason = "unknown_venue_or_session"
        elif end > evaluated_at or bar.volume <= 0 or bar.close <= 0:
            reason = "unclosed_or_no_trade"
        elif not replay_prior_minute and (bar.backfilled or not fresh_receipt):
            reason = "backfill_or_receipt_unproven_or_late"
        elif not replay_prior_minute and all(
            value is None for value in changes.values()
        ):
            reason = "basis_unproven"

        basis_valid = reason is None
        if basis_valid and not context.member:
            reason = "membership_unproven_at_receipt"

        threshold = policy.watch_pct
        payload = {
            "scope": scope,
            "source_ids": [bar.source_id],
            "source": bar.source,
            "price_kind": "trade_close",
            "comparison_only": reason is not None,
            "bar_end": end,
            "close": bar.close,
            "previous_krx_close": close_basis,
            "previous_close_basis_verified": verified_close is not None,
            "session_open": open_basis,
            "session_open_source_id": context.opener_id,
            "session_open_first_received_at": context.opener_received_at,
            "change_vs_previous_krx_close": close_change,
            "change_vs_session_open": open_change,
            "returns": changes,
            "volume": bar.volume,
            "turnover": bar.turnover,
            "policy_version": policy.version,
            "policy_hash": policy_hash,
            "watch_pct": policy.watch_pct,
            "alert_pct": policy.alert_pct,
            "book_freshness": "unavailable",
            "status": "cause_unknown",
        }
        event_id = price_event_id(
            scope, bar.symbol, venue, bar.day, bar.session, bar.start
        )
        signals = {
            direction: max(
                (value * direction for value in changes.values() if value is not None),
                default=Decimal(0),
            )
            for direction in (1, -1)
        }
        for direction, strength in signals.items():
            if basis_valid and strength < threshold:
                active.pop((*series, direction), None)
        if reason:
            if evaluations is not None:
                evaluations.append((bar.symbol, bar.start, reason))
            events.append(
                Event(
                    event_id,
                    bar.symbol,
                    venue,
                    bar.session,
                    "price",
                    bar.start,
                    bar.day,
                    "minute",
                    None if bar.backfilled else received,
                    context.evaluated_at or evaluated_at,
                    "direct",
                    payload,
                    reason,
                )
            )
            continue
        crossings = {
            direction: strength
            for direction, strength in signals.items()
            if strength >= threshold
            and (not replay_prior_minute or bar.volume >= 10_000)
        }
        new_directions = []
        for direction, strength in crossings.items():
            key = (*series, direction)
            alert = strength >= policy.alert_pct
            existing = active.get(key)
            if existing is None:
                new_directions.append(direction)
                continue
            initial, alert_seen = existing
            if alert and not alert_seen:
                revisions.append(
                    Revision(
                        initial.event_id,
                        "alert_threshold",
                        str(direction),
                        bar.source_id,
                        {
                            "crossing_time": bar.start,
                            "direction": direction,
                            "returns": changes,
                            "source_id": bar.source_id,
                            "first_received_at": received,
                        },
                    )
                )
                if bar.correction:
                    revisions.append(
                        Revision(
                            initial.event_id,
                            "source_correction",
                            bar.source_id,
                            fingerprint(bar.correction),
                            bar.correction | {"crossing_time": bar.start},
                        )
                    )
                active[key] = initial, True
        if evaluations is not None:
            result = (
                "crossing"
                if new_directions
                else "in_move"
                if crossings
                else "below_threshold"
            )
            evaluations.append((bar.symbol, bar.start, result))
        if new_directions:
            event = Event(
                event_id,
                bar.symbol,
                venue,
                bar.session,
                "price",
                bar.start,
                bar.day,
                "minute",
                received,
                context.evaluated_at or evaluated_at,
                "direct",
                payload
                | {
                    "first_crossing_time": bar.start,
                    "directions": new_directions,
                    "threshold": "alert"
                    if any(crossings[d] >= policy.alert_pct for d in new_directions)
                    else "watch",
                },
            )
            events.append(event)
            if bar.correction:
                revisions.append(
                    Revision(
                        event_id,
                        "source_correction",
                        bar.source_id,
                        fingerprint(bar.correction),
                        bar.correction | {"crossing_time": bar.start},
                    )
                )
            for direction in new_directions:
                active[(*series, direction)] = (
                    event,
                    crossings[direction] >= policy.alert_pct,
                )
    return events, revisions


def attach_evidence(
    event: Event, evidence: Event, previous_close_at: datetime, policy: Policy
) -> Revision | None:
    if event.reason or evidence.symbol != event.symbol or evidence.reason:
        return None
    upper = event.detected_at + timedelta(minutes=policy.link_after_minutes)
    moment = evidence.event_time
    if moment is None:
        if (
            evidence.event_date < previous_close_at.astimezone(KST).date()
            or evidence.relation != "direct"
        ):
            return None
    elif moment < previous_close_at or (
        moment > upper and evidence.relation != "direct"
    ):
        return None
    received = evidence.first_received_at
    verified_at = evidence.payload.get("verified_at")
    clocks = [received, verified_at]
    if evidence.payload.get("content_revised_at") is not None:
        clocks.append(evidence.payload["content_revised_at"])
    if evidence.payload.get("disclosure_version_unproven"):
        clocks.append(None)
    if evidence.payload.get("annual_revenue_krw") is not None:
        # The fundamentals writer stamps collected_at before fetching and
        # upserts in place. Only a proven exact-version clock can certify this.
        clocks.append(evidence.payload.get("annual_revenue_version_available_at"))
    if any(clock is not None and clock > event.detected_at for clock in clocks):
        availability = "after_detection"
    elif None in clocks:
        availability = "unknown"
    else:
        availability = "at_detection"
    return Revision(
        event.event_id,
        "evidence_linked",
        str(evidence.event_id),
        evidence.payload.get("article_match_version") or fingerprint(evidence.payload),
        {
            "kind": evidence.kind,
            "relation": evidence.relation,
            "event_time": moment,
            "event_date": evidence.event_date,
            "precision": evidence.precision,
            "first_received_at": received,
            "availability": availability,
            "causality": "unconfirmed",
            "status": "linked",
            "evidence": evidence.payload,
        },
    )
