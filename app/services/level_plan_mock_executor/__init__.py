"""hk 8211 level-plan mock executor (Binance spot demo first).

Reads stored level plans and executes ``active`` buy plans on a mock venue
through the existing mock journal. Venue-specific code lives behind
``adapter.VenueAdapter`` so the Alpaca paper executor (hk 8212) can reuse the
decision core. No live broker or order module is imported (static guard).
"""
