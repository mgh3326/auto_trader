"""First-capture retro for surging Upbit symbols (hk 7591).

For each symbol: when it first appeared in the stored data, what the stored book
looked like at its first candidate capture, and the closed reasons that kept it
from being executable then. Three stored sources are kept apart: one-minute bars,
candidate snapshots (hk 7356) and Upbit exchange notices. A symbol with no
candidate row was not captured by any snapshot, which says nothing about its book.

Pure: the caller passes rows already read by ``reader.py``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from research.upbit_virtual_fill import contracts as c

SOURCE_BAR = "one_minute_bar"
SOURCE_CANDIDATE = "candidate_snapshot"
SOURCE_NOTICE = "exchange_notice"


def _kst(value: datetime | None) -> str | None:
    return (
        None if value is None else value.astimezone(c.KST).isoformat(timespec="seconds")
    )


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _in_day(at: datetime | None, day_start: datetime, day_end: datetime) -> bool:
    return at is not None and day_start <= at < day_end


def _bar_section(row: Mapping[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return {"instrument_found": False}
    return {
        "instrument_found": True,
        "last_before_day_market_minute": _kst(row.get("last_before_day_at")),
        "first_in_day_market_minute": _kst(row.get("first_in_day_at")),
        "first_in_day_ingested_at": _kst(row.get("first_ingested_in_day_at")),
        "first_in_day_close": _text(row.get("first_in_day_close")),
        "first_in_day_quote_volume": _text(row.get("first_in_day_quote_volume")),
        "bars_in_day": int(row.get("bars_in_day") or 0),
    }


def _candidate_section(
    row: Mapping[str, Any] | None,
    counts: Mapping[str, int] | None,
    day_start: datetime,
    day_end: datetime,
) -> dict[str, Any]:
    if row is None:
        return {"status": "not_in_any_snapshot", "snapshots": 0, "snapshots_in_day": 0}
    observed = row["observed_at"]
    payload = row.get("payload") or {}
    book_block = payload.get("book") if isinstance(payload, Mapping) else None
    book_block = book_block if isinstance(book_block, Mapping) else {}
    reasons = [
        str(r) for r in (row.get("reasons") or []) if str(r) in c.CANDIDATE_REASONS
    ]
    return {
        "status": "captured",
        "snapshot_id": int(row["snapshot_id"]),
        "observed_at": _kst(observed),
        "in_day": _in_day(observed, day_start, day_end),
        "snapshots": int((counts or {}).get("snapshots", 0)),
        "snapshots_in_day": int((counts or {}).get("snapshots_in_day", 0)),
        "executable": bool(row["executable"]),
        "reasons": reasons,
        "book": {
            "received_at": _kst(row.get("book_received_at")),
            "exchange_time": book_block.get("exchange_time"),
            "best_bid": _text(row.get("best_bid")),
            "best_ask": _text(row.get("best_ask")),
            "spread_bp": _text(row.get("spread_bp")),
            "depth_krw": dict(book_block.get("depth_krw") or {}),
            "depth_truncated": dict(book_block.get("depth_truncated") or {}),
        },
    }


def _notice_section(
    rows: Sequence[Mapping[str, Any]], day_start: datetime, day_end: datetime
) -> dict[str, Any]:
    # A notice without our receipt time cannot be placed in time: it is counted,
    # never ordered.
    dated = [r for r in rows if r["first_received_at"] is not None]
    unreceived = len(rows) - len(dated)
    if not dated:
        return {
            "count": len(rows),
            "count_in_day": 0,
            "without_receipt_time": unreceived,
            "first": None,
        }
    first = min(dated, key=lambda r: (r["first_received_at"], r["source_event_id"]))
    return {
        "count": len(rows),
        "without_receipt_time": unreceived,
        "count_in_day": sum(
            1 for r in dated if _in_day(r["first_received_at"], day_start, day_end)
        ),
        "first": {
            "first_received_at": _kst(first["first_received_at"]),
            "release_time_utc": _kst(first["release_time_utc"]),
            "notice_kind": _text(first["notice_kind"]),
            "source_event_id": str(first["source_event_id"]),
            "in_day": _in_day(first["first_received_at"], day_start, day_end),
        },
    }


def _timeline(
    bar: Mapping[str, Any] | None,
    candidate: Mapping[str, Any] | None,
    notices: Sequence[Mapping[str, Any]],
    day_start: datetime,
    day_end: datetime,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    events: list[tuple[datetime, str]] = []
    # A bar's receipt is its storage time. Its market minute can predate a notice
    # or a capture that the bar was only stored after, so it is never ordered.
    if bar is not None and bar.get("first_ingested_in_day_at") is not None:
        events.append((bar["first_ingested_in_day_at"], SOURCE_BAR))
    if candidate is not None:
        events.append((candidate["observed_at"], SOURCE_CANDIDATE))
    dated = [r for r in notices if r["first_received_at"] is not None]
    if dated:
        first = min(dated, key=lambda r: r["first_received_at"])
        events.append((first["first_received_at"], SOURCE_NOTICE))
    events.sort()
    timeline = [
        {"at": _kst(at), "source": source, "in_day": _in_day(at, day_start, day_end)}
        for at, source in events
    ]
    earliest = (
        None
        if not timeline
        else {
            "at": timeline[0]["at"],
            "source": timeline[0]["source"],
        }
    )
    return timeline, earliest


def build_report(
    *,
    day_start: datetime,
    day_end: datetime,
    symbols: Sequence[str],
    bars: Mapping[str, Mapping[str, Any]],
    known_instruments: set[str],
    first_candidates: Mapping[str, Mapping[str, Any]],
    candidate_counts: Mapping[str, Mapping[str, int]],
    notices: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    for symbol in symbols:
        market = f"KRW-{symbol}"
        bar = bars.get(market)
        candidate = first_candidates.get(market)
        symbol_notices = list(notices.get(symbol, []))
        timeline, earliest = _timeline(
            bar, candidate, symbol_notices, day_start, day_end
        )
        entries.append(
            {
                "symbol": symbol,
                "market": market,
                "instrument_found": market in known_instruments,
                "earliest_stored": earliest,
                "timeline": timeline,
                "bars": _bar_section(bar),
                "candidate_capture": _candidate_section(
                    candidate,
                    candidate_counts.get(market),
                    day_start,
                    day_end,
                ),
                "notices": _notice_section(symbol_notices, day_start, day_end),
            }
        )
    return {
        "rules_version": c.RULES_VERSION,
        "day_kst": day_start.astimezone(c.KST).date().isoformat(),
        "window": {"start": _kst(day_start), "end": _kst(day_end)},
        "symbols": entries,
        "caveats": list(CAVEATS),
    }


CAVEATS: tuple[str, ...] = (
    "Book evidence is the stored top of book from candidate snapshots (hk 7356). "
    "A symbol with no candidate row was not captured by any snapshot; that says "
    "nothing about its book.",
    "Snapshots keep no top-level size, so this retro states no fill quantity.",
    "Upbit only. Binance demo fills are not Upbit fill evidence and are not used.",
    "Times are shown in KST (+09:00). A first appearance is the first stored "
    "record, not a claim about when the move began on the exchange.",
    "Bar first appearance is its storage time (ingested_at), which a later upsert "
    "can move. Market minutes are shown as statistics and never ordered.",
)


def render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        f"# Upbit first-capture retro {report['day_kst']} (KST)",
        "",
        f"Rules {report['rules_version']}. Window "
        f"{report['window']['start']} to {report['window']['end']}.",
        "",
        "## Caveats",
        "",
    ]
    lines += [f"- {text}" for text in report["caveats"]]
    lines += [
        "",
        "## Summary",
        "",
        "| symbol | earliest stored | first candidate capture | executable | closed reasons "
        "| best bid | best ask | spread bp | bid 10bp KRW | ask 10bp KRW | first notice |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for entry in report["symbols"]:
        lines.append(_summary_row(entry))
    lines.append("")
    for entry in report["symbols"]:
        lines += _detail(entry)
    return "\n".join(lines) + "\n"


def _summary_row(entry: Mapping[str, Any]) -> str:
    candidate = entry["candidate_capture"]
    earliest = entry["earliest_stored"]
    notice = entry["notices"]["first"]
    earliest_text = (
        "none stored"
        if earliest is None
        else f"{earliest['at']} ({earliest['source']})"
    )
    if candidate["status"] != "captured":
        capture = "not in any snapshot"
        executable = reasons = bid = ask = spread = bid10 = ask10 = "-"
    else:
        book = candidate["book"]
        depth = book["depth_krw"]
        capture = (
            f"{candidate['observed_at']} "
            f"(in day: {'yes' if candidate['in_day'] else 'no'})"
        )
        executable = "yes" if candidate["executable"] else "no"
        reasons = ", ".join(candidate["reasons"]) or "-"
        bid = book["best_bid"] or "-"
        ask = book["best_ask"] or "-"
        spread = book["spread_bp"] or "-"
        bid10 = depth.get("bid_10bp", "-")
        ask10 = depth.get("ask_10bp", "-")
    notice_text = "none" if notice is None else notice["first_received_at"]
    cells = [
        entry["symbol"],
        earliest_text,
        capture,
        executable,
        reasons,
        bid,
        ask,
        spread,
        bid10,
        ask10,
        notice_text,
    ]
    return "| " + " | ".join(cells) + " |"


def _detail(entry: Mapping[str, Any]) -> list[str]:
    bars = entry["bars"]
    candidate = entry["candidate_capture"]
    lines = [f"## {entry['symbol']} ({entry['market']})", ""]
    if not entry["instrument_found"]:
        lines += ["- Instrument not found in the stored universe.", ""]
        return lines
    lines.append(
        f"- Bars: last before the day (market minute) "
        f"{bars.get('last_before_day_market_minute')}, first in the day "
        f"{bars.get('first_in_day_market_minute')} (market minute; stored "
        f"{bars.get('first_in_day_ingested_at')}; close {bars.get('first_in_day_close')}, "
        f"quote volume {bars.get('first_in_day_quote_volume')}), "
        f"{bars.get('bars_in_day', 0)} bars in the day."
    )
    if candidate["status"] != "captured":
        lines.append(
            "- Candidate: no stored snapshot contains this symbol. The book at "
            "that time is unknown."
        )
    else:
        book = candidate["book"]
        lines += [
            f"- Candidate first captured {candidate['observed_at']} "
            f"(in day: {candidate['in_day']}, snapshots {candidate['snapshots']}, "
            f"in day {candidate['snapshots_in_day']}); executable "
            f"{candidate['executable']}; closed reasons: "
            f"{', '.join(candidate['reasons']) or 'none'}.",
            f"- Book received {book['received_at']}, exchange time "
            f"{book['exchange_time']}, best bid {book['best_bid']}, best ask "
            f"{book['best_ask']}, spread {book['spread_bp']} bp.",
            f"- Depth KRW (band lower bound when truncated): "
            f"{_depth_text(book['depth_krw'], book['depth_truncated'])}.",
        ]
    notices = entry["notices"]
    if notices["first"] is None:
        lines.append("- Exchange notices: none with a receipt time for this symbol.")
    else:
        first = notices["first"]
        lines.append(
            f"- First exchange notice {first['first_received_at']} "
            f"({first['notice_kind']}, released {first['release_time_utc']}); "
            f"{notices['count']} stored, {notices['count_in_day']} received in the day."
        )
    lines.append("")
    return lines


def _depth_text(depth: Mapping[str, str], truncated: Mapping[str, bool]) -> str:
    if not depth:
        return "not stored"
    parts = []
    for key in sorted(depth):
        mark = "+" if truncated.get(key) else ""
        parts.append(f"{key}={depth[key]}{mark}")
    return ", ".join(parts)
