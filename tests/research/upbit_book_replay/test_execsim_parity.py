"""The replay's taker rule reproduces fillwire execsim -venue upbit (through).

``tests/fixtures/upbit_book_replay/`` holds a synthetic recording, three taker
intents (no re-quote, no slippage band) and the output of fillwire
``cmd/execsim`` at commit 8359ec894a95845fbde3a3a4227d846aa00597ff run as::

    execsim -venue upbit -intents intents.jsonl -books books.jsonl

With the queue rule off, the replay's ``taker_now`` episode must fill exactly
what execsim's ``through`` run filled: same times, quantities and prices.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from research.upbit_book_replay.records import decode_line, parse_time_ns
from research.upbit_book_replay.replay import MarketReplay

FIX = Path(__file__).resolve().parents[2] / "fixtures" / "upbit_book_replay"


def _golden() -> dict[str, list[tuple[int, Decimal, Decimal]]]:
    out: dict[str, list[tuple[int, Decimal, Decimal]]] = {}
    for line in FIX.joinpath("execsim.golden.jsonl").read_text().splitlines():
        rec = json.loads(line)
        if rec["kind"] != "child" or rec["rule"] != "through":
            continue
        fills = out.setdefault(rec["intent_id"], [])
        for f in rec.get("fills", []):
            fills.append(
                (
                    parse_time_ns(f["at"]),
                    Decimal(f["quantity"]),
                    Decimal(f["price_krw"]),
                )
            )
    return out


def test_taker_rule_matches_execsim_through() -> None:
    golden = _golden()
    lines = FIX.joinpath("books.jsonl").read_bytes().splitlines()
    intents = [
        json.loads(x) for x in FIX.joinpath("intents.jsonl").read_text().splitlines()
    ]
    assert len(intents) == 3
    for intent in intents:
        tau = parse_time_ns(intent["issued_at"])
        rp = MarketReplay(
            "KRW-XRP",
            [tau],
            strategies=("taker_now",),
            sizes_krw=(100_000,),
            sides=(intent["side"],),
            execsim_parity=True,
        )
        for line in lines:
            rp.feed(decode_line(line))
        rp.finish()
        (ep,) = rp.episodes
        assert str(ep.qty) == intent["max_quantity"]
        assert ep.orders[0].limit == intent["limit_price_krw"]
        got = [(f.at, f.qty, f.price) for f in ep.fills()]
        assert got == golden.get(intent["intent_id"], []), intent["intent_id"]


def test_golden_covers_partial_through_and_void() -> None:
    golden = _golden()
    totals = sorted(sum(q for _, q, _ in v) for v in golden.values())
    # one buy swept then filled by through trades, one sell filled once,
    # and the third (void in a gap) has no fills at all
    assert totals == [Decimal(0), Decimal(7), Decimal(31)]
