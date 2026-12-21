"""Local synthetic Restic acceptance. No input paths, production settings or retention.

Budget: four small backups, <128 MiB fixture storage, 256 MiB Go soft heap
limit, 60 s per native call except 600 s for verified restore. Keep the private scratch tree for independent recovery.
"""
from __future__ import annotations

import argparse
import resource
from restic_restore import inventory, manifest, restore
import json
import os
from pathlib import Path
import random
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Any


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


class Fixture:
    def __init__(self, compression: str) -> None:
        binary = shutil.which("restic")
        if not binary:
            raise FileNotFoundError("restic required on PATH")
        self.root = Path(tempfile.mkdtemp(prefix="ark-restic-")).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.repo = self.root / "repo"
        key = self.root / "fixture.key"
        with open(key, "x", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
            handle.write(secrets.token_hex(32))
        self.options = dict(cwd=self.source, env={"HOME": str(self.root), "GOMAXPROCS": "2",
                                                "GOMEMLIMIT": "256MiB"})
        self.cmd = [str(Path(binary).resolve()), "--repo", "local:" + str(self.repo),
                    "--password-file", str(key), "--no-cache", "--compression", compression, "--json"]

    def run(self, *args: str) -> str:
        result = subprocess.run([*self.cmd, *args], **self.options, capture_output=True,
                                text=True, timeout=60, check=False)
        require(result.returncode == 0, f"{args[0]} failed ({result.returncode}) {result.stderr[-500:]}")
        return result.stdout

    def snapshots(self) -> set[str]:
        return {s["id"] for s in json.loads(self.run("snapshots"))}

    def backup(self) -> dict[str, Any]:
        start = time.monotonic()
        output = self.run("backup", "--force", "--host", "ark-fixture", ".")
        duration = time.monotonic() - start
        summary = json.loads(output.splitlines()[-1])
        require(summary["message_type"] == "summary", "missing backup receipt")
        logical = sum(p.stat().st_size for p in self.source.rglob("*") if p.is_file())
        require(logical == summary["total_bytes_processed"], "incomplete source coverage")
        return {"snapshot": summary["snapshot_id"], "logical_bytes": logical,
                "data_blobs_added": summary["data_blobs"], "backup_seconds": round(duration, 3),
                "allocated_file_bytes": sum(p.stat().st_blocks * 512 for p in self.repo.rglob("*") if p.is_file()),
                "repo_bytes": sum(p.stat().st_size for p in self.repo.rglob("*") if p.is_file())}

    def interrupt(self) -> int:
        # Wait for a native repository lock while throttling the new data upload.
        args = [*self.cmd, "--limit-upload", "512", "backup", "--force", "--host", "ark-fixture", "."]
        with subprocess.Popen(args, **self.options, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as child:
            try:
                for _ in range(500):
                    if any((self.repo / "locks").iterdir()):
                        time.sleep(0.1)
                        child.send_signal(signal.SIGINT)
                        break
                    require(child.poll() is None, "backup ended before interruption")
                    time.sleep(0.02)
                else:
                    raise TimeoutError("no active backup lock")
                code = child.wait(timeout=45)
                require(code == 130, f"unexpected interruption exit {code}")
                return code
            finally:
                if child.poll() is None:
                    child.kill()

    def restore(self, snapshot: str, name: str, expected: dict[str, Any]) -> float:
        target = self.root / name
        record = self.root / (snapshot + ".json")
        if not record.exists():
            record.write_bytes(manifest(snapshot, expected))
        start = time.monotonic()
        restore(self.repo, self.root / "fixture.key", snapshot, record, target)
        elapsed = time.monotonic() - start
        require(inventory(target) == expected and bool(expected), "restored path or byte mismatch")
        return round(elapsed, 3)


def exercise(compression: str) -> dict[str, Any]:
    start = time.monotonic()
    f = Fixture(compression)
    version = json.loads(f.run("version"))["version"]
    f.run("init", "--repository-version", "2")
    src = f.source
    (src / "records").mkdir()
    (src / "records/notes.txt").write_bytes("ARK café\n".encode() * 4096)
    (src / "records/data.json").write_bytes(b'{"synthetic":true}\n')
    (src / "empty").touch()
    binary = src / "binary.bin"
    binary.write_bytes(random.Random(7).randbytes(5 * 1024**2))
    expected = [inventory(src)]
    rows = [f.backup()]
    require(rows[0]["data_blobs_added"] > 0, "empty baseline")
    shutil.copyfile(binary, src / "records/copy.bin")
    expected.append(inventory(src))
    rows.append(f.backup())
    rows.append(f.backup())
    expected.append(inventory(src))
    require(rows[1]["data_blobs_added"] == rows[2]["data_blobs_added"] == 0,
            "copy or forced reread stored additional data blobs")
    known = {row["snapshot"] for row in rows}
    require(len(known) == 3 and f.snapshots() == known, "unexpected snapshot set")
    (src / "revision.bin").write_bytes(random.Random(8).randbytes(3 * 1024**2))
    expected.append(inventory(src))
    code = f.interrupt()
    require(f.snapshots() == known and inventory(src) == expected[-1], "interruption changed state")
    rows.append(f.backup())
    saved = f.snapshots()
    require(saved == known | {rows[-1]["snapshot"]} and len(saved) == 4,
            "retry did not publish exactly one new snapshot")
    f.run("check", "--read-data")
    for i, row in enumerate(rows):
        row["restore_seconds"] = f.restore(row["snapshot"], f"restore-{i}", expected[i])
    working = f.root / "restore-3"
    (working / "records/data.json").write_bytes(b'{"edited":true}\n')
    require(inventory(working) != expected[-1], "working copy did not change")
    try:
        f.restore(rows[-1]["snapshot"], "restore-3", expected[-1])
    except FileExistsError:
        require((working / "records/data.json").read_bytes() == b'{"edited":true}\n',
                "existing edit overwritten")
    else:
        raise RuntimeError("reused occupied restore target")
    fresh = f.restore(rows[-1]["snapshot"], "independent", expected[-1])
    require(inventory(src) == expected[-1], "source changed")
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return {"elapsed_seconds": round(time.monotonic()-start, 3), "peak_child_rss_kib": usage.ru_maxrss,
            "child_cpu_seconds": round(usage.ru_utime + usage.ru_stime, 3),
            "status": "verified", "restic": version, "scratch": str(f.root), "compression": compression,
            "interrupted_exit": code, "snapshots": rows, "fresh_restore_seconds": fresh}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--compression", choices=("off", "auto"), default="off")
    print(json.dumps(exercise(parser.parse_args().compression), indent=2))
