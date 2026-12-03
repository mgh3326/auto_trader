"""Watch the P4 pilot's evaluation slots and alert when one is missed (hk 8361).

Reads ``review.binance_usdm_pilot_events`` (SELECT only) and checks the last
completed 15-minute slot. A slot ``S`` is complete ``WINDOW + COMMIT_GRACE``
after it starts; the runner must have journaled an ``assessment`` row created
inside ``[S, S + WINDOW)``. A miss at a 4h close slot (00/04/08/12/16/20 UTC
:00) alerts once, at once. Any other miss is only counted and reported once per
hour. Any ``exit_assessment_incomplete`` row since the previous check alerts
once per row.

Alerts go to the ops Discord webhook (``discord_webhook_alerts``), best effort
and fail-open: a failed or slow webhook never changes the exit code. Undelivered
alerts stay in a bounded outbox in the state file and are retried on later runs
until they are older than ``OUTBOX_MAX_AGE``. The only exit code 1 is a failed
read of the journal (one ``unreadable`` alert per outage).

Known limitation (operator decision, ESC 746511 answer B): a manual
``manage-only`` run writes the same income snapshot as a full run, so it counts
as evaluating its slot even though entry decisions were skipped. Scheduled runs
are ``run-once``; manage-only is manual and rare. Fixing this needs a pilot-side
marker, which this watch does not do (no P4 change).

Nothing here touches the broker, an order or any trading state. The state file
is passed on the command line; there is no database table of its own. The
emitter runs only when ``P4_EVALUATION_WATCH_ALERT_ENABLED`` is exactly
``true``; otherwise it exits 0 without reading the database or writing state.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.discord_transport import send_discord_embed_single

logger = logging.getLogger(__name__)

GATE_ENV = "P4_EVALUATION_WATCH_ALERT_ENABLED"
DEFAULT_DATABASE_URL_ENV = "DATABASE_URL"
SLOT = dt.timedelta(minutes=15)
WINDOW = dt.timedelta(minutes=10)
COMMIT_GRACE = dt.timedelta(minutes=3)
FIRST_RUN_LOOKBACK = dt.timedelta(minutes=15)
INCOMPLETE_LOOKBACK = dt.timedelta(hours=1)
HOURLY = dt.timedelta(hours=1)
OUTBOX_MAX_AGE = dt.timedelta(hours=6)
DEDUPE_RETENTION = dt.timedelta(hours=48)
MAX_SLOTS_PER_RUN = 96
SEND_TIMEOUT_SECONDS = 5.0
FOUR_HOUR_CLOSE_HOURS = frozenset({0, 4, 8, 12, 16, 20})
OPERATOR_ACTION = (
    "hk 8229(Dagu 드롭) 와 P4 러너 창을 확인한다. 러너가 살아 있는지 먼저 본다."
)

# A slot counts as evaluated when the runner journaled any row for it. Income
# snapshots (``assessment``) are written at the end of a full run; a run that
# sends an exit returns before that snapshot but always journals a ``claim``
# (and ``outcome``/``dispatch``/``exit_due``) first. ``kill`` is excluded: an
# operator kill is not evidence that the runner processed the slot.
EVIDENCE_SQL = text(
    "SELECT created_at FROM review.binance_usdm_pilot_events "
    "WHERE kind IN ('assessment', 'claim', 'dispatch', 'outcome', 'exit_due') "
    "AND created_at >= :start AND created_at < :end "
    "ORDER BY created_at"
)
INCOMPLETE_SQL = text(
    "SELECT event_key, created_at, details ->> 'symbol' AS symbol "
    "FROM review.binance_usdm_pilot_events "
    "WHERE kind = 'assessment' "
    "AND details ->> 'reason' = 'exit_assessment_incomplete' "
    "AND created_at >= :since ORDER BY created_at"
)

_TITLES = {
    "missed_4h_close": "🚨 P4 평가 누락: 4h 봉 마감 슬롯",
    "exit_assessment_incomplete": "🚨 P4 청산 평가 불완전",
    "missed_summary": "P4 평가 누락 요약 (4h 마감 외, 1시간 집계)",
    "unreadable": "🚨 P4 평가 감시: 저널 읽기 실패",
}


def _utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        raise ValueError("naive datetime")
    return value.astimezone(dt.UTC)


def _parse(value: str) -> dt.datetime:
    return _utc(dt.datetime.fromisoformat(value))


def floor_slot(moment: dt.datetime) -> dt.datetime:
    moment = _utc(moment)
    return moment.replace(minute=(moment.minute // 15) * 15, second=0, microsecond=0)


def last_complete_slot(now: dt.datetime) -> dt.datetime:
    """Latest slot whose window and commit grace have both passed."""
    return floor_slot(_utc(now) - WINDOW - COMMIT_GRACE)


def is_four_hour_close(slot: dt.datetime) -> bool:
    slot = _utc(slot)
    return slot.minute == 0 and slot.hour in FOUR_HOUR_CLOSE_HOURS


def slots_to_evaluate(
    checked_through: str | None, last: dt.datetime
) -> list[dt.datetime]:
    """Oldest unevaluated slots, at most MAX_SLOTS_PER_RUN, up to ``last``.

    The first run (no progress recorded) checks only ``last``. Later runs take
    the oldest pending slots first, so a backlog is worked off in order and no
    slot is skipped.
    """
    if checked_through is None:
        return [last]
    first = _parse(checked_through) + SLOT
    if first > last:
        return []
    slots: list[dt.datetime] = []
    cursor = first
    while cursor <= last and len(slots) < MAX_SLOTS_PER_RUN:
        slots.append(cursor)
        cursor += SLOT
    return slots


def slot_is_missed(slot: dt.datetime, evidence_times: Sequence[dt.datetime]) -> bool:
    return not any(slot <= moment < slot + WINDOW for moment in evidence_times)


@dataclass(frozen=True)
class IncompleteRow:
    event_key: str
    created_at: dt.datetime
    symbol: str | None


@dataclass(frozen=True)
class ReadResult:
    evidence_times: tuple[dt.datetime, ...]
    incomplete: tuple[IncompleteRow, ...]


Reader = Callable[..., Awaitable[ReadResult]]


async def read_journal(
    database_url: str,
    *,
    assess_start: dt.datetime | None,
    assess_end: dt.datetime | None,
    incomplete_since: dt.datetime,
) -> ReadResult:
    """One READ ONLY transaction with an 8 s statement timeout; SELECT only."""
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as conn:
            async with conn.begin():
                await conn.execute(text("SET TRANSACTION READ ONLY"))
                await conn.execute(text("SET LOCAL statement_timeout = '8s'"))
                times: tuple[dt.datetime, ...] = ()
                if assess_start is not None and assess_end is not None:
                    rows = (
                        await conn.execute(
                            EVIDENCE_SQL, {"start": assess_start, "end": assess_end}
                        )
                    ).scalars()
                    times = tuple(_utc(value) for value in rows)
                incomplete_rows = (
                    await conn.execute(INCOMPLETE_SQL, {"since": incomplete_since})
                ).mappings()
                incomplete = tuple(
                    IncompleteRow(
                        event_key=str(row["event_key"]),
                        created_at=_utc(row["created_at"]),
                        symbol=row["symbol"],
                    )
                    for row in incomplete_rows
                )
        return ReadResult(evidence_times=times, incomplete=incomplete)
    finally:
        await engine.dispose()


@dataclass
class WatchState:
    checked_through: str | None = None
    last_check_at: str | None = None
    unreadable_since: str | None = None
    watch_started_at: str | None = None
    pending_misses: int = 0
    misses_reported_at: str | None = None
    outbox: list[dict[str, Any]] = field(default_factory=list)
    enqueued: dict[str, str] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "checked_through": self.checked_through,
            "last_check_at": self.last_check_at,
            "unreadable_since": self.unreadable_since,
            "watch_started_at": self.watch_started_at,
            "pending_misses": self.pending_misses,
            "misses_reported_at": self.misses_reported_at,
            "outbox": self.outbox,
            "enqueued": self.enqueued,
        }

    @classmethod
    def from_json(cls, data: Any) -> WatchState:
        if not isinstance(data, dict):
            raise ValueError("state is not an object")
        for key in (
            "checked_through",
            "last_check_at",
            "unreadable_since",
            "misses_reported_at",
            "watch_started_at",
        ):
            if data.get(key) is not None and not isinstance(data[key], str):
                raise ValueError(f"{key} is not a string")
        pending = data.get("pending_misses", 0)
        if not isinstance(pending, int) or isinstance(pending, bool) or pending < 0:
            raise ValueError("pending_misses is invalid")
        outbox = data.get("outbox", [])
        enqueued = data.get("enqueued", {})
        if not isinstance(outbox, list) or not all(isinstance(i, dict) for i in outbox):
            raise ValueError("outbox is invalid")
        if not isinstance(enqueued, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in enqueued.items()
        ):
            raise ValueError("enqueued is invalid")
        return cls(
            checked_through=data.get("checked_through"),
            last_check_at=data.get("last_check_at"),
            unreadable_since=data.get("unreadable_since"),
            watch_started_at=data.get("watch_started_at"),
            pending_misses=pending,
            misses_reported_at=data.get("misses_reported_at"),
            outbox=outbox,
            enqueued=enqueued,
        )


def load_state(path: Path) -> tuple[WatchState, str | None]:
    if not path.exists():
        return WatchState(), None
    try:
        return WatchState.from_json(json.loads(path.read_text(encoding="utf-8"))), None
    except (OSError, ValueError, TypeError):
        return WatchState(), "state_reset"


def save_state(path: Path, state: WatchState) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state.to_json(), sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def enqueue(
    state: WatchState,
    item_id: str,
    kind: str,
    lines: Sequence[tuple[str, str]],
    now: dt.datetime,
) -> bool:
    if item_id in state.enqueued:
        return False
    state.enqueued[item_id] = now.isoformat()
    state.outbox.append(
        {
            "id": item_id,
            "kind": kind,
            "lines": [[name, value] for name, value in lines],
            "created_at": now.isoformat(),
        }
    )
    return True


def build_embed(item: Mapping[str, Any]) -> dict[str, Any]:
    kind = str(item["kind"])
    failure = kind != "missed_summary"
    fields = [{"name": "kind", "value": kind, "inline": True}]
    for name, value in item["lines"]:
        fields.append({"name": str(name), "value": str(value)[:1000], "inline": False})
    fields.append(
        {"name": "operator_action", "value": OPERATOR_ACTION, "inline": False}
    )
    return {
        "title": _TITLES.get(kind, kind),
        "color": 0xE74C3C if failure else 0x3498DB,
        "fields": fields,
    }


class AlertChannel:
    """The ops Discord channel. Every failure returns False; nothing raises."""

    def __init__(self, webhook_url: str | None) -> None:
        self._webhook_url = webhook_url

    async def send(self, embed: dict[str, Any]) -> bool:
        if not self._webhook_url:
            return False
        try:
            async with httpx.AsyncClient(
                timeout=SEND_TIMEOUT_SECONDS, follow_redirects=False
            ) as client:
                return await send_discord_embed_single(
                    http_client=client, webhook_url=self._webhook_url, embed=embed
                )
        except Exception:  # noqa: BLE001 - alerts are fail-open
            return False


def build_default_channel() -> AlertChannel:
    from app.core.config import settings

    return AlertChannel(settings.discord_webhook_alerts)


async def _flush(state: WatchState, channel: Any, now: dt.datetime) -> tuple[int, int]:
    kept: list[dict[str, Any]] = []
    delivered = 0
    dropped = 0
    for item in state.outbox:
        if now - _parse(str(item["created_at"])) > OUTBOX_MAX_AGE:
            dropped += 1
            continue
        try:
            ok = bool(await channel.send(build_embed(item)))
        except Exception:  # noqa: BLE001 - a broken channel must not change the exit code
            ok = False
        if ok:
            delivered += 1
        else:
            kept.append(item)
    state.outbox = kept
    return delivered, dropped


def _prune(state: WatchState, now: dt.datetime) -> None:
    state.enqueued = {
        key: value
        for key, value in state.enqueued.items()
        if now - _parse(value) <= DEDUPE_RETENTION
    }


async def watch_once(
    *,
    now: dt.datetime,
    state: WatchState,
    reader: Reader,
    channel: Any,
) -> tuple[WatchState, int, dict[str, Any]]:
    now = _utc(now)
    last = last_complete_slot(now)
    slots = slots_to_evaluate(state.checked_through, last)
    if state.last_check_at is not None:
        incomplete_since = _parse(state.last_check_at) - INCOMPLETE_LOOKBACK
    elif state.watch_started_at is not None:
        incomplete_since = _parse(state.watch_started_at) - FIRST_RUN_LOOKBACK
    else:
        # The first attempt fixes the boundary, even if its read fails, so rows
        # written during an outage are still found once the journal is readable.
        state.watch_started_at = now.isoformat()
        incomplete_since = now - FIRST_RUN_LOOKBACK
    assess_start = slots[0] if slots else None
    assess_end = slots[-1] + WINDOW if slots else None

    try:
        result = await reader(
            assess_start=assess_start,
            assess_end=assess_end,
            incomplete_since=incomplete_since,
        )
    except Exception as exc:  # noqa: BLE001 - a failed read is reported, not raised
        if state.unreadable_since is None:
            state.unreadable_since = now.isoformat()
            enqueue(
                state,
                f"unreadable:{state.unreadable_since}",
                "unreadable",
                [("error_class", type(exc).__name__)],
                now,
            )
        _prune(state, now)
        delivered, dropped = await _flush(state, channel, now)
        return (
            state,
            1,
            {
                "status": "unreadable",
                "error_class": type(exc).__name__,
                "delivered": delivered,
                "dropped": dropped,
            },
        )

    state.unreadable_since = None
    missed_4h: list[str] = []
    missed_other = 0
    for slot in slots:
        if not slot_is_missed(slot, result.evidence_times):
            continue
        if is_four_hour_close(slot):
            enqueue(
                state,
                f"slot:{slot.isoformat()}",
                "missed_4h_close",
                [("slot_utc", slot.strftime("%Y-%m-%d %H:%M"))],
                now,
            )
            missed_4h.append(slot.isoformat())
        else:
            state.pending_misses += 1
            missed_other += 1
    if slots:
        state.checked_through = slots[-1].isoformat()

    if state.pending_misses and (
        state.misses_reported_at is None
        or now - _parse(state.misses_reported_at) >= HOURLY
    ):
        enqueue(
            state,
            f"misses:{now.isoformat()}",
            "missed_summary",
            [("missed_non_4h_slots", str(state.pending_misses))],
            now,
        )
        state.pending_misses = 0
        state.misses_reported_at = now.isoformat()

    new_incomplete = []
    for row in result.incomplete:
        marker = f"incomplete-row:{row.event_key}"
        if marker in state.enqueued:
            continue
        state.enqueued[marker] = now.isoformat()
        new_incomplete.append(row)
    if new_incomplete:
        symbols = ", ".join(sorted({row.symbol or "-" for row in new_incomplete}))
        enqueue(
            state,
            f"incomplete:{now.isoformat()}",
            "exit_assessment_incomplete",
            [
                ("rows", str(len(new_incomplete))),
                ("symbols", symbols),
                ("first_created_at", new_incomplete[0].created_at.isoformat()),
            ],
            now,
        )

    state.last_check_at = now.isoformat()
    _prune(state, now)
    delivered, dropped = await _flush(state, channel, now)
    summary = {
        "status": "ok",
        "last_slot": last.isoformat(),
        "evaluated_slots": len(slots),
        "missed_4h_close": missed_4h,
        "missed_non_4h_slots": missed_other,
        "exit_incomplete_new": len(new_incomplete),
        "delivered": delivered,
        "dropped": dropped,
    }
    return state, 0, summary


def _database_reader(database_url: str) -> Reader:
    async def reader(**kwargs: Any) -> ReadResult:
        return await read_journal(database_url, **kwargs)

    return reader


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    now: dt.datetime | None = None,
    channel: Any = None,
    reader: Reader | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--state-file",
        required=True,
        type=Path,
        help="JSON state file in a writable directory (created on first run).",
    )
    parser.add_argument(
        "--database-url-env",
        default=DEFAULT_DATABASE_URL_ENV,
        help="Name of the variable holding the database URL (never printed).",
    )
    args = parser.parse_args(argv)
    env = os.environ if environ is None else environ
    if env.get(GATE_ENV) != "true":
        print(json.dumps({"status": "gate_off", "gate_env": GATE_ENV}, sort_keys=True))
        return 0

    when = dt.datetime.now(dt.UTC) if now is None else _utc(now)
    state, note = load_state(args.state_file)
    if reader is None:
        database_url = env.get(args.database_url_env, "")

        async def _missing(**_: Any) -> ReadResult:
            raise RuntimeError("missing_database_url")

        reader = _database_reader(database_url) if database_url else _missing
    alerts = channel if channel is not None else build_default_channel()

    state, code, summary = asyncio.run(
        watch_once(now=when, state=state, reader=reader, channel=alerts)
    )
    try:
        save_state(args.state_file, state)
    except OSError as exc:
        print(f"state not saved: {type(exc).__name__}", file=sys.stderr)
    if note is not None:
        summary["state"] = note
    print(json.dumps(summary, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
