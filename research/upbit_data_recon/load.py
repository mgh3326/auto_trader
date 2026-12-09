"""Readers for the raw inputs of hk 8592 (all files live outside git)."""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .recon import Candle, candle_from_rest, rest_minute

MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-SOL", "KRW-XRP", "KRW-LINK")
RECORDED = ("KRW-BTC", "KRW-ETH", "KRW-SOL", "KRW-XRP")  # LINK has no recording files
SEALED_FROM = "2026-11-30"  # hk 6024 sealed replay window, by recording-file UTC date
SEALED_TO = "2026-12-13"
WINDOW_START = int(datetime(2026, 11, 16, tzinfo=UTC).timestamp()) // 60
CUTOFF = int(datetime(2026, 12, 9, 5, 0, tzinfo=UTC).timestamp()) // 60  # exclusive


def parse_utc(text: str) -> datetime:
    """Aware UTC datetime. A string with an offset is converted; a string without one
    is read as UTC (the AT exports are written with ``at time zone 'UTC'``)."""
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _epoch_minute(iso: str) -> int:
    return int(parse_utc(iso[:26].rstrip("Z")).timestamp()) // 60


def load_rest(pub: Path, market: str, unit: str) -> dict[int, Candle]:
    rows = json.loads((pub / f"{market}.{unit}.json").read_text())
    return {
        rest_minute(r): candle_from_rest(r) for r in rows if rest_minute(r) < CUTOFF
    }


def load_rest_days(pub: Path, market: str) -> list[dict[str, Any]]:
    return json.loads((pub / f"{market}.1d.json").read_text())


@dataclass
class At1m:
    candles: dict[int, Candle] = field(default_factory=dict)
    ingest_lag: dict[int, float] = field(
        default_factory=dict
    )  # seconds after the minute closed


def load_at_1m(path: Path) -> dict[str, At1m]:
    out: dict[str, At1m] = {}
    with path.open() as f:
        reader = csv.reader(f, delimiter="|")
        next(reader)
        for sym, em, o, h, lo, c, vol, _tc, ing in reader:
            m = int(em)
            slot = out.setdefault(sym, At1m())
            slot.candles[m] = (
                Decimal(o),
                Decimal(h),
                Decimal(lo),
                Decimal(c),
                Decimal(vol),
            )
            slot.ingest_lag[m] = parse_utc(ing).timestamp() - (m * 60 + 60)
    return out


def load_at_1d(path: Path) -> dict[str, dict[str, tuple[Decimal, ...]]]:
    out: dict[str, dict[str, tuple[Decimal, ...]]] = {}
    with path.open() as f:
        reader = csv.reader(f, delimiter="|")
        next(reader)
        for sym, day, o, h, lo, c, bv, qv, _closed, _ing in reader:
            out.setdefault(sym, {})[day] = tuple(
                Decimal(x) for x in (o, h, lo, c, bv, qv)
            )
    return out


@dataclass
class Recording:
    started: int | None = None  # epoch minute of the first record of any kind
    ob_count: dict[int, int] = field(default_factory=dict)
    trades: dict[int, list[Any]] = field(
        default_factory=dict
    )  # minute -> [n, vol, o, h, l, c]
    events: list[tuple[int, str, str]] = field(
        default_factory=list
    )  # (epoch sec, kind, reason)
    kinds: dict[str, int] = field(default_factory=dict)
    dup_trades: int = 0
    files: int = 0


_RX = re.compile(r'"received_at":"([^"]+)"')
_REASON = re.compile(r'"reason":"(.*)')


def _reason_class(raw: str) -> str:
    low = raw.lower()
    if "lookup" in low or "no such host" in low or "misbehaving" in low:
        return "DNS lookup failure"
    if "dial" in low:
        return "dial/handshake failure"
    if "pong" in low or "ping" in low:
        return "ping/pong timeout"
    if "eof" in low:
        return "connection EOF"
    if "close frame" in low:
        return "close frame from server"
    return "other"


def load_recording(raw_dir: Path, market: str) -> Recording:
    rec = Recording()
    for path in sorted(raw_dir.glob(f"*.{market}.json")):
        d = json.loads(path.read_text())
        rec.files += 1
        first = d["first_rx"]
        start = (
            int(
                datetime.fromisoformat(first[0]).replace(tzinfo=UTC).timestamp()
                + first[1]
            )
            // 60
        )
        rec.started = start if rec.started is None else min(rec.started, start)
        for k, v in d["kinds"].items():
            rec.kinds[k] = rec.kinds.get(k, 0) + v
        rec.dup_trades += d["dups"]
        for key, n in d["ob_min"].items():
            day, mod = key.split("|")
            em = int(
                datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp()
            ) // 60 + int(mod)
            rec.ob_count[em] = rec.ob_count.get(em, 0) + n
        sealed_file = SEALED_FROM <= path.name[:10] <= SEALED_TO
        for key, (n, vol, o, h, lo, c) in d["trade_min"].items():
            m = int(key)
            if sealed_file:  # keep counts only, whatever the file carries
                vol = o = h = lo = c = None
            cur = rec.trades.get(m)
            if cur is None:
                rec.trades[m] = [n, vol, o, h, lo, c]
            elif cur[1] is None or vol is None:  # counts-only (sealed window) minute
                rec.trades[m] = [cur[0] + n, None, None, None, None, None]
            else:  # a minute split over two day files: keep totals and extremes only
                rec.trades[m] = [
                    cur[0] + n,
                    cur[1] + vol,
                    None,
                    max(cur[3], h),
                    min(cur[4], lo),
                    None,
                ]
        for g in d[
            "gap_records"
        ]:  # the scan keeps only the first 300 chars: parse by regex
            when = _RX.search(g)
            reason = _REASON.search(g)
            if when is None:
                continue
            rec.events.append(
                (
                    _epoch_minute(when.group(1)) * 60 + int(when.group(1)[17:19]),
                    "gap",
                    _reason_class(reason.group(1) if reason else ""),
                )
            )
        for c in d["connected"]:
            rec.events.append((_epoch_minute(c) * 60 + int(c[17:19]), "connected", ""))
    return rec


def recording_candles(rec: Recording) -> dict[int, Candle]:
    """Trade-derived 1m candles; minutes whose open/close are unknown are left out of OHLC checks."""
    out: dict[int, Candle] = {}
    for m, (_n, vol, o, h, lo, c) in rec.trades.items():
        if o is None or c is None:
            continue
        out[m] = (
            Decimal(repr(o)),
            Decimal(repr(h)),
            Decimal(repr(lo)),
            Decimal(repr(c)),
            Decimal(repr(round(vol, 8))),
        )
    return out


def load_notices(path: Path) -> list[dict[str, str]]:
    with path.open() as f:
        return list(csv.DictReader(f, delimiter="|"))


def utc_date(em: int) -> date:
    return datetime.fromtimestamp(em * 60, UTC).date()
