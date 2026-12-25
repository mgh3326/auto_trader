"""hk 10448 D: the exit code of a finished financial collection run, from its counters."""

import pytest

from scripts.collect_financial_data import exit_code_for

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("symbols", "errors", "expected"),
    [(2628, 26, 0), (2628, 27, 1), (10, 5, 0), (10, 6, 1)],
    ids=["2628-26", "2628-27", "10-5", "10-6"],
)
def test_per_symbol_errors_fail_only_above_max_five_or_one_percent(
    symbols, errors, expected
):
    counts = {"symbols": symbols, "error_transport_or_json": errors}
    assert exit_code_for(counts) == expected


def test_per_symbol_errors_are_summed_across_their_keys():
    counts = {
        "symbols": 2628,
        "error_naver_transport_or_json": 10,
        "error_http_404": 10,
        "error_dart_response_shape": 7,
    }
    assert exit_code_for(counts) == 1


@pytest.mark.parametrize(
    "stopping",
    [
        "error_dart_stop_010",
        "error_dart_stop_budget",
        "error_http_429",
        "error_naver_http_429",
        "error_dart_registry",
    ],
)
def test_a_stopped_source_or_the_registry_fails_the_run(stopping):
    assert exit_code_for({"symbols": 10, stopping: 1}) == 1


@pytest.mark.parametrize("counts", [{"symbols": 0}, {}])
def test_an_empty_symbol_list_fails_the_run(counts):
    assert exit_code_for(counts) == 1


def test_the_new_counters_are_not_errors():
    counts = {"symbols": 10, "opendart_unchanged": 9, "opendart_conflicting_facts": 4}
    assert exit_code_for(counts) == 0


def test_zero_error_counters_do_not_fail_the_run():
    counts = {"symbols": 10, "error_http_429": 0, "error_dart_stop_010": 0}
    assert exit_code_for(counts) == 0
