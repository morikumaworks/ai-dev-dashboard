import json
from pathlib import Path
import re
from types import SimpleNamespace
import unittest

from dev_dashboard.issues import build_map
from dev_dashboard.notify import ACTION_URL
from windows.make_icon import icon


ROOT = Path(__file__).resolve().parents[1]
WINDOWS = ROOT / "windows"
SCRIPT = (WINDOWS / "launch.js").read_text(encoding="ascii")


class LaunchTests(unittest.TestCase):
    def test_ports(self):
        main = (ROOT / "dev_dashboard/__main__.py").read_text()
        port = re.search(r'"--port".*default=(\d+)', main)[1]
        self.assertEqual(port, "8780")
        self.assertEqual(ACTION_URL, f"http://localhost:{port}/?mode=action")
        self.assertEqual(re.search(r"var port = (\d+);", SCRIPT)[1], port)

    def test_fields(self):
        fields = json.loads(re.search(r"var fields = (.*);", SCRIPT)[1])
        self.assertCountEqual(fields, build_map(SimpleNamespace(snapshot=lambda: (0, []))).keys())

    def test_encodings(self):
        self.assertTrue(SCRIPT.isascii())
        self.assertTrue((WINDOWS / "setup.ps1").read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_icon(self):
        data = (WINDOWS / "icon.ico").read_bytes()
        self.assertEqual(data[:6], bytes([0, 0, 1, 0, 5, 0]))
        for i, size in enumerate([16, 24, 32, 48, 256]):
            self.assertEqual(data[6+i*16:8+i*16], bytes([size % 256]) * 2)
        self.assertEqual(data, icon())

    def test_install_marker(self):
        marker = SCRIPT.splitlines()[0]
        self.assertRegex(marker, r"^// .+")
        setup = (WINDOWS / "setup.ps1").read_text(encoding="utf-8-sig")
        self.assertIn(f"$marker = '{marker}'", setup)
