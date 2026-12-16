"""Offline worker smoke test. The web image intentionally omits this CLI."""
import shutil
import subprocess
import unittest


class OvertureCLI(unittest.TestCase):
    @unittest.skipUnless(shutil.which("overturemaps"), "worker dependencies only")
    def test_download_interface(self):
        result = subprocess.run(["overturemaps", "download", "--help"], check=True,
                                capture_output=True, text=True, timeout=30)
        for option in ("--bbox", "--type", "--output", "geojson"):
            self.assertIn(option, result.stdout)
