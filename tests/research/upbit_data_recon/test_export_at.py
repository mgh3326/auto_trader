import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).parents[3] / "research/upbit_data_recon/export_at.sh"


def test_failed_export_leaves_the_existing_snapshot_untouched(tmp_path):
    out = tmp_path / "snap"
    out.mkdir()
    (out / "db_1m.psv").write_text("old-1m\n")
    (out / "db_1d.psv").write_text("old-1d\n")
    (out / "notices.psv").write_text("old-notices\n")
    fake = tmp_path / "bin"
    fake.mkdir()
    ssh = fake / "ssh"
    ssh.write_text("#!/bin/sh\ncat >/dev/null\nexit 255\n")
    ssh.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"}
    done = subprocess.run(["bash", str(SCRIPT), str(out)], env=env, capture_output=True)
    assert done.returncode != 0
    assert (out / "db_1m.psv").read_text() == "old-1m\n"
    assert (out / "db_1d.psv").read_text() == "old-1d\n"
    assert (out / "notices.psv").read_text() == "old-notices\n"
    assert not list(out.glob(".stage.*"))


def test_export_reads_the_notice_kind_key_the_normalizers_write():
    text = SCRIPT.read_text()
    assert "raw_payload_json->>'notice_kind'" in text
    assert "ON_ERROR_STOP=1" in text
