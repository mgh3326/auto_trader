"""Provenance predicates for stored market data."""


def is_first_receipt_batch(batch_id: str | None) -> bool:
    """A promoted or backfilled minute's timestamp does not prove first receipt."""
    if batch_id is None:
        return False
    lowered = batch_id.lower()
    return "backfill" not in lowered and not lowered.startswith("promote-")
