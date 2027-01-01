"""Report a dependency inventory commitment during the production image build."""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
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
    for line in raw.splitlines():
        state, name, arch, version = line.split("\t")
        if state == "installed":
            if not name or not arch or not version:
                raise ValueError("incomplete installed package row")
            rows.append(f"{name}\t{arch}\t{version}")
    return rows


def inventory() -> dict:
    raw = subprocess.check_output(
        ["dpkg-query", "-W", "-f=${db:Status-Status}\\t${Package}\\t${Architecture}\\t${Version}\\n"],
        text=True,
    )
    python_rows = [
        f'{d.metadata["Name"]}\t{d.version}' for d in importlib.metadata.distributions()
    ]
    stdlib = Path(sysconfig.get_path("stdlib"))
    native = [p.name for p in (stdlib / "lib-dynload").glob("*.so")]
    wheels = [p.name for p in (stdlib / "ensurepip" / "_bundled").glob("*.whl")]
    return {"debian": commitment(os_rows(raw)), "python": commitment(python_rows),
            "native_extensions": commitment(native), "ensurepip_wheels": commitment(wheels),
            "python_version": ".".join(map(str,sys.version_info[:3]))}


if __name__ == "__main__":
    print("Runtime inventory:", json.dumps(inventory(), sort_keys=True))
