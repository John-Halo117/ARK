"""Local Linux restore for trusted Restic snapshots and independent source manifests.

Capture a quiescent ordinary tree backed up as ".". Keep the manifest separately
with the full snapshot ID. Use a trusted private destination parent. The fresh
root is private; recorded metadata applies to descendants. No overwrite fallback.
"""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Any

MAX_MANIFEST = 16 << 20


def inventory(root: Path) -> dict[str, Any]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("expected ordinary source directory")
    entries = {}
    for directory, dirs, names in os.walk(root, onerror=raise_error):
        if any((Path(directory) / d).is_symlink() for d in dirs):
            raise ValueError("unsupported directory link")
        for path in [Path(directory), *(Path(directory) / name for name in names)]:
            if path == root:
                continue
            info = path.lstat()
            if info.st_mode & 0o7000 or os.listxattr(path, follow_symlinks=False):
                raise ValueError("unsupported extended metadata")
            item = {"mode": stat.S_IMODE(info.st_mode), "mtime_ns": info.st_mtime_ns,
                    "uid": info.st_uid, "gid": info.st_gid, "type": "directory"}
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                item.update(type="file", size=info.st_size, sha256=digest)
            elif not stat.S_ISDIR(info.st_mode):
                raise ValueError("unsupported link or special file")
            entries[path.relative_to(root).as_posix()] = item
            if len(entries) > 50000:
                raise ValueError("tree exceeds entry budget")
    return entries


def raise_error(error: OSError) -> None:
    raise error


def manifest(snapshot: str, entries: dict[str, Any]) -> bytes:
    if not re.fullmatch("[0-9a-f]{64}", snapshot) or not entries:
        raise ValueError("full snapshot ID and nonempty tree required")
    data = json.dumps({"version": 1, "snapshot": snapshot, "entries": entries}, sort_keys=True).encode()
    if len(data) > MAX_MANIFEST:
        raise ValueError("manifest too large")
    return data


def publish(stage: Path, destination: Path) -> None:
    # Linux renameat2, AT_FDCWD and RENAME_NOREPLACE. Never degrade to replace().
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise NotImplementedError("atomic no-replace rename unavailable")
    if rename(-100, os.fsencode(stage), -100, os.fsencode(destination), 1):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), destination)


def restore(repository: Path, key: Path, snapshot: str, record: Path, destination: Path) -> None:
    parent = destination.parent.resolve(strict=True)
    if destination.name in ("", ".", "..") or os.path.lexists(destination):
        raise FileExistsError(destination)
    repository = repository.resolve(strict=True)
    if parent.is_relative_to(repository) or not repository.is_dir() or not key.is_file():
        raise ValueError("local repository, key file and separate destination required")
    if parent.stat().st_uid != os.geteuid() or parent.stat().st_mode & 0o022:
        raise ValueError("use a trusted owner-controlled parent")
    with record.open("rb") as handle:
        raw = handle.read(MAX_MANIFEST + 1)
    if len(raw) > MAX_MANIFEST or manifest(snapshot, json.loads(raw)["entries"]) != raw:
        raise ValueError("invalid manifest or snapshot mismatch")
    binary = shutil.which("restic")
    if not binary:
        raise FileNotFoundError("restic required on PATH")
    with tempfile.TemporaryDirectory(dir=parent, prefix=".ark-") as private:
        stage = Path(private) / "tree"
        stage.mkdir(mode=0o700)
        subprocess.run([binary, "--no-cache", "--repo", "local:" + str(repository),
                        "--password-file", str(key.resolve(strict=True)), "restore", snapshot,
                        "--target", str(stage), "--verify", "--overwrite", "never"],
                       env={"HOME": private, "GOMAXPROCS": "2", "GOMEMLIMIT": "256MiB"},
                       stdout=subprocess.DEVNULL, check=True, timeout=600)
        if manifest(snapshot, inventory(stage)) != raw:
            raise ValueError("manifest mismatch, publication refused")
        publish(stage, parent / destination.name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--manifest", required=True, type=Path)
    options = parser.add_mutually_exclusive_group(required=True)
    options.add_argument("--capture", type=Path, help="source root for a new trusted manifest")
    options.add_argument("--destination", type=Path, help="new working directory")
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--password-file", type=Path)
    args = parser.parse_args()
    if args.capture:
        if args.manifest.resolve().is_relative_to(args.capture.resolve()):
            parser.error("keep manifest outside source")
        data = manifest(args.snapshot, inventory(args.capture))
        with open(args.manifest, "xb", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
            handle.write(data)
    else:
        if not args.repo or not args.password_file:
            parser.error("restore requires --repo and --password-file")
        restore(args.repo, args.password_file, args.snapshot, args.manifest, args.destination)
    print(json.dumps({"status": "captured" if args.capture else "published", "snapshot": args.snapshot}))


if __name__ == "__main__":
    main()
