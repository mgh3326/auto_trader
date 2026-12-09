"""Read-only SQL for what AT had stored around 2026-12-05 (hk 8591).

Every statement is a single ``SELECT`` that returns one JSON array, run inside
``BEGIN READ ONLY`` on the pi database over ``ssh``. The text lives here so the
pull can be repeated and reviewed; this module never opens a database driver
and the guard below refuses anything that is not a plain SELECT/WITH.

Window: 2026-12-05 00:00 KST .. 2026-12-07 00:00 KST for rows keyed by time;
plan lineage starts 2026-12-03 so the first stored version is visible.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from collections.abc import Callable

WINDOW_FROM = "2026-12-04T15:00:00Z"  # 12-05 00:00 KST
WINDOW_TO = "2026-12-06T15:00:00Z"  # 12-07 00:00 KST
LINEAGE_FROM = "2026-12-02T15:00:00Z"  # 12-03 00:00 KST

_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|truncate|drop|alter|create|grant|revoke|copy|call|"
    r"do|vacuum|reindex|cluster|lock|set|reset|listen|notify|execute|prepare)\b",
    re.IGNORECASE,
)


class UnsafeSql(ValueError):
    pass


def check_select(sql: str) -> str:
    """Return ``sql`` if it is one read-only SELECT/WITH statement, else raise."""
    text = re.sub(r"--[^\n]*", "", sql).strip().rstrip(";").strip()
    if ";" in text:
        raise UnsafeSql("more than one statement")
    if not re.match(r"(?is)^(select|with)\b", text):
        raise UnsafeSql("not a SELECT")
    # literals may contain words like 'set'; strip quoted text before the scan
    bare = re.sub(r"'(?:[^']|'')*'", "''", text)
    hit = _FORBIDDEN.search(bare)
    if hit:
        raise UnsafeSql(f"forbidden word {hit.group(0)!r}")
    return text


def _wrap(sql: str) -> str:
    return f"SELECT coalesce(jsonb_agg(to_jsonb(t)), '[]'::jsonb) FROM ({check_select(sql)}) t"


QUERIES: dict[str, str] = {
    "level_plans": f"""
        SELECT p.id, p.batch_id, b.observed_at AS batch_observed_at,
               b.cutoff_at AS batch_cutoff_at, b.created_at AS batch_created_at,
               p.created_at, p.plan_version, p.state, p.reason_code, p.reason_detail,
               p.rationale_codes, p.side, p.rule_version, p.buy_limit_price,
               p.buy_max_price, p.sell_target_price, p.stop_price, p.invalidation_price,
               p.quantity, p.notional, p.valid_until, p.data_cutoff, p.last_bar_at,
               p.support_price, p.resistance_price, p.atr, p.mock_only, p.account_type,
               p.scoring_run_id, p.trigger_kind, p.trigger_params, p.price_method,
               p.price_lower, p.price_upper
        FROM public.level_plan_batches b JOIN public.level_plans p ON p.batch_id = b.id
        WHERE b.market = 'upbit' AND p.market = 'upbit' AND p.symbol = 'KRW-BTC'
          AND b.observed_at BETWEEN '{LINEAGE_FROM}' AND '{WINDOW_TO}'
        ORDER BY b.observed_at, p.id""",
    "scoring_runs": f"""
        SELECT id, cutoff_at, stored_at, session,
               payload->'board_states' AS board_states,
               (SELECT jsonb_agg(x) FROM jsonb_array_elements(coalesce(payload->'buy','[]'::jsonb)) x
                 WHERE x->>'symbol' IN ('KRW-BTC','BTC')) AS btc_buy_rows,
               (SELECT jsonb_agg(x) FROM jsonb_array_elements(coalesce(payload->'sell','[]'::jsonb)) x
                 WHERE x->>'symbol' IN ('KRW-BTC','BTC')) AS btc_sell_rows
        FROM review.candidate_scoring_runs
        WHERE market = 'upbit' AND (cutoff_at BETWEEN '{WINDOW_FROM}' AND '{WINDOW_TO}'
                                    OR stored_at BETWEEN '{WINDOW_FROM}' AND '{WINDOW_TO}')
        ORDER BY cutoff_at, stored_at, id""",
    "exec_candidate_snapshots": f"""
        SELECT s.id, s.observed_at, s.anchor_at, s.created_at, r.executable, r.reasons,
               r.spread_bp, r.book_received_at, r.market_event_state,
               r.payload->'book' AS book, r.deposit_withdrawal
        FROM public.upbit_exec_candidate_snapshots s
        JOIN public.upbit_exec_candidate_rows r ON r.snapshot_id = s.id
        WHERE r.market = 'KRW-BTC'
          AND s.observed_at BETWEEN '{WINDOW_FROM}' AND '{WINDOW_TO}'
        ORDER BY s.observed_at, s.id""",
    "holdings": f"""
        SELECT id, observed_at, created_at, holdings, reasons
        FROM review.candidate_scoring_holdings
        WHERE market = 'crypto' AND broker = 'upbit'
          AND observed_at BETWEEN '{WINDOW_FROM}' AND '{WINDOW_TO}'
        ORDER BY observed_at, id""",
    "notices": f"""
        SELECT id, symbol, title, source_event_id, provider_created_at,
               provider_updated_at, first_received_at,
               raw_payload_json->>'notice_kind' AS notice_kind
        FROM public.market_events WHERE source = 'upbit_notice'
          AND (symbol IN ('BTC','KRW-BTC') OR symbol IS NULL OR 'BTC' = ANY(symbols))
          AND first_received_at BETWEEN '{WINDOW_FROM}' AND '{WINDOW_TO}'
        ORDER BY first_received_at, id""",
    "live_orders": f"""
        SELECT id, created_at, updated_at, trade_date, order_time, reconciled_at, order_no, side,
               quantity, price, amount, status, lifecycle_state, reason, correlation_id,
               filled_qty, avg_fill_price
        FROM review.live_order_ledger WHERE broker = 'upbit' AND market = 'crypto'
          AND (market_symbol = 'KRW-BTC'
               OR (market_symbol IS NULL AND symbol IN ('BTC','KRW-BTC')))
          AND (created_at BETWEEN '{WINDOW_FROM}' AND '{WINDOW_TO}'
               OR reconciled_at BETWEEN '{WINDOW_FROM}' AND '{WINDOW_TO}')
        ORDER BY created_at, id""",
    "proposals": f"""
        SELECT p.id, p.proposal_id, p.created_at, p.updated_at, p.side, p.lifecycle_state,
               p.void_reason, p.thesis, r.rung_index, r.quantity, r.limit_price,
               r.state AS rung_state, r.void_reason AS rung_void_reason,
               r.created_at AS rung_created_at, r.updated_at AS rung_updated_at
        FROM review.order_proposals p
        LEFT JOIN review.order_proposal_rungs r ON r.proposal_pk = p.id
        WHERE p.market = 'crypto' AND p.account_mode = 'upbit'
          AND p.symbol IN ('BTC','KRW-BTC')
          AND (p.created_at BETWEEN '{WINDOW_FROM}' AND '{WINDOW_TO}'
               OR p.updated_at BETWEEN '{WINDOW_FROM}' AND '{WINDOW_TO}')
        ORDER BY p.created_at, p.id, r.rung_index""",
    "pilot_events": f"""
        SELECT e.id, e.occurred_at, e.event - 'account_ref' AS event
        FROM public.upbit_execution_pilot_events e
        WHERE e.occurred_at BETWEEN '{WINDOW_FROM}' AND '{WINDOW_TO}'
          AND e.event->>'market' = 'KRW-BTC'
        ORDER BY e.occurred_at, e.id""",
    "candles_1m": f"""
        SELECT c.time, c.open, c.high, c.low, c.close, c.source,
               c.source_event_at, c.ingested_at
        FROM public.crypto_candles_1m c
        JOIN public.crypto_instruments i ON i.id = c.instrument_id
        WHERE i.venue = 'upbit' AND i.product = 'spot' AND i.venue_symbol = 'KRW-BTC'
          AND c.time >= '2026-12-05T03:00:00Z' AND c.time < '{WINDOW_TO}' AND c.is_closed
        ORDER BY c.time""",
    "minute_coverage": f"""
        SELECT * FROM public.upbit_minute_collection_coverage
        WHERE market = 'KRW-BTC'
          AND coalesce(covered_until, now()) >= '{WINDOW_FROM}'
        ORDER BY 1""",
}

Runner = Callable[[str], str]


def ssh_runner(host: str = "pi") -> Runner:
    """Run one wrapped SELECT inside ``BEGIN READ ONLY`` over ssh; return stdout."""

    def run(sql: str) -> str:
        script = (
            "BEGIN READ ONLY;\nSET statement_timeout='60s';\n"
            + _wrap(sql)
            + ";\nCOMMIT;\n"
        )
        remote = (
            "docker exec -i -u postgres at-pg psql -p 25432 -d auto_trader -X -A -t -q"
        )
        proc = subprocess.run(  # noqa: S603
            ["ssh", "-o", "BatchMode=yes", host, remote],  # noqa: S607
            input=script,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"ssh/psql failed rc={proc.returncode}: {shlex.quote(proc.stderr[-300:])}"
            )
        return proc.stdout

    return run


def parse_json_output(stdout: str) -> list[dict]:
    """psql ``-t`` output of a ``BEGIN``/``SET``/query/``COMMIT`` script: the JSON line."""
    for line in stdout.splitlines():
        line = line.strip()
        if line.startswith("["):
            data = json.loads(line)
            if not isinstance(data, list):
                raise ValueError("query did not return a JSON array")
            return data
    raise ValueError("no JSON array in psql output")


def pull(run: Runner, names: list[str] | None = None) -> dict[str, list[dict] | str]:
    """Run each named query; a source that does not exist is recorded as a gap."""
    out: dict[str, list[dict] | str] = {}
    for name in names or list(QUERIES):
        try:
            out[name] = parse_json_output(run(QUERIES[name]))
        except RuntimeError as exc:
            out[name] = f"unavailable: {exc}"
    return out
