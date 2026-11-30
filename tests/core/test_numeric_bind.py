"""NUMERIC bind values keep the decimal text the provider sent (hk 7424)."""

from __future__ import annotations

from decimal import Decimal

from app.core.numeric_bind import numeric_bind


def test_float_binds_as_its_shortest_decimal_text_not_its_binary_expansion() -> None:
    # Decimal(57.6) is the binary expansion that leaked into retro/v1 as
    # "57.60000000000000142..."; the bind value must be the decimal the provider sent.
    assert str(Decimal(57.6)) != "57.6"

    bound = numeric_bind(57.6)

    assert isinstance(bound, Decimal)
    assert str(bound) == "57.6"


def test_representable_and_tiny_floats_keep_their_shortest_text() -> None:
    assert str(numeric_bind(0.5)) == "0.5"
    assert str(numeric_bind(1500.0)) == "1500.0"
    assert str(numeric_bind(0.00000123)) == "0.00000123"


def test_decimal_int_str_and_none_pass_through_unchanged() -> None:
    value = Decimal("57.60000001")
    assert numeric_bind(value) is value
    assert numeric_bind(7) == 7
    assert numeric_bind("57.6") == "57.6"
    assert numeric_bind(None) is None


def test_numpy_float64_binds_without_crashing_and_keeps_the_provider_text() -> None:
    # repr(np.float64(57.6)) is 'np.float64(57.6)' under NumPy 2, which is not a
    # decimal literal; the bind value must still be the provider's decimal text.
    import numpy as np

    bound = numeric_bind(np.float64(57.6))

    assert isinstance(bound, Decimal)
    assert str(bound) == "57.6"


def test_numpy_float32_binds_as_the_text_of_its_float_value() -> None:
    # float32 cannot hold 57.6 exactly; the bind value is the shortest text of
    # the double that float() returns, never a numpy repr and never an error.
    import numpy as np

    value = np.float32(57.6)

    bound = numeric_bind(value)

    assert isinstance(bound, Decimal)
    assert bound == Decimal(repr(float(value)))


def test_numpy_integers_and_python_ints_are_not_converted() -> None:
    import numpy as np

    assert numeric_bind(np.int64(7)) == np.int64(7)
    assert numeric_bind(7) == 7
