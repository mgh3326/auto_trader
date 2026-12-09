import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).parents[3] / "research/upbit_data_recon/export_at.sh"


def _run(tmp_path, ssh_body):
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    ssh = fake / "ssh"
    ssh.write_text(f"#!/bin/sh\ncat >/dev/null\n{ssh_body}\n")
    ssh.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"}
    out = tmp_path / "snap"
    return out, subprocess.run(
        ["bash", str(SCRIPT), str(out)], env=env, capture_output=True, text=True
    )


def test_failed_export_publishes_nothing_and_keeps_the_current_generation(tmp_path):
    ok, done = _run(tmp_path, "printf 'a|b\\n1|2\\n'")
    assert done.returncode == 0, done.stderr
    current = (ok / "at" / "current").resolve()
    assert {p.name for p in current.iterdir()} == {
        "db_1m.psv",
        "db_1d.psv",
        "notices.psv",
    }

    _, failed = _run(tmp_path, "exit 255")
    assert failed.returncode != 0
    assert (ok / "at" / "current").resolve() == current  # pointer untouched
    assert (current / "db_1m.psv").read_text() == "a|b\n1|2\n"
    assert not list((ok / "at").glob(".stage.*"))  # no half-written staging left behind


def test_each_export_is_one_generation_behind_one_pointer(tmp_path):
    out, done = _run(tmp_path, "printf 'h|x\\nr|1\\n'")
    assert done.returncode == 0, done.stderr
    gens = [p for p in (out / "at").iterdir() if p.name != "current"]
    assert len(gens) == 1 and (out / "at" / "current").is_symlink()
    assert (out / "at" / "current").resolve() == gens[0].resolve()


def test_export_reads_the_notice_kind_key_the_normalizers_write():
    text = SCRIPT.read_text()
    assert "raw_payload_json->>'notice_kind'" in text
    assert "ON_ERROR_STOP=1" in text
    assert "HH24:MI:SS.US') as first_rx" in text


def test_relative_out_dir_publishes_a_pointer_that_resolves(tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    ssh = fake / "ssh"
    ssh.write_text("#!/bin/sh\ncat >/dev/null\nprintf 'h|x\\nr|1\\n'\n")
    ssh.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"}
    done = subprocess.run(
        ["bash", str(SCRIPT), "data"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    current = tmp_path / "data" / "at" / "current"
    assert current.resolve().is_dir()
    assert (current / "db_1m.psv").read_text() == "h|x\nr|1\n"
