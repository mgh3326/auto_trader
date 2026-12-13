from dataclasses import replace

import numpy as np
import pytest

from research.fib_reaction.bars import BarSeries
from research.fvg.detect import contacts, detect, directional
from research.fvg.study import resolve, target
from research.order_block.data import Minutes

A = [(10, 11, 9, 10.5), (10.5, 14, 10.4, 13.8), (13.8, 15, 12, 14.5)]
C = [(20, 21, 19, 19.5), (19.5, 19.6, 15, 15.2), (15.2, 17, 14, 16)]


def bars(rows, minutes=60):
    o, h, lo, c = np.array(rows, dtype=float).T
    return BarSeries(
        "BTCUSDT",
        "1h",
        minutes,
        0,
        np.isfinite(lo),
        o,
        h,
        lo,
        c,
        0,
        len(o) * minutes * 60,
    )


def test_a_bullish():
    ((box, _, _),) = detect(bars(A))
    assert (box.sign, box.bottom, box.mid, box.top, box.stop, box.confirmed_at) == (
        1,
        11,
        11.5,
        12,
        9,
        10800,
    )
    assert box.width_pct == pytest.approx(1 / 11.5)


def test_b_equal_wicks():
    assert list(detect(bars([*A[:2], (13.8, 15, 11, 14.5)]))) == []


def test_c_bearish():
    ((box, _, _),) = detect(bars(C))
    assert (box.sign, -box.top, -box.bottom, -box.stop) == (-1, 17, 19, 21)


def test_d_session_or_missing_bar():
    assert list(detect(bars(A), [0, 0, 1])) == []
    assert list(detect(bars([A[0], (np.nan,) * 4, *A[1:]]))) == []


def test_e_contact_times():
    s = bars(
        [
            *A,
            (13, 14, 11.6, 13),
            (13, 14, 11.4, 13),
            (13, 14, 11, 10.8),
            (10.8, 11.2, 10, 10.5),
        ]
    )
    box = next(detect(s))[0]
    assert contacts(s, box) == {
        "untouched": s.end(2),
        "touched_top": s.end(3),
        "touched_mid": s.end(4),
        "touched_bottom": s.end(5),
        "closed_through": s.end(5),
        "inverted_retest": s.end(6),
    }


def test_stop_confirmation_and_48_bar_fallback():
    prefix = [(10, 11, 9, 10), (10, 11, 8, 10), (10, 11, 5, 10), (10, 11, 8, 10)]
    s = bars([*prefix, *A])
    box = next(b for b, _, _ in detect(s) if b.formed_i == 6)
    assert (box.stop, box.anchor_i) == (5, 2)
    s = bars([*prefix, *([prefix[0]] * 47), *A])
    box = next(b for b, _, _ in detect(s) if b.formed_i == len(s) - 1)
    assert (box.stop, box.anchor_i) == (9, len(s) - 3)
    s = bars([(10, 11, 9, 10)] * 2 + [(10, 11, 5, 10), *A[1:]])
    box = next(b for b, _, _ in detect(s) if b.formed_i == 4)
    assert box.anchor_i == 2  # b1's own swing is confirmed only at b3 close


def test_control_translation_and_fvg_exclusion():
    prefix = [(10, 11, 9, 10), (10, 11, 8, 10), (10, 11, 5, 10), (10, 11, 8, 10)]
    s = bars([*prefix, *A])
    box, control, reason = next(item for item in detect(s) if item[0].formed_i == 6)
    assert control is None and reason == "control_is_fvg"
    s = bars([*prefix, *([prefix[0]] * 47), *A])
    box, control, reason = next(
        item for item in detect(s) if item[0].formed_i == len(s) - 1
    )
    assert reason is None
    assert (control.stop, control.bottom, control.mid, control.top) == (5, 7, 7.5, 8)
    assert control.risk == box.risk


def test_t1_only_uses_bars_closed_before_fill():
    s = bars([*A, (14, 17, 13, 15), (15, 100, 12, 13)])
    box = next(detect(s))[0]
    high, low, _ = directional(s, 1)
    assert target(box, high, low) == 17


def test_minute_path_through_existing_ladder():
    s = bars(
        [
            *A,
            (13, 14, 11.4, 13),
            (13, 16, 13, 15),
            (15, 21, 14, 20),
            *([(20, 21, 19, 20)] * 45),
        ],
        minutes=1,
    )
    box = next(detect(s))[0]
    minutes = Minutes(0, s.o, s.h, s.lo, s.c)
    view = directional(s, 1)
    result = resolve(s, view, minutes, minutes.view(1), box)
    assert result["exit"] == "t1_t2"
    assert result["deepest"] == 2
    assert result["net_R"] == pytest.approx((2.4375 - 0.0141875) / 2.375)
    assert resolve(s, view, minutes, minutes.view(1), replace(box, top=15)) == {
        "status": "target_not_above_box"
    }


def test_study_preserves_trade_stop_and_closed_bar_stop_as_distinct_metrics(
    monkeypatch,
):
    from research.fvg import study

    s = bars([*A, (13, 14, 8, 13), *([(20, 21, 19, 20)] * 47)], minutes=1)
    m = Minutes(0, s.o, s.h, s.lo, s.c)
    monkeypatch.setattr(study.C, "SYMBOLS", ("BTCUSDT",))
    monkeypatch.setattr(study, "load_symbol", lambda *_: ({"1h": s}, m))
    rows, _ = study.collect(None, "unused", "unused", counts_only=False)
    assert rows.columns.is_unique
    result = study.summarize(rows)["1h"]
    assert result["arms"]["E"]["stop_rate"] == 1
    assert result["contacts"]["E"]["stopped"] == 1
