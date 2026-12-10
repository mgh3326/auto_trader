"""Migration shape for slimming stored mover snapshot payloads (hk 8655)."""

import importlib.util

import pytest
from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT

pytestmark = pytest.mark.unit
REVISION = "20261210_hk8655_momentum_raw"
MIGRATION = ROOT / "alembic/versions/20261210_hk8655_momentum_raw.py"


def _module():
    spec = importlib.util.spec_from_file_location("hk8655_migration", MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chains_after_the_previous_head_and_stays_on_one_line() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    assert (
        directory.get_revision(REVISION).down_revision == "20261210_hk8654_fnguide_trim"
    )
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {r.revision for r in directory.iterate_revisions(heads[0], None)}


def test_only_the_payload_column_is_rewritten_and_no_ddl_runs() -> None:
    text = MIGRATION.read_text()
    assert "# expand-contract: contract-step 8655" in text
    module = _module()
    sql = module._UPDATE
    assert sql.lstrip().startswith("UPDATE public.invest_momentum_event_snapshots")
    assert sql.count("SET raw_payload") == 1
    assert "raw_payload IS NOT NULL" in sql
    # Rows that already hold only the provenance key are not rewritten again.
    assert "(raw_payload - 'trade_value_basis') <> '{}'::jsonb" in sql
    # Readers' ``updated_at`` rule must not move: the statement sets one column.
    assert "updated_at" not in sql
    for ddl in ("ALTER ", "DROP ", "CREATE ", "TRUNCATE", "DELETE "):
        assert ddl not in sql


def test_the_update_runs_in_bounded_id_batches_each_in_its_own_transaction() -> None:
    module = _module()
    assert 1_000 <= module.BATCH_IDS <= 50_000
    text = MIGRATION.read_text()
    assert "autocommit_block" in text
    assert "WHERE id > :lo AND id <= :hi" in module._UPDATE
    assert "SET lock_timeout" in text


def test_offline_rendering_is_a_single_statement_over_the_whole_range() -> None:
    module = _module()
    assert ":lo" not in module._OFFLINE and ":hi" not in module._OFFLINE
    assert "9223372036854775807" in module._OFFLINE


def test_downgrade_restores_nothing() -> None:
    module = _module()
    assert module.downgrade() is None
    assert "cannot be restored" in (module.downgrade.__doc__ or "")


def test_revision_id_fits_the_alembic_version_column() -> None:
    # alembic_version.version_num is VARCHAR(32); a longer id fails every upgrade.
    assert len(REVISION) <= 32
    assert _module().revision == REVISION


def test_file_name_matches_the_revision_id() -> None:
    assert MIGRATION.stem == REVISION
