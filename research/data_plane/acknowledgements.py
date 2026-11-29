"""Acknowledged gaps: an operator's record that a due partition day was lost.

``acknowledge-gap`` appends one record to
``<root>/<dataset>/<market>/acknowledged_gaps.jsonl``. The file is append-only:
the tool never edits or removes a record, and re-acknowledging a day is a no-op
(the first record wins).

``health`` waives only a ``gap`` (a due day missing while a later day exists)
whose day has an acknowledgement; it reports the waiver as ``acknowledged_gap``
so it stays visible. Stale, corrupt, low-coverage and unacknowledged gaps still
fail. An acknowledgement never fills a day: it writes no partition, and every
reader enumerates recorded partitions only.

A day cannot be acknowledged when it already has a partition (recorded or
on disk, corrupt or not), when it is in the future, when its collection
deadline has not passed yet, or when it is not a session of the market's
calendar (a non-session day has no deadline, so it can never be a gap).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from research.us_universe.store import append_jsonl, read_jsonl

from .calendars import bar_available_at, is_partition_day, local_today
from .contract import DATASETS, market_datasets, market_spec
from .store import dataset_lock, manifest_records, partition_path

ACK_FILE = "acknowledged_gaps.jsonl"
ACK_SCHEMA = "data_plane_acknowledged_gap.v1"
REASON_CODES = ("host_outage", "scheduler_lost_slot", "provider_outage", "other")
REASON_TEXT_MAX = 200
ACTOR_MAX = 64

OUTCOME_ACKNOWLEDGED = "acknowledged"
OUTCOME_ALREADY = "already_acknowledged"


class AcknowledgementRefused(ValueError):
    """The day cannot be acknowledged; nothing was written."""


def acknowledgements_path(root: Path, dataset: str, market: str) -> Path:
    return root / dataset / market / ACK_FILE


def read_acknowledgements(
    root: Path, dataset: str, market: str
) -> dict[date, dict[str, Any]]:
    """Partition date -> its first (the only effective) acknowledgement record."""
    out: dict[date, dict[str, Any]] = {}
    for rec in read_jsonl(acknowledgements_path(root, dataset, market)):
        key = rec.get("partition_date")
        if not isinstance(key, str):
            continue
        try:
            day = date.fromisoformat(key)
        except ValueError:
            continue
        out.setdefault(day, rec)
    return out


def _clean_text(value: str, label: str, limit: int) -> str:
    text = value.strip()
    if not text:
        raise AcknowledgementRefused(f"{label} must not be empty")
    if len(text) > limit:
        raise AcknowledgementRefused(f"{label} must be at most {limit} characters")
    if any(ord(ch) < 32 for ch in text):
        raise AcknowledgementRefused(f"{label} must be a single line")
    return text


def acknowledge_gap(
    root: Path,
    *,
    market: str,
    dataset: str,
    day: date,
    reason_code: str,
    reason: str,
    actor: str,
    now: datetime,
    grace: timedelta,
) -> str:
    """Record that ``day`` of ``dataset``/``market`` is a known, unrecoverable gap.

    ``grace`` is the health check's grace: the collection deadline of ``day`` is
    ``bar_available_at(day) + grace``. Returns ``OUTCOME_ACKNOWLEDGED`` or
    ``OUTCOME_ALREADY``. Raises ``AcknowledgementRefused`` (a ``ValueError``)
    when the day may not be acknowledged; a refused call writes nothing.
    """
    market_spec(market)
    if dataset not in DATASETS:
        raise ValueError(f"unknown dataset {dataset!r}")
    if dataset not in market_datasets(market):
        raise ValueError(f"dataset {dataset!r} does not apply to {market}")
    if reason_code not in REASON_CODES:
        raise AcknowledgementRefused(
            f"reason code must be one of {', '.join(REASON_CODES)}"
        )
    reason_text = _clean_text(reason, "reason", REASON_TEXT_MAX)
    actor_name = _clean_text(actor, "actor", ACTOR_MAX)
    if now.tzinfo is None:
        raise ValueError("now must carry a UTC offset")

    if day > local_today(market, now):
        raise AcknowledgementRefused(f"{day} is in the future")
    if not is_partition_day(market, day):
        raise AcknowledgementRefused(
            f"{day} is not a session of the {market} calendar; it cannot be a gap"
        )
    deadline = bar_available_at(market, day) + grace
    if now < deadline:
        raise AcknowledgementRefused(
            f"{day} collection deadline has not passed (due at {deadline.isoformat()})"
        )

    with dataset_lock(root, dataset, market):
        if (
            day.isoformat() in manifest_records(root, dataset, market)
            or partition_path(root, dataset, market, day).exists()
        ):
            raise AcknowledgementRefused(
                f"{day} already has a partition; there is no gap to acknowledge"
            )
        if day in read_acknowledgements(root, dataset, market):
            return OUTCOME_ALREADY
        append_jsonl(
            acknowledgements_path(root, dataset, market),
            {
                "schema": ACK_SCHEMA,
                "market": market,
                "dataset": dataset,
                "partition_date": day.isoformat(),
                "reason_code": reason_code,
                "reason": reason_text,
                "actor": actor_name,
                "acknowledged_at": now.astimezone(UTC).isoformat(),
            },
        )
    return OUTCOME_ACKNOWLEDGED


def acknowledgement_view(rec: dict[str, Any]) -> dict[str, Any]:
    """The fields ``health`` reports for a waived gap."""
    return {
        "reason": rec.get("reason_code"),
        "reason_text": rec.get("reason"),
        "actor": rec.get("actor"),
        "acknowledged_at": rec.get("acknowledged_at"),
    }
