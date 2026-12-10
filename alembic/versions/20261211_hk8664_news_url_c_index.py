"""Index news_articles.url for C-collation prefix lookups (hk 8664)."""

# expand-contract: contract-step 8664
from sqlalchemy import text

from alembic import op

revision = "20261211_hk8664_news_url_c"
down_revision = "20261210_hk8657_news_rxn_purge"
branch_labels = None
depends_on = None

_INDEX = "ix_news_articles_url_c"

_INVALID_INDEX = text("""
    SELECT EXISTS (
        SELECT 1 FROM pg_index
        WHERE indexrelid = to_regclass(:index_name)
          AND indrelid = to_regclass('public.news_articles')
          AND NOT indisvalid
    )
""")


def upgrade() -> None:
    migration = op.get_context()
    with migration.autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        try:
            if not migration.as_sql and op.get_bind().scalar(
                _INVALID_INDEX, {"index_name": f"public.{_INDEX}"}
            ):
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS public.{_INDEX}")
            op.execute(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} "
                'ON public.news_articles (url COLLATE "C")'
            )
        finally:
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        try:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS public.{_INDEX}")
        finally:
            op.execute("RESET lock_timeout")
