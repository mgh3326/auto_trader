"""Pure revision rules for KR program-trading observations (hk 8035)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.services.kr_program_trading.rows import ProgramObservation
from app.services.kr_program_trading.store import next_revision, revision_lock_key

pytestmark = pytest.mark.unit


def test_first_observation_is_revision_one() -> None:
    assert next_revision(None, None, "a" * 64) == 1


def test_unchanged_digest_inserts_nothing() -> None:
    assert next_revision(3, "a" * 64, "a" * 64) is None


def test_return_to_an_earlier_value_is_recorded_as_a_new_revision() -> None:
    a, b = "a" * 64, "b" * 64
    seq, latest = 1, a
    recorded = [seq]
    for digest in (b, a):
        seq = next_revision(seq, latest, digest)
        assert seq is not None
        latest = digest
        recorded.append(seq)
    assert recorded == [1, 2, 3]


def test_lock_key_covers_every_part_of_the_natural_key() -> None:
    base = ProgramObservation(
        market="KOSPI",
        venue="KRX",
        bizdate=date(2026, 12, 1),
        period_type="TIME",
        time_bucket="093000",
        values={"arb_net_amount": Decimal("1")},
        payload_sha256="0" * 64,
    )
    keys = {
        revision_lock_key(base),
        revision_lock_key(ProgramObservation(**{**base.__dict__, "market": "KOSDAQ"})),
        revision_lock_key(ProgramObservation(**{**base.__dict__, "venue": "NXT"})),
        revision_lock_key(
            ProgramObservation(**{**base.__dict__, "bizdate": date(2026, 12, 2)})
        ),
        revision_lock_key(
            ProgramObservation(**{**base.__dict__, "time_bucket": "100000"})
        ),
    }
    assert len(keys) == 5
