"""The P7 core does not register a live order API."""


def test_application_registers_no_p7_order_or_cancel_route():
    from app.main import api

    paths = {getattr(route, "path", "") for route in api.routes}
    assert not any(path.startswith("/trading/api/binance-spot-pilot") for path in paths)
