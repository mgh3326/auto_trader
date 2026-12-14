"""Only narrowly proven historical rejections release journal reservations."""

import pytest

from app.services.brokers.binance.spot_live_pilot.rejections import (
    response_proof,
    valid_proof,
)


@pytest.mark.parametrize(
    "method,status,body,reason",
    [
        (
            "POST",
            400,
            b'{"code":-1013,"msg":"Filter failure"}',
            "order_filter_rejected",
        ),
        (
            "POST",
            400,
            b'{"code":-2010,"msg":"Account has insufficient balance for requested action."}',
            "order_insufficient_balance",
        ),
        (
            "DELETE",
            400,
            b'{"code":-1021,"msg":"outside recvWindow"}',
            "cancel_timestamp_rejected",
        ),
    ],
)
def test_direct_rejection_proof_is_narrow_and_method_bound(
    method, status, body, reason
):
    proof = response_proof(method, status, body)
    assert (
        proof is not None and proof["reason"] == reason and valid_proof(proof, method)
    )
    assert not valid_proof(proof, "DELETE" if method == "POST" else "POST")


@pytest.mark.parametrize(
    "status,body",
    [
        (400, b'{"code":-2010,"msg":"Duplicate order sent."}'),
        (400, b'{"code":-1013,"code":-1007,"msg":"ambiguous"}'),
        (400, b'{"code":-1007,"msg":"timeout"}'),
        (429, b'{"code":-1013,"msg":"rate limit"}'),
        (503, b'{"code":-1013,"msg":"server error"}'),
        (400, b'{"code":-1013'),
    ],
)
def test_ambiguous_response_is_never_definite_rejection(status, body):
    assert response_proof("POST", status, body) is None
