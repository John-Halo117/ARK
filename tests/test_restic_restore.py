"""Run with pytest and native Restic on PATH. Uses only synthetic local files."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from scripts.ci.restic_restore import inventory, publish

CLI = Path(__file__).resolve().parents[1] / "scripts/ci/restic_restore.py"


def test_publish_does_not_replace_even_empty_directory(tmp_path):
    stage = tmp_path / "stage"
    stage.mkdir()
    dest = tmp_path / "occupied"
    dest.mkdir()
    with pytest.raises(FileExistsError):
        publish(stage, dest)
    assert stage.exists() and dest.exists()


def test_reject_directory_link(tmp_path):
    (tmp_path / "link").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        inventory(tmp_path)


@pytest.mark.skipif(not shutil.which("restic"), reason="native Restic required")
def test_public_reconstruction(tmp_path):
    src = tmp_path / "source"
    src.mkdir()
    (src / "empty").mkdir(mode=0o750)
    db = src / "notes.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE notes(text)")
        conn.execute("INSERT INTO notes VALUES ('initial')")
    conn.close()
    db.chmod(0o640)
    original = inventory(src)
    key = tmp_path / "fixture.key"
    key.write_text("synthetic disposable test only")
    repo = tmp_path / "repo"
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "GOMAXPROCS": "2"}
    native = ["restic", "--no-cache", "--repo", str(repo), "--password-file", str(key), "--json"]
    subprocess.run([*native, "init"], cwd=src, env=env, timeout=60, check=True)
    result = subprocess.check_output([*native, "backup", "."], cwd=src, env=env, timeout=60)
    snapshot = json.loads(result.splitlines()[-1])["snapshot_id"]
    record = tmp_path / "trusted.json"
    common = [sys.executable, CLI, "--snapshot", snapshot]
    subprocess.run([*common, "--manifest", record, "--capture", src], env=env, timeout=10, check=True)
    dest = tmp_path / "work"

    def restore(manifest, success):
        result = subprocess.run([*common, "--manifest", manifest, "--repo", repo,
                                 "--password-file", key, "--destination", dest],
                                env=env, timeout=60, capture_output=True)
        assert (result.returncode == 0) == success, result.stderr
        return result

    for field, value in [("sha256", "0" * 64), ("mode", 0o600), ("mtime_ns", 1)]:
        changed = json.loads(record.read_bytes())
        changed["entries"]["notes.db"][field] = value
        invalid = tmp_path / (field + ".json")
        invalid.write_text(json.dumps(changed, sort_keys=True))
        assert b"manifest mismatch" in restore(invalid, False).stderr
        assert not dest.exists() and not list(tmp_path.glob(".ark-*"))
    restore(record, True)
    assert inventory(dest) == original
    subprocess.run([sys.executable, "-I", "-c",
                    "import sqlite3\nwith sqlite3.connect('notes.db') as c:\n"
                    "    c.execute(\"INSERT INTO notes VALUES ('working')\")"],
                   cwd=dest, env={}, check=True, timeout=10)
    assert b"FileExistsError" in restore(record, False).stderr
    with sqlite3.connect(dest / "notes.db") as conn:
        assert conn.execute("SELECT text FROM notes ORDER BY rowid").fetchall() == [
            ("initial",), ("working",)]
    assert inventory(src) == original
