"""Offline preflight for exactly the approved Orphograph MCP wheel and sdist."""
import argparse
from email.parser import BytesParser
from hashlib import file_digest
import json
from pathlib import Path
import re
import stat
import tarfile
from zipfile import ZipFile

PROJECT = "orphograph-mcp"
LIMIT = 256 * 1024


def expected_names(version):
    if not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version):
        raise ValueError("expected a stable MCP version")
    stem = f"orphograph_mcp-{version}"
    return stem, {f"{stem}-py3-none-any.whl", f"{stem}.tar.gz"}


def checked_metadata(path, stem, version):
    if path.suffix == ".whl":
        target = f"{stem}.dist-info/METADATA"
        with ZipFile(path) as archive:
            candidates = [m for m in archive.infolist() if m.filename == target]
            if len(candidates) != 1 or candidates[0].file_size > LIMIT:
                raise ValueError("unexpected wheel metadata")
            raw = archive.read(candidates[0])
    else:
        target = f"{stem}/PKG-INFO"
        with tarfile.open(path, "r:gz") as archive:
            candidates = [m for m in archive.getmembers() if m.name == target]
            if len(candidates) != 1 or not candidates[0].isreg() or candidates[0].size > LIMIT:
                raise ValueError("unexpected sdist metadata")
            with archive.extractfile(candidates[0]) as f:
                raw = f.read(LIMIT + 1)
    meta = BytesParser().parsebytes(raw, headersonly=True)
    if meta.get_all("Name") != [PROJECT] or meta.get_all("Version") != [version]:
        raise ValueError("package identity mismatch")


def inspect(directory, version):
    stem, names = expected_names(version)
    entries = {p.name: p for p in directory.iterdir()}
    if entries.keys() != names:
        raise ValueError("upload directory must contain exactly the MCP wheel and sdist")
    hashes = {}
    for name, path in sorted(entries.items()):
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("all upload entries must be regular files, not links")
        with path.open("rb") as stream:
            hashes[name] = file_digest(stream, "sha256").hexdigest()
        checked_metadata(path, stem, version)
    return {"project": PROJECT, "version": version, "sha256": hashes}


def verify(directory, version, manifest):
    if inspect(directory, version) != manifest:
        raise ValueError("approved manifest does not match the exact artifact bytes")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("directory", type=Path)
    p.add_argument("version")
    p.add_argument("--approved", type=Path)
    args = p.parse_args()
    if args.approved:
        verify(args.directory, args.version, json.loads(args.approved.read_text(encoding="utf-8")))
        print("Exact MCP artifact pair verified.")
    else:
        print(json.dumps(inspect(args.directory, args.version), indent=2))


if __name__ == "__main__":
    main()
