"""Shared fixtures for the candidate-scoring tests.

The first stored session per market is kept in-process (hk 7912 follow-up,
``provisional._FIRST_SESSION_KEPT``). That value outlives a test, so every test
here starts and ends with an empty kept map; otherwise a value found by one
test would answer for another test's cutoff.
"""

from __future__ import annotations

import pytest

from app.services.candidate_scoring import provisional


@pytest.fixture(autouse=True)
def _reset_first_minute_session_cache():
    provisional._FIRST_SESSION_KEPT.clear()
    yield
    provisional._FIRST_SESSION_KEPT.clear()
