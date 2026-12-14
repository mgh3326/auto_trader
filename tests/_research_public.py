"""Test-DB helper for the hk 8716 research -> public move.

Fixtures install a table from the migration that created it, which still creates
it in ``research``. The application now reads and writes ``public``, so a fixture
that installs such a table moves it exactly the way migration
``20261213_hk8716_research_public`` does (``SET SCHEMA``, no copy).
"""

from __future__ import annotations

from sqlalchemy import text

# ``relkind`` is the "char" type, which asyncpg returns as bytes: cast to text.
_KIND_QUERY = text(
    "SELECT c.relkind::text FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'research' AND c.relname = :name"
)


def _move_one(execute, name: str, replace: bool) -> None:
    kind = execute(_KIND_QUERY, {"name": name}).scalar()
    if kind not in ("r", "p"):
        raise RuntimeError(
            f"research.{name} is not a table (relkind={kind!r}); "
            "cannot move it to public"
        )
    if replace:
        execute(text(f"DROP TABLE IF EXISTS public.{name} CASCADE"))
    execute(text(f"ALTER TABLE research.{name} SET SCHEMA public"))


def move_to_public(sync_connection, *names: str, replace: bool = False) -> None:
    """Move each ``research.<name>`` table to ``public``.

    ``replace`` first drops an existing ``public.<name>``. Use it only in a
    transaction the test rolls back.
    """
    for name in names:
        _move_one(sync_connection.execute, name, replace)


_RELKIND_QUERY = text(
    "SELECT c.relkind::text FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = :schema AND c.relname = :name"
)


def drop_relation(sync_connection, qualified: str) -> None:
    """Drop a table or view regardless of its relkind."""
    schema, name = qualified.split(".")
    kind = sync_connection.execute(
        _RELKIND_QUERY, {"schema": schema, "name": name}
    ).scalar()
    if kind == "v":
        sync_connection.execute(text(f"DROP VIEW {qualified} CASCADE"))
    elif kind is not None:
        sync_connection.execute(text(f"DROP TABLE {qualified} CASCADE"))


async def adrop_relation(connection, qualified: str) -> None:
    """``drop_relation`` for an ``AsyncConnection``."""
    schema, name = qualified.split(".")
    kind = (
        await connection.execute(_RELKIND_QUERY, {"schema": schema, "name": name})
    ).scalar()
    if kind == "v":
        await connection.execute(text(f"DROP VIEW {qualified} CASCADE"))
    elif kind is not None:
        await connection.execute(text(f"DROP TABLE {qualified} CASCADE"))


async def amove_to_public(connection, *names: str, replace: bool = False) -> None:
    """``move_to_public`` for an ``AsyncConnection``."""
    for name in names:
        kind = (await connection.execute(_KIND_QUERY, {"name": name})).scalar()
        if kind not in ("r", "p"):
            raise RuntimeError(
                f"research.{name} is not a table (relkind={kind!r}); "
                "cannot move it to public"
            )
        if replace:
            await connection.execute(
                text(f"DROP TABLE IF EXISTS public.{name} CASCADE")
            )
        await connection.execute(text(f"ALTER TABLE research.{name} SET SCHEMA public"))
