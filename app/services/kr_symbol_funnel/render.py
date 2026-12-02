"""Shared presentation of the funnel rows: the verdict summary and markdown."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from app.services.kr_symbol_funnel.vocabulary import STAGES, VERDICT


def summary(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """One line per (symbol, session): the verdict and where it stopped."""
    return [
        {
            "symbol": r["symbol"],
            "date": r["date"],
            "session": r["session"],
            "state": r["state"],
            "reason": r["reason"],
            "blocking_stage": r["detail"].get("blocking_stage"),
            "missing_source": r["missing_source"],
        }
        for r in rows
        if r["stage"] == VERDICT
    ]


def payload(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The body both the CLI (json) and the MCP tool return, row for row."""
    return {"rows": list(rows), "summary": summary(rows)}


def _cell(value: Any) -> str:
    return "-" if value in (None, "") else str(value).replace("|", "/")


def _table(headers: Sequence[str], body: Sequence[Sequence[Any]]) -> str:
    out = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    out += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in body]
    return "\n".join(out)


_EVIDENCE_KEYS = (
    "rank",
    "plan_state",
    "reason_code",
    "outcome",
    "touched_at",
    "receipt_lag_seconds",
    "pending_news",
    "unavailable",
    "exclusion",
    "rows",
)


def _short(row: dict[str, Any]) -> str:
    if row["missing_source"]:
        return f"missing: {row['missing_source']}"
    detail = row["detail"]
    parts = [
        f"{k}={detail[k]}"
        for k in _EVIDENCE_KEYS
        if detail.get(k) not in (None, [], "")
    ]
    return ", ".join(parts)


def markdown(rows: Sequence[dict[str, Any]]) -> str:
    out = ["### Verdict per symbol and session"]
    out.append(
        _table(
            (
                "symbol",
                "date",
                "session",
                "state",
                "reason",
                "stopped at",
                "missing source",
            ),
            [
                (
                    s["symbol"],
                    s["date"],
                    s["session"],
                    s["state"],
                    s["reason"],
                    s["blocking_stage"],
                    s["missing_source"],
                )
                for s in summary(rows)
            ],
        )
    )
    for symbol in dict.fromkeys(r["symbol"] for r in rows):
        out.append(f"\n### {symbol}")
        body = [
            (
                f"{r['date']} {r['session']}",
                r["stage"],
                r["state"],
                r["reason"],
                (r["known_at"] or "")[5:19].replace("T", " "),
                _short(r),
            )
            for r in rows
            if r["symbol"] == symbol and (r["stage"] in STAGES or r["stage"] == VERDICT)
        ]
        out.append(
            _table(
                ("session", "stage", "state", "reason", "known (KST)", "evidence"),
                body,
            )
        )
    return "\n".join(out) + "\n"


def as_json(rows: Sequence[dict[str, Any]]) -> str:
    return json.dumps(payload(rows), ensure_ascii=False, indent=2, default=str)
