"""Drop unused news_articles indexes: keywords GIN and the duplicate url btree (hk 8667).

Both indexes had zero scans on pi (pg_stat_user_indexes, 2026-12-11). The url
btree duplicates ``uq_news_article_url`` for lookups and the C-collation range
index ``ix_news_articles_url_c`` (hk 8664) serves the Naver prefix lookup.
"""

# expand-contract: contract-step 8667
from alembic import op

revision = "20261211_hk8667_news_idx_drop"
down_revision = "20261211_hk8664_news_url_c"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "SET lock_timeout = '5s'"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(_LOCK_TIMEOUT)
        try:
            op.execute(
                "DROP INDEX CONCURRENTLY IF EXISTS public.ix_news_articles_keywords"
            )
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS public.ix_news_articles_url")
        finally:
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    # Definitions copied from pg_indexes on pi (2026-12-11).
    with op.get_context().autocommit_block():
        op.execute(_LOCK_TIMEOUT)
        try:
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_news_articles_url "
                "ON public.news_articles USING btree (url)"
            )
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_news_articles_keywords "
                "ON public.news_articles USING gin (keywords)"
            )
        finally:
            op.execute("RESET lock_timeout")
