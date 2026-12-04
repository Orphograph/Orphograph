"""Compare release identities without treating GitHub, Registry and PyPI as interchangeable."""
import argparse
import ast
import json
from pathlib import Path
import re
import tomllib

ROOT = Path(__file__).resolve().parents[1]
VERSION = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")


def key(version):
    if type(version) != str or not VERSION.fullmatch(version):
        raise ValueError(f"not a stable release version: {version!r}")
    return tuple(int(part) for part in version.split("."))


def source_version():
    root = ROOT / "mcp"
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    if project["name"] != "orphograph-mcp":
        raise ValueError("unexpected package name")
    version = project["version"]
    key(version)
    tree = ast.parse((root / "orphograph_mcp.py").read_text(encoding="utf-8"))
    declared = [ast.literal_eval(node.value) for node in tree.body
                if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "SERVER_VERSION" for t in node.targets)]
    registry = json.loads((root / "server.json").read_text(encoding="utf-8"))
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if declared != [version] or registry["version"] != version or manifest["version"] != version:
        raise ValueError("MCP version differs across Python, PyPI, Registry, or MCPB metadata")
    for entry in registry.get("packages", []):
        if entry["version"] != version:
            raise ValueError("Registry package version differs from MCP source")
    return version


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--release-tag")
    p.add_argument("--github-version")
    p.add_argument("--pypi-version")
    args = p.parse_args()
    try:
        version = source_version()
        if args.release_tag and args.release_tag != "mcp-v" + version:
            raise ValueError("release tag does not name this exact MCP source version")
        if (args.github_version is None) != (args.pypi_version is None):
            raise ValueError("provide both observed release versions or neither")
        if args.github_version is not None and key(args.pypi_version) < key(args.github_version):
            raise ValueError(f"PyPI {args.pypi_version} trails GitHub MCP {args.github_version}")
        print(f"MCP source metadata aligned at {version}")
        return 0
    except (KeyError, ValueError) as exc:
        print(f"MCP release check failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
