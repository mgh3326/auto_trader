import pandas as pd
import pytest

from research.strategy_replica.monthly import (
    BAA_DEFENSE,
    BAA_G4,
    DBA_BONDS,
    Unemployment,
    adm,
    baa,
    dba,
    gem,
    laa,
    raa,
    replay,
    vaa,
)
from research.us_etf_taa.rules import BAA_CANARY, DAA_DEFENSE, AssetView


def view(price: float) -> AssetView:
    return AssetView(price, dict.fromkeys(range(1, 13), 100.0))


def test_momentum_uses_each_declared_weight():
    asset = AssetView(100, {1: 80, 3: 125, 6: 100, 12: 50})
    assert asset.weighted_momentum() == pytest.approx(12 * 0.25 - 4 * 0.2 + 1)
    assert asset.mean_momentum() == pytest.approx((0.25 - 0.2 + 1) / 4)


def test_baa_zero_canary_and_defensive_swaps():
    views = dict.fromkeys((*BAA_G4, *BAA_CANARY, *BAA_DEFENSE), view(101))
    views["QQQ"] = view(112)
    assert baa(views, BAA_G4, 1) == {"QQQ": 1}
    views.update(dict.fromkeys(BAA_DEFENSE, view(100)))
    views["TIP"] = view(120)
    assert baa(views, BAA_G4, 1) == pytest.approx({"TIP": 1 / 3, "BIL": 2 / 3})


def test_vaa_breadth_and_stable_top_selection():
    attack = ("A", "B", "C", "D")
    views = {t: view(102) for t in (*attack, *DAA_DEFENSE)}
    views["D"] = view(100)
    assert vaa(views, attack, 2, 4) == {"SHY": 0.25, "A": 0.375, "B": 0.375}
    assert vaa(views, attack, 1, 1) == {"SHY": 1}


def test_dual_momentum_ties_and_bil_threshold():
    assert gem({"SPY": view(110), "VEA": view(110), "BIL": view(103)}) == {"VEA": 1}
    assert gem({"SPY": view(103), "VEA": view(110), "BIL": view(103)}) == {"BND": 1}
    assert adm(dict.fromkeys(("SPY", "SCZ", "TLT", "TIP"), view(100))) == {"TIP": 1}
    views = dict.fromkeys((*DBA_BONDS, "BIL"), view(104))
    views["EMB"] = view(107)
    assert dba(views) == pytest.approx({"EMB": 1 / 3, "BIL": 2 / 3})


def test_macro_rules_require_both_conditions():
    macro = Unemployment(5.0, 4.0, 4.0)
    assert laa({"SPY": view(99)}, macro)["SHY"] == 0.25
    assert laa({"SPY": view(100)}, macro)["QQQ"] == 0.25
    assert raa({"VWO": view(100), "BND": view(105)}, macro) == {"IEF": 0.5, "TLT": 0.5}
    assert raa({"VWO": view(101), "BND": view(105)}, macro)["QQQ"] == 0.2


def test_monthly_signal_fills_next_close_and_charges_drifted_notional():
    dates = pd.date_range("2022-01-31", "2023-04-28", freq="B")
    prices = pd.DataFrame(100.0, index=dates, columns=["SPY", "VEA", "BIL", "BND"])
    prices.loc["2023-01-31", ["SPY", "VEA"]] = [120, 110]
    prices.loc["2023-02-01":"2023-02-28", "SPY"] = 108
    prices.loc["2023-02-28", "VEA"] = 125
    prices.loc["2023-03-01":, "SPY"] = 120
    nav, audit = replay(
        prices, "gem", pd.Timestamp("2023-02-01"), pd.Timestamp("2023-03-01"), {}
    )
    assert [(r["signal"], r["trade"], r["weights"]) for r in audit] == [
        (pd.Timestamp("2023-01-31"), pd.Timestamp("2023-02-01"), {"SPY": 1.0}),
        (pd.Timestamp("2023-02-28"), pd.Timestamp("2023-03-01"), {"VEA": 1.0}),
    ]
    assert nav.at["2023-02-01"] == pytest.approx(0.997)
    assert nav.at["2023-03-01"] == pytest.approx(0.997 * (120 / 108) * 0.994)
