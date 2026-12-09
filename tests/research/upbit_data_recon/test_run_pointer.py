import pytest

from research.upbit_data_recon import run as run_mod


def test_legacy_flat_layout_only_when_there_is_no_pointer(tmp_path):
    assert run_mod.resolve_at_dir(tmp_path) == tmp_path
    gen = tmp_path / "at" / "20261209T000000Z"
    gen.mkdir(parents=True)
    (tmp_path / "at" / "current").symlink_to(gen.name)
    assert run_mod.resolve_at_dir(tmp_path) == gen.resolve()


def test_dangling_pointer_is_an_error_not_a_fallback_to_stale_files(tmp_path):
    (tmp_path / "db_1m.psv").write_text("stale\n")  # legacy flat file left behind
    (tmp_path / "at").mkdir()
    (tmp_path / "at" / "current").symlink_to(
        "at/missing"
    )  # the old relative-target bug
    with pytest.raises(SystemExit):
        run_mod.resolve_at_dir(tmp_path)
