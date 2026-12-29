import os
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from factory import cli
from factory.engine import SOURCE, WORKFLOW_FILES

ROOT = Path(__file__).resolve().parents[1]


class InstallTest(unittest.TestCase):
    def test_site_contains_a_complete_package_and_points_to_it(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        self.addCleanup(sys.path.remove, str(ROOT / "scripts"))
        import build_site
        with tempfile.TemporaryDirectory() as name:
            site = build_site.build("https://faustyna.example/", Path(name) / "site")
            package = next(site.glob("*.whl"))
            files = set(zipfile.ZipFile(package).namelist())
            for relative in WORKFLOW_FILES:
                for path in (SOURCE / relative).rglob("*"):
                    if path.is_file():
                        self.assertIn(f"factory/bundle/{path.relative_to(SOURCE)}", files)
            self.assertIn("factory/static/index.html", files)
            script = (site / "install.sh").read_text()
            self.assertIn("https://faustyna.example}", script)
            self.assertIn(package.name, script)
            page = (site / "index.html").read_text()
            self.assertIn("curl -fsSL https://faustyna.example/install.sh | bash", page)
            self.assertNotIn("__", script + page)
            subprocess.run(["bash", "-n", site / "install.sh"], check=True)

    def test_site_address_cannot_inject_shell(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("site_builder", ROOT / "scripts/build_site.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as name, self.assertRaises(SystemExit):
            module.build('https://x.example/";id;"', Path(name) / "site")

    def test_own_node_is_used_only_when_the_system_one_is_missing_or_old(self):
        with tempfile.TemporaryDirectory() as name:
            own, system = Path(name) / "own/bin", Path(name) / "system"
            own.mkdir(parents=True)
            system.mkdir()
            (own / "node").touch()
            for version, first in ((None, own), ("v16.1.0", own), ("v24.1.0", system)):
                if version:
                    node = system / "node"
                    node.write_text(f"#!/bin/sh\necho {version}\n")
                    node.chmod(node.stat().st_mode | stat.S_IXUSR)
                with mock.patch.dict(os.environ, PATH=str(system)), mock.patch.object(sys, "prefix", str(own.parent)):
                    cli.prepare_path()
                    self.assertEqual(os.environ["PATH"].split(os.pathsep)[0], str(first))


if __name__ == "__main__":
    unittest.main()
