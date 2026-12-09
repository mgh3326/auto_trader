import pandas as pd
import pytest

from research.strategy_replica.daily import crossover, metrics


def test_close_signal_executes_at_next_open_and_pays_both_sides():
    dates = pd.date_range("2024-01-01", periods=7)
    bars = pd.DataFrame(
        {"close": [3, 2, 3, 5, 4, 2, 2], "open": [3, 2, 3, 4, 5, 3, 2]},
        index=dates,
    )
    run = crossover(bars, 1, 2, 0.01)
    shares = 1 / (4 * 1.01)
    assert run.nav.tolist() == pytest.approx(
        [1, 1, 1, shares * 5, shares * 4, shares * 3 * 0.99, shares * 3 * 0.99]
    )
    assert (run.buys, run.sells) == (1, 1)
    assert metrics(run.nav)[2] == pytest.approx(3 * 0.99 / 5 - 1)
    assert crossover(bars.iloc[:3], 1, 2, 0).buys == 0
