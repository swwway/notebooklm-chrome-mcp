"""The bundle and the registry card say what the project says."""
import hashlib
import importlib.util
import json
import re
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.version_info >= (3, 11), "packaging/build.py needs tomllib")
@unittest.skipUnless((ROOT / ".git").exists(), "the bundle is made of the files under git")
class Packaging(unittest.TestCase):
    def test_bundle_and_card(self):
        spec = importlib.util.spec_from_file_location("build", ROOT / "packaging/build.py")
        build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build)
        version = re.search(r'^version = "(.+)"$', (ROOT / "pyproject.toml").read_text(), re.M).group(1)
        with tempfile.TemporaryDirectory() as folder:
            bundle = build.build(Path(folder))
            card = json.loads(Path(folder, "server.json").read_text())
            sha = hashlib.sha256(bundle.read_bytes()).hexdigest()
            with zipfile.ZipFile(bundle) as z:
                names, manifest = set(z.namelist()), json.loads(z.read("manifest.json"))
        self.assertEqual({manifest["version"], card["version"], card["packages"][0]["version"]}, {version})
        self.assertIn(f'name = "{manifest["name"]}"\nversion = "{version}"', (ROOT / "uv.lock").read_text())
        self.assertEqual(card["packages"][0]["fileSha256"], sha)
        self.assertTrue(card["packages"][0]["identifier"].endswith(f"/v{version}/{bundle.name}"))
        self.assertEqual(card["websiteUrl"], "https://aspthea.com")
        self.assertLessEqual(len(card["description"]), 100)
        self.assertLessEqual({"LICENSE", "README.md", "pyproject.toml", "uv.lock", manifest["server"]["entry_point"]}, names)
        self.assertEqual({n.split("/")[0] for n in names},
                         {"LICENSE", "README.md", "manifest.json", "pyproject.toml", "serve.py", "src", "uv.lock"})
        env = manifest["server"]["mcp_config"]["env"]
        self.assertEqual(sorted(env.values()), sorted("${user_config.%s}" % k for k in manifest["user_config"]))
        source = "".join(p.read_text() for p in (ROOT / "src").rglob("*.py"))
        self.assertEqual([k for k in env if k not in source], [])


if __name__ == "__main__":
    unittest.main()
