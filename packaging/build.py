"""Builds dist/<name>-<version>.mcpb and dist/server.json (the card for the MCP registry), both with the version of pyproject.toml.

  python3 packaging/build.py            # Python 3.11 or newer, no packages needed
"""
import hashlib
import json
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ALWAYS = ["LICENSE", "README.md", "pyproject.toml", "uv.lock"]


def build(out):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    name, version = project["name"], project["version"]
    manifest = json.loads((ROOT / "packaging/manifest.json").read_text()) | {"version": version}
    sources = subprocess.run(["git", "ls-files", "-z", "src"], cwd=ROOT, check=True, capture_output=True, text=True).stdout
    files = {path: (ROOT / path).read_bytes() for path in [*ALWAYS, *sources.split("\0")[:-1]]}
    files["serve.py"] = (ROOT / "packaging/serve.py").read_bytes()
    files["manifest.json"] = json.dumps(manifest, indent=2, ensure_ascii=False).encode()

    out.mkdir(parents=True, exist_ok=True)
    bundle = out / f"{name}-{version}.mcpb"
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(files):
            entry = zipfile.ZipInfo(path, (2020, 1, 1, 0, 0, 0))
            entry.external_attr = 0o644 << 16
            z.writestr(entry, files[path], zipfile.ZIP_DEFLATED)

    card = json.loads((ROOT / "packaging/server.json").read_text()) | {"version": version}
    card["packages"] = [{
        "registryType": "mcpb",
        "identifier": f"{project['urls']['Repository']}/releases/download/v{version}/{bundle.name}",
        "version": version,
        "fileSha256": hashlib.sha256(bundle.read_bytes()).hexdigest(),
        "transport": {"type": "stdio"}}]
    (out / "server.json").write_text(json.dumps(card, indent=2, ensure_ascii=False) + "\n")
    return bundle


if __name__ == "__main__":
    print(build(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "dist"))
