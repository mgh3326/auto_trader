"""Gap and agreement checks between Upbit price bars and the execution-judgement stores.

Everything is minute arithmetic on integers (``epoch // 60``) so spans are exact.
A minute is *expected* only where the public Upbit 1m bars show trades: Upbit
makes no candle for a minute without trades, so a minute absent from the public
bars is ``no_trades`` and never counts as a collection gap.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

KST = timedelta(hours=9)

NOT_COLLECTED = "not_collected"
NO_RECORDING = "no_recording_for_symbol"
FEED_GAP = "feed_gap_reader_restart"
UNEXPLAINED = "unexplained_no_gap_record"
NO_TRADES = "no_trades"


@dataclass(frozen=True)
class Span:
    first: int  # epoch minute, inclusive
    last: int  # epoch minute, inclusive

    @property
    def minutes(self) -> int:
        return self.last - self.first + 1


def minute_iso(em: int) -> str:
    return datetime.fromtimestamp(em * 60, UTC).strftime("%Y-%m-%dT%H:%MZ")


def span_label(span: Span) -> str:
    kst = datetime.fromtimestamp(span.first * 60, UTC) + KST
    return f"{minute_iso(span.first)}..{minute_iso(span.last)} (KST {kst:%m-%d %H:%M})"


def runs(minutes: Iterable[int]) -> list[Span]:
    out: list[Span] = []
    for m in sorted(set(minutes)):
        if out and m == out[-1].last + 1:
            out[-1] = Span(out[-1].first, m)
        else:
            out.append(Span(m, m))
    return out


def missing_spans(
    expected: Iterable[int], present: Iterable[int], *, bridge_unexpected: bool = False
) -> list[Span]:
    """Runs of expected-but-absent minutes.

    With ``bridge_unexpected`` minutes that are not expected (no trades at all)
    do not split a run: a quiet market would otherwise shred one outage into
    many fragments."""
    order = sorted(set(expected))
    gone = set(order) - set(present)
    if not bridge_unexpected:
        return runs(gone)
    out: list[Span] = []
    previous_was_gone = False
    for m in order:
        if m in gone:
            if previous_was_gone:
                out[-1] = Span(out[-1].first, m)
            else:
                out.append(Span(m, m))
        previous_was_gone = m in gone
    return out


def split_at(span: Span, boundary: int) -> tuple[Span | None, Span | None]:
    """Part of ``span`` strictly before ``boundary`` and the part from it on."""
    before = (
        Span(span.first, min(span.last, boundary - 1))
        if span.first < boundary
        else None
    )
    after = (
        Span(max(span.first, boundary), span.last) if span.last >= boundary else None
    )
    return before, after


@dataclass(frozen=True)
class Restart:
    """A recorded reader stop (``gap`` record) and the next ``connected`` record."""

    start: int  # epoch minute of the gap record
    end: int  # epoch minute of the reconnect (or the cutoff)
    reason: str


def restarts(
    events: Sequence[tuple[int, str, str]], cutoff: int, window_start: int = 0
) -> list[Restart]:
    """``events`` = (epoch_second, kind, reason); kind is ``gap`` or ``connected``.

    Only the study window ``[window_start, cutoff)`` counts: a gap record outside it
    is dropped, and a reconnect after the cutoff (or none) ends the restart at the
    last in-window minute, so a later re-run of the scan cannot add dark minutes."""
    ordered = sorted(e for e in events if window_start <= e[0] // 60 < cutoff)
    later = sorted(events)
    out: list[Restart] = []
    for sec, kind, reason in ordered:
        if kind != "gap":
            continue
        end = cutoff - 1
        for later_sec, later_kind, _ in later:
            if later_sec > sec and later_kind == "connected":
                end = min(later_sec // 60, cutoff - 1)
                break
        out.append(Restart(sec // 60, max(end, sec // 60), reason))
    return out


def episodes(stops: Sequence[Restart], slack: int = 1) -> list[Restart]:
    """Merge retry loops: stops whose windows touch (within ``slack`` minutes) are one episode."""
    merged: list[Restart] = []
    for r in sorted(stops, key=lambda r: (r.start, r.end)):
        if merged and r.start <= merged[-1].end + slack:
            last = merged[-1]
            reasons = (
                last.reason
                if r.reason in last.reason.split("; ")
                else f"{last.reason}; {r.reason}"
            )
            merged[-1] = Restart(last.start, max(last.end, r.end), reasons)
        else:
            merged.append(r)
    return merged


def explain_recording_span(
    span: Span,
    started: int | None,
    cutoff: int,
    stops: Sequence[Restart],
    slack: int = 1,
) -> list[tuple[Span, str, str]]:
    """Split ``span`` into (part, reason, detail) for a recording source."""
    if started is None:
        return [(span, NO_RECORDING, "no recording files exist for this symbol")]
    parts: list[tuple[Span, str, str]] = []
    before, after = split_at(span, started)
    if before is not None:
        parts.append(
            (before, NOT_COLLECTED, f"before recorder start {minute_iso(started)}")
        )
    if after is None:
        return parts
    parts.extend(_split_by_restarts(after, stops, slack))
    return parts


def _split_by_restarts(
    span: Span, stops: Sequence[Restart], slack: int
) -> list[tuple[Span, str, str]]:
    """Cut ``span`` at every restart-window edge; each piece gets the reasons of the
    restarts that cover it, and a piece no restart covers stays unexplained."""
    windows = [(r.start - slack, r.end + slack, r.reason) for r in stops]
    edges = {span.first, span.last + 1}
    for lo, hi, _ in windows:
        for edge in (lo, hi + 1):
            if span.first < edge <= span.last:
                edges.add(edge)
    cuts = sorted(edges)
    pieces: list[tuple[Span, str, str]] = []
    for a, b in zip(cuts, cuts[1:], strict=False):
        reasons = sorted({r for lo, hi, r in windows if lo <= a and b - 1 <= hi})
        reason, detail = (
            (FEED_GAP, "; ".join(reasons))
            if reasons
            else (UNEXPLAINED, "inside recording window, no gap record")
        )
        if pieces and pieces[-1][1:] == (reason, detail):
            pieces[-1] = (Span(pieces[-1][0].first, b - 1), reason, detail)
        else:
            pieces.append((Span(a, b - 1), reason, detail))
    return pieces


def explain_store_span(span: Span, started: int | None) -> list[tuple[Span, str, str]]:
    """Same for a source with no feed events (AT 1m candles)."""
    if started is None:
        return [(span, NOT_COLLECTED, "never collected")]
    parts: list[tuple[Span, str, str]] = []
    before, after = split_at(span, started)
    if before is not None:
        parts.append(
            (before, NOT_COLLECTED, f"before collector start {minute_iso(started)}")
        )
    if after is not None:
        parts.append(
            (after, UNEXPLAINED, "inside collection window although Upbit shows trades")
        )
    return parts


Candle = tuple[Decimal, Decimal, Decimal, Decimal, Decimal]  # o h l c volume


def candle_from_rest(row: Mapping[str, Any]) -> Candle:
    return (
        Decimal(str(row["opening_price"])),
        Decimal(str(row["high_price"])),
        Decimal(str(row["low_price"])),
        Decimal(str(row["trade_price"])),
        Decimal(str(row["candle_acc_trade_volume"])),
    )


def rest_minute(row: Mapping[str, Any]) -> int:
    ts = datetime.fromisoformat(row["candle_date_time_utc"]).replace(tzinfo=UTC)
    return int(ts.timestamp()) // 60


def mismatch_minutes(
    reference: Mapping[int, Candle],
    other: Mapping[int, Candle],
    *,
    volume_tolerance: Decimal = Decimal("0.00000001"),
) -> dict[str, set[int]]:
    """Keys (minutes) on which the two sources disagree, per field."""
    bad: dict[str, set[int]] = {
        k: set() for k in ("open", "high", "low", "close", "volume")
    }
    for m in reference.keys() & other.keys():
        a, b = reference[m], other[m]
        for i, name in enumerate(("open", "high", "low", "close")):
            if a[i] != b[i]:
                bad[name].add(m)
        if abs(a[4] - b[4]) > volume_tolerance:
            bad["volume"].add(m)
    return bad


def compare_candles(
    reference: Mapping[int, Candle],
    other: Mapping[int, Candle],
    *,
    volume_tolerance: Decimal = Decimal("0.00000001"),
) -> dict[str, int]:
    """Field-level agreement on minutes both sources have."""
    bad = mismatch_minutes(reference, other, volume_tolerance=volume_tolerance)
    return {
        "common_minutes": len(reference.keys() & other.keys()),
        **{f"{k}_mismatch": len(v) for k, v in bad.items()},
    }


def aggregate(candles: Mapping[int, Candle], bucket_minutes: int) -> dict[int, Candle]:
    """Roll 1m candles into aligned buckets; a bucket is the epoch-minute floor."""
    grouped: dict[int, list[tuple[int, Candle]]] = {}
    for m, c in candles.items():
        grouped.setdefault(m - m % bucket_minutes, []).append((m, c))
    out: dict[int, Candle] = {}
    for key, items in grouped.items():
        items.sort()
        cs = [c for _, c in items]
        out[key] = (
            cs[0][0],
            max(c[1] for c in cs),
            min(c[2] for c in cs),
            cs[-1][3],
            sum(c[4] for c in cs),
        )
    return out
