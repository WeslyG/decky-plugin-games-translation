import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


class PluginPackageTests(unittest.TestCase):
    def package(self, directory, *args):
        dist = directory / "dist"
        dist.mkdir(exist_ok=True)
        (dist / "index.js").write_text("export default () => ({});", encoding="utf-8")
        target = directory / "plugin.zip"
        subprocess.run([sys.executable, str(ROOT / "tools/build_package.py"), "--dist", str(dist),
                        "--output", str(target), *map(str, args)], check=True, cwd=directory,
                       capture_output=True)
        return ZipFile(target)

    def test_plugin_build_has_no_implicit_web_or_catalog_input(self):
        with TemporaryDirectory() as temporary, self.package(Path(temporary)) as archive:
            names = archive.namelist()
            self.assertIn("decky-game-voiceovers/src/backend/archive_contract.py", names)
            self.assertIn("decky-game-voiceovers/dist/index.js", names)
            self.assertNotIn("decky-game-voiceovers/catalog.json", names)
            self.assertNotIn("decky-game-voiceovers/steam-editions.json", names)

    def test_external_catalog_url_is_configurable(self):
        url = "https://example.test/catalog.json"
        with TemporaryDirectory() as temporary, self.package(Path(temporary), "--catalog-url", url) as archive:
            entry = archive.getinfo("decky-game-voiceovers/catalog-url.txt")
            self.assertEqual(archive.read(entry), (url + "\n").encode())
            self.assertEqual(entry.create_system, 3)
            self.assertEqual((entry.external_attr >> 16) & 0o777, 0o644)
            self.assertNotIn("decky-game-voiceovers/catalog.json", archive.namelist())
