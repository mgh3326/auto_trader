"""hk 7262: US opening-range-breakout exploration on the Alpaca SIP corpus.

Exploration only — no registration, no orders, no database. The sealed holdout
(``year>=2025`` partitions and the corpus ``holdout/`` tree) is refused by the
extractor guard. Every result computed from this corpus inherits the corpus's
SURVIVORSHIP_BIASED=TRUE label and must carry it.
"""
