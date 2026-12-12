"""Prove a legacy cell existed before a reader's cutoff."""


def legacy_cell_commit(cell: str) -> str:
    return f"""CASE WHEN current_setting('track_commit_timestamp') = 'on'
        THEN pg_xact_commit_timestamp({cell}) END"""


def legacy_cell_visible(cell: str, snapshot: str, cutoff: str) -> str:
    """Use the snapshot transaction or the cell's own recorded commit time.

    SQL arguments are internal column expressions, never request input.
    """
    return f"({cell} = {snapshot} OR ({legacy_cell_commit(cell)}) < {cutoff})"
