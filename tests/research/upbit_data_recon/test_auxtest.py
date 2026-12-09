import numpy as np

from research.upbit_data_recon import auxtest as A


def _panel(n=2000, signal=0.0, seed=1):
    rng = np.random.default_rng(seed)
    times = np.arange(n) * 900 + 1_790_000_000
    price_feat = rng.normal(size=n)
    aux = rng.normal(size=n)
    target = 0.5 * price_feat + signal * aux + rng.normal(size=n)
    return A.Panel(
        times=times,
        symbols=np.array(["KRW-BTC"] * n),
        columns={"p": price_feat, "a": aux, "y": target},
    )


def test_pure_noise_aux_does_not_explain():
    out = A.evaluate_group(_panel(signal=0.0), "y", ["p"], ["a"])
    assert out["explains"] is False and out["ci_lo"] <= 0.0


def test_real_signal_is_detected():
    out = A.evaluate_group(_panel(signal=0.8), "y", ["p"], ["a"])
    assert out["explains"] is True and out["gain"] > 0.1


def test_features_do_not_look_ahead():
    close = np.array([100.0, 110.0, 121.0, 133.1, 146.41])
    back, fwd = A.trailing_return(close, 1), A.forward_return(close, 1)
    assert np.isnan(back[0]) and np.isnan(fwd[-1])
    assert abs(back[1] - np.log(1.1)) < 1e-12 and abs(fwd[0] - back[1]) < 1e-12
    hi = np.array([1.0, 2.0, 3.0, 4.0])
    lo = np.array([0.5, 1.0, 2.0, 3.0])
    assert abs(A.forward_range(hi, lo, hi, 2)[0] - np.log(3.0 / 1.0)) < 1e-12


def test_asof_values_respect_age_and_order():
    at = np.array([10, 25, 100])
    got = A.asof_values([5, 20], [1.0, 2.0], at, max_age=20)
    assert got[0] == 1.0 and got[1] == 2.0 and np.isnan(got[2])


def test_count_before_counts_events_known_strictly_before_the_bar_close():
    at = np.array([100, 200])
    got = A.count_before([50, 100, 150, 250], at, window=100)
    assert list(got) == [
        1.0,
        2.0,
    ]  # [0,100) -> 50 ; [100,200) -> 100,150 (event at 100 not yet known at 100)
    # a receipt a fraction of a second after the bar close is not known at the close
    assert list(A.count_before([100.5], np.array([100.0, 101.0]), window=60)) == [
        0.0,
        1.0,
    ]


def test_training_targets_never_reach_into_the_test_period():
    times = np.arange(1000) * A.BAR + 1_790_000_000
    usable = np.ones(1000, dtype=bool)
    label = A.LABEL_BARS * A.BAR
    train, test = A.split_masks(times, usable, 0.7, label)
    cut = np.quantile(times, 0.7)
    assert times[train].max() + label <= cut < times[test].min()
    assert not (train & test).any()
    # the old split (train on every row up to the cut) would have kept 4 more rows whose
    # targets end after the cut
    assert (usable & (times <= cut)).sum() - train.sum() == A.LABEL_BARS


def test_notices_are_frozen_at_the_study_cutoff_before_any_shift():
    from research.upbit_data_recon.run import point_in_time_notices

    def n(created, rx):
        return {"source": "upbit_notice", "provider_created": created, "first_rx": rx}

    cutoff = 1_796_000_000  # 2026-11-30T... any fixed second
    from datetime import UTC, datetime

    iso = lambda t: datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%S")  # noqa: E731
    keep = n(iso(cutoff - 600), iso(cutoff - 590))
    late_rx = n(iso(cutoff - 60), iso(cutoff + 60))  # received after the cutoff
    late_created = n(iso(cutoff + 60), iso(cutoff + 70))
    stale = n(
        iso(cutoff - 90000), iso(cutoff - 1000)
    )  # back-filled, > 1h after provider time
    got = point_in_time_notices([keep, late_rx, late_created, stale], cutoff)
    assert got == [keep]
