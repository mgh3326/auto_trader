"""Small coverage and cross-venue calculations over captured raw responses."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import zipfile
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _artifact_path(root: Path, relative: str) -> Path:
    resolved_root = root.resolve()
    path = (resolved_root / relative).resolve()
    if not path.is_relative_to(resolved_root):
        raise ValueError(f"artifact path escapes capture root: {relative}")
    return path


def _rows(payload: Any, provider: str, series: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        data = payload.get("data", payload)
        if isinstance(data, list):
            if provider == "okx" and series == "open_interest":
                return [
                    row if isinstance(row, dict) else {"ts": row[0], "oi": row[1]}
                    for row in data
                    if isinstance(row, dict) or isinstance(row, list) and len(row) >= 2
                ]
            return [row for row in data if isinstance(row, dict)]
        if isinstance(data, dict):
            for key in ("list", "resultList", "items"):
                value = data.get(key)
                if isinstance(value, list):
                    return [row for row in value if isinstance(row, dict)]
            if "bids" in data or "asks" in data:
                return [data]
    return []


def _time(row: dict[str, Any]) -> int | None:
    for key in (
        "ts",
        "T",
        "E",
        "time",
        "fundingTime",
        "fundingTimeTimestamp",
        "fundingRateTimestamp",
        "timestamp",
    ):
        value = row.get(key)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
    return None


def _number(row: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        value = row.get(key)
        if value is not None:
            try:
                number = float(value)
                return number if math.isfinite(number) else None
            except (TypeError, ValueError):
                continue
    return None


def _series(
    root: Path,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    manifest = root / "manifest.jsonl"
    if not manifest.exists():
        raise ValueError(f"no capture manifest at {manifest}")
    loaded: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for line in manifest.read_text(encoding="utf-8").splitlines():
        item = json.loads(line)
        path = _artifact_path(root, item["path"])
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != item["sha256"]:
            raise ValueError(f"checksum mismatch: {item['path']}")
        rows = _rows(json.loads(body), item["provider"], item["series"])
        artifact_start = item.get("requested_start_ms")
        artifact_end = item.get("requested_end_ms")
        lower = max(start_ms or artifact_start or 0, artifact_start or 0)
        upper = min(end_ms or artifact_end or 2**63, artifact_end or 2**63)
        if (
            start_ms is not None
            or end_ms is not None
            or isinstance(artifact_start, int)
            and isinstance(artifact_end, int)
        ):
            rows = [
                row
                for row in rows
                if (stamp := _time(row)) is not None and lower <= stamp < upper
            ]
        loaded[(item["provider"], item["symbol"], item["series"])].extend(rows)
    archive_manifest = root / "binance" / "manifest.jsonl"
    if archive_manifest.exists():
        for line in archive_manifest.read_text(encoding="utf-8").splitlines():
            item = json.loads(line)
            if item.get("kind") != "fundingRate" or item.get("symbol") not in {
                "BTCUSDT",
                "ETHUSDT",
            }:
                continue
            path = _artifact_path(root, item["path"])
            body = path.read_bytes()
            if hashlib.sha256(body).hexdigest() != item["sha256"]:
                raise ValueError(f"checksum mismatch: {item['path']}")
            archive_rows: list[dict[str, Any]] = []
            try:
                with zipfile.ZipFile(io.BytesIO(body)) as archive:
                    for name in sorted(
                        n for n in archive.namelist() if n.endswith(".csv")
                    ):
                        with archive.open(name) as stream:
                            for row in csv.reader(
                                io.TextIOWrapper(stream, encoding="utf-8")
                            ):
                                if len(row) >= 3 and row[0].strip().isdigit():
                                    archive_rows.append(
                                        {
                                            "fundingTime": int(row[0]),
                                            "fundingRate": row[2],
                                        }
                                    )
            except (zipfile.BadZipFile, UnicodeDecodeError) as exc:
                raise ValueError(
                    f"invalid Binance funding archive: {item['path']}"
                ) from exc
            if start_ms is not None or end_ms is not None:
                lower, upper = start_ms or 0, end_ms or 2**63
                archive_rows = [
                    row for row in archive_rows if lower <= row["fundingTime"] < upper
                ]
            symbol = item["symbol"][:-4]
            loaded[("binance", symbol, "funding")].extend(archive_rows)
    for rows in loaded.values():
        rows.sort(key=lambda row: _time(row) or 0)
        # Overlapping manually requested windows are common; retain the last
        # published observation for a venue/event timestamp only once.
        by_time: dict[int, dict[str, Any]] = {}
        untimed: list[dict[str, Any]] = []
        for row in rows:
            stamp = _time(row)
            if stamp is None:
                untimed.append(row)
            else:
                by_time[stamp] = row
        rows[:] = [by_time[stamp] for stamp in sorted(by_time)] + untimed
    return loaded


def _gap_stats(rows: list[dict[str, Any]], series: str) -> dict[str, int | None]:
    times = sorted({stamp for row in rows if (stamp := _time(row)) is not None})
    gaps = [right - left for left, right in zip(times, times[1:], strict=False)]
    threshold_ms = {
        "trades": 60_000,
        "funding": 12 * 60 * 60 * 1000,
        "open_interest": 90 * 60 * 1000,
    }.get(series, 0)
    return {
        "records": len(rows),
        "timestamped_records": len(times),
        "distinct_timestamps": len(times),
        "first_timestamp_ms": times[0] if times else None,
        "last_timestamp_ms": times[-1] if times else None,
        "max_gap_ms": max(gaps) if gaps else None,
        "gap_threshold_ms": threshold_ms,
        "gaps_over_threshold": sum(gap > threshold_ms for gap in gaps)
        if threshold_ms
        else 0,
    }


def _book_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"snapshots": 0, "bid_levels": 0, "ask_levels": 0, "spread_bps": None}
    row = max(rows, key=lambda item: _time(item) or 0)
    bids, asks = row.get("bids", []), row.get("asks", [])
    try:
        best_bid = float(bids[0][0]) if bids else None
        best_ask = float(asks[0][0]) if asks else None
    except (TypeError, ValueError, IndexError):
        best_bid = best_ask = None
    spread = (
        (best_ask - best_bid) / ((best_ask + best_bid) / 2) * 10_000
        if best_bid and best_ask and best_ask >= best_bid
        else None
    )
    return {
        "snapshots": len(rows),
        "timestamp_ms": _time(row),
        "bid_levels": len(bids) if isinstance(bids, list) else 0,
        "ask_levels": len(asks) if isinstance(asks, list) else 0,
        "spread_bps": spread,
    }


def _funding_rows(rows: list[dict[str, Any]]) -> list[tuple[int, float]]:
    result = []
    for row in rows:
        stamp = _time(row)
        rate = _number(row, ("fundingRate", "lastFundingRate"))
        if stamp is not None and rate is not None:
            result.append((stamp, rate))
    return result


def _oi_rows(rows: list[dict[str, Any]]) -> list[tuple[int, float]]:
    result = []
    for row in rows:
        stamp = _time(row)
        value = _number(row, ("oi", "openInterest", "sumOpenInterest"))
        if stamp is not None and value is not None:
            result.append((stamp, value))
    return result


def _match(
    left: list[tuple[int, float]], right: list[tuple[int, float]], tolerance_ms: int
) -> list[tuple[float, float, int]]:
    output: list[tuple[float, float, int]] = []
    unused = set(range(len(right)))
    for left_ts, left_value in left:
        candidates = [(abs(left_ts - right[index][0]), index) for index in unused]
        if not candidates:
            break
        delta, index = min(candidates)
        if delta <= tolerance_ms:
            unused.remove(index)
            output.append((left_value, right[index][1], delta))
    return output


def _correlation(pairs: list[tuple[float, float]]) -> float | None:
    if len(pairs) < 2:
        return None
    xs, ys = zip(*pairs, strict=True)
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    cov = sum((x - mx) * (y - my) for x, y in pairs)
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    return cov / math.sqrt(vx * vy) if vx and vy else None


def analyze(
    root: str | Path,
    *,
    funding_tolerance_ms: int = 60_000,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> dict[str, Any]:
    """Return coverage, funding alignment, and hourly OI-change correlations."""
    data = _series(Path(root), start_ms, end_ms)
    coverage = {
        f"{provider}/{symbol}/{series}": (
            _book_stats(rows) if series == "book" else _gap_stats(rows, series)
        )
        for (provider, symbol, series), rows in sorted(data.items())
    }
    funding: dict[str, Any] = {}
    trade_windows: dict[str, Any] = {}
    oi_correlation: dict[str, Any] = {}
    spike_classification: dict[str, Any] = {}
    symbols = sorted({symbol for _, symbol, _ in data})
    for symbol in symbols:
        venues = sorted(
            {provider for provider, item_symbol, _ in data if item_symbol == symbol}
        )
        binance_funding = _funding_rows(data.get(("binance", symbol, "funding"), []))
        if binance_funding:
            spike_ts, spike_rate = max(binance_funding, key=lambda item: abs(item[1]))
            if abs(spike_rate) >= 0.001:
                compared: dict[str, Any] = {}
                for venue in ("okx", "bitget"):
                    aligned = _match(
                        [(spike_ts, spike_rate)],
                        _funding_rows(data.get((venue, symbol, "funding"), [])),
                        funding_tolerance_ms,
                    )
                    if aligned:
                        venue_rate = aligned[0][1]
                        compared[venue] = {
                            "funding_rate": venue_rate,
                            "same_sign": (venue_rate > 0) == (spike_rate > 0),
                            "magnitude_ratio": abs(venue_rate / spike_rate)
                            if spike_rate
                            else None,
                        }
                    else:
                        compared[venue] = None
                if all(compared.get(venue) is not None for venue in ("okx", "bitget")):
                    shared = all(
                        compared[venue]["same_sign"]
                        and compared[venue]["magnitude_ratio"] >= 0.5
                        for venue in ("okx", "bitget")
                    )
                    classification = (
                        "shared_across_venues"
                        if shared
                        else "binance_specific_in_sample"
                    )
                else:
                    classification = "insufficient_cross_venue_coverage"
                spike_classification[symbol] = {
                    "threshold_abs_rate": 0.001,
                    "timestamp_ms": spike_ts,
                    "binance_rate": spike_rate,
                    "venues": compared,
                    "classification": classification,
                }
            else:
                spike_classification[symbol] = {
                    "threshold_abs_rate": 0.001,
                    "maximum_abs_rate": abs(spike_rate),
                    "classification": "no_binance_spike_above_threshold",
                }
        for left_index, left_provider in enumerate(venues):
            for right_provider in venues[left_index + 1 :]:
                key = f"{symbol}/{left_provider}~{right_provider}"
                lt = sorted(
                    stamp
                    for row in data.get((left_provider, symbol, "trades"), [])
                    if (stamp := _time(row)) is not None
                )
                rt = sorted(
                    stamp
                    for row in data.get((right_provider, symbol, "trades"), [])
                    if (stamp := _time(row)) is not None
                )
                overlap_start = max(lt[0], rt[0]) if lt and rt else None
                overlap_end = min(lt[-1], rt[-1]) if lt and rt else None
                if (
                    overlap_start is not None
                    and overlap_end is not None
                    and overlap_start <= overlap_end
                ):
                    lrows = [
                        row
                        for row in data.get((left_provider, symbol, "trades"), [])
                        if (stamp := _time(row)) is not None
                        and overlap_start <= stamp <= overlap_end
                    ]
                    rrows = [
                        row
                        for row in data.get((right_provider, symbol, "trades"), [])
                        if (stamp := _time(row)) is not None
                        and overlap_start <= stamp <= overlap_end
                    ]
                    trade_windows[key] = {
                        "overlap_start_ms": overlap_start,
                        "overlap_end_ms": overlap_end,
                        "overlap_ms": overlap_end - overlap_start,
                        "left_records_in_overlap": len(lrows),
                        "right_records_in_overlap": len(rrows),
                        "left_max_gap_ms": _gap_stats(lrows, "trades")["max_gap_ms"],
                        "right_max_gap_ms": _gap_stats(rrows, "trades")["max_gap_ms"],
                    }
                else:
                    trade_windows[key] = {
                        "overlap_start_ms": None,
                        "overlap_end_ms": None,
                        "overlap_ms": 0,
                        "left_records_in_overlap": 0,
                        "right_records_in_overlap": 0,
                    }
                lf = _funding_rows(data.get((left_provider, symbol, "funding"), []))
                rf = _funding_rows(data.get((right_provider, symbol, "funding"), []))
                pairs = _match(lf, rf, funding_tolerance_ms)
                funding[key] = {
                    "left_records": len(lf),
                    "right_records": len(rf),
                    "matched": len(pairs),
                    "tolerance_ms": funding_tolerance_ms,
                    "mean_abs_rate_delta": sum(abs(a - b) for a, b, _ in pairs)
                    / len(pairs)
                    if pairs
                    else None,
                    "max_match_delta_ms": max(
                        (gap for _, _, gap in pairs), default=None
                    ),
                }
                lo = _oi_rows(data.get((left_provider, symbol, "open_interest"), []))
                ro = _oi_rows(data.get((right_provider, symbol, "open_interest"), []))
                matched = _match(lo, ro, 60 * 60 * 1000)
                oi_correlation[key] = {
                    "matched_levels": len(matched),
                    "delta_change_correlation": _correlation(
                        [
                            (
                                matched[index][0] - matched[index - 1][0],
                                matched[index][1] - matched[index - 1][1],
                            )
                            for index in range(1, len(matched))
                        ]
                    ),
                    "note": "level changes use nearest timestamps within one hour; unmatched observations are omitted, never zero-filled",
                }
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "analysis_start_ms": start_ms,
        "analysis_end_ms": end_ms,
        "funding_tolerance_ms": funding_tolerance_ms,
        "coverage": coverage,
        "funding_alignment": funding,
        "trade_window_overlap": trade_windows,
        "binance_spike_classification": spike_classification,
        "open_interest_change_correlation": oi_correlation,
        "scope_note": "Independent public-data comparison only; never use these series as Binance fills or P&L inputs.",
    }
