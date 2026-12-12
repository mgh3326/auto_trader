"""Test-DB helper for the hk 8716 research -> public move.

Fixtures install a table from the migration that created it, which still creates
it in ``research``. The application now reads and writes ``public``, so a fixture
that installs such a table moves it exactly the way migration
``20261213_hk8716_research_public`` does (``SET SCHEMA``, no copy).
"""

from __future__ import annotations

from sqlalchemy import text


def move_to_public(sync_connection, *names: str, replace: bool = False) -> None:
    """Move each ``research.<name>`` table to ``public``; skip what is not there.

    ``replace`` first drops an existing ``public.<name>``. Use it only in a
    transaction the test rolls back.
    """
    for name in names:
        kind = sync_connection.execute(
            text(
                "SELECT c.relkind FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'research' AND c.relname = :name"
            ),
            {"name": name},
        ).scalar()
        if kind in ("r", "p"):
            if replace:
                sync_connection.execute(
                    text(f"DROP TABLE IF EXISTS public.{name} CASCADE")
                )
            sync_connection.execute(
                text(f"ALTER TABLE research.{name} SET SCHEMA public")
            )


async def amove_to_public(connection, *names: str, replace: bool = False) -> None:
    """``move_to_public`` for an ``AsyncConnection``."""
    await connection.run_sync(
        lambda sync: move_to_public(sync, *names, replace=replace)
    )
