"""Report a dependency inventory commitment during the production image build."""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import re
from pathlib import Path
import subprocess
import sys
import sysconfig


def commitment(rows: list[str]) -> dict:
    if not rows or len(rows) != len(set(rows)) or any(not r or "\n" in r for r in rows):
        raise ValueError("empty, malformed or duplicate inventory")
    canonical = ("\n".join(sorted(rows)) + "\n").encode("utf-8")
    return {"count": len(rows), "sha256": hashlib.sha256(canonical).hexdigest()}


def os_rows(raw: str) -> list[str]:
    rows = []
    seen = set()
    for line in raw.splitlines():
        state, name, arch, version = line.split("\t")
        if state in {"not-installed", "config-files"}:
            continue
        if state != "installed":
            raise ValueError("unknown or incomplete package state")
        if (not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", name)
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", arch)
                or not re.fullmatch(r"[0-9A-Za-z.+:~-]+", version)):
            raise ValueError("invalid installed package row")
        key = (name, arch)
        if key in seen:
            raise ValueError("duplicate installed package identity")
        seen.add(key)
        rows.append(f"{name}\t{arch}\t{version}")
    return rows


def python_rows(distributions) -> list[str]:
    rows = []
    seen = set()
    for distribution in distributions:
        meta = distribution.metadata
        def required(header):
            values = meta.get_all(header)
            if (not values or len(values) != 1 or not isinstance(values[0], str)
                    or not values[0] or not values[0].isascii()
                    or any(not 33 <= ord(c) <= 126 for c in values[0])):
                raise ValueError("missing, duplicate or malformed Python metadata field")
            return values[0]
        name, version = required("Name"), required("Version")
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", name):
            raise ValueError("invalid Python distribution name")
        key = re.sub(r"[-_.]+", "-", name).lower()
        if key in seen:
            raise ValueError("duplicate Python distribution identity")
        seen.add(key)
        rows.append(f"{name}\t{version}")
    return rows


def artifact_commitments(paths):
    names, files = [], []
    for path in paths:
        if (path.is_symlink() or not path.is_file()
                or not re.fullmatch(r"[A-Za-z0-9._+-]+", path.name)):
            raise ValueError("expected a regular build artifact")
        names.append(path.name)
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        files.append(f"{path.name}\t{digest}")
    return commitment(names), commitment(files)


def inventory() -> dict:
    raw = subprocess.check_output(
        ["dpkg-query", "-W", "-f=${db:Status-Status}\\t${Package}\\t${Architecture}\\t${Version}\\n"],
        text=True,
    )
    python = python_rows(importlib.metadata.distributions())
    stdlib = Path(sysconfig.get_path("stdlib"))
    native, native_files = artifact_commitments((stdlib / "lib-dynload").glob("*.so"))
    wheels, wheel_files = artifact_commitments((stdlib / "ensurepip" / "_bundled").glob("*.whl"))
    return {"debian": commitment(os_rows(raw)), "python": commitment(python),
            "native_extensions": native, "ensurepip_wheels": wheels,
            "native_files": native_files, "ensurepip_files": wheel_files,
            "python_version": ".".join(map(str, sys.version_info[:3]))}


if __name__ == "__main__":
    print("Runtime inventory:", json.dumps(inventory(), sort_keys=True))
