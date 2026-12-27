"""Windows installer smoke tests, always against disposable profiles."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "dist/KritaBoost-1.1.0-beta.4-Windows.zip"


@unittest.skipUnless(os.name == "nt" and BUNDLE.exists(), "Windows bundle required")
class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="kritaboost-test-", dir=ROOT / "checks" if (ROOT / "checks").exists() else None)
        self.base = Path(self.temp.name)
        self.bundle = self.base / "bundle with spaces"
        self.profile = self.base / "fake profile"
        with zipfile.ZipFile(BUNDLE) as z:
            self.assertTrue(all(not Path(n).is_absolute() and ".." not in Path(n).parts for n in z.namelist()))
            z.extractall(self.bundle)
        self.manifest = json.loads((self.bundle / "payload/files.sha256").read_text(encoding="utf-8"))

    def tearDown(self):
        self.temp.cleanup()

    def run_installer(self, running=False):
        env = os.environ.copy()
        env["KB_TEST_ROOT"] = str(self.profile)
        env["KB_TEST_RUNNING"] = "1" if running else "0"
        return subprocess.run(["cmd.exe", "/d", "/c", "call", str(self.bundle / "Install-KritaBoost.cmd"), "--test"],
                              env=env, capture_output=True, text=True, timeout=60, errors="replace")

    def verify_installed(self):
        for name, digest in self.manifest.items():
            self.assertEqual(hashlib.sha256((self.profile / "pykrita" / name).read_bytes()).hexdigest(), digest)
        self.assertFalse((self.profile / "kritarc").exists())

    def test_fresh_install(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.verify_installed()

    def test_update_preserves_backup_and_unrelated_files(self):
        self.assertEqual(self.run_installer().returncode, 0)
        changed = self.profile / "pykrita/kritaboost/core.py"
        changed.write_bytes(b"# older custom version\n")
        unrelated = self.profile / "pykrita/unrelated.txt"
        unrelated.write_bytes(b"keep")
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.verify_installed()
        backups = list((self.profile / "kritaboost-backups").glob("*/kritaboost/core.py"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"# older custom version\n")
        self.assertEqual(unrelated.read_bytes(), b"keep")

    def test_running_check(self):
        result = self.run_installer(running=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.profile.exists())

    def test_corrupted_video_helper_rejected(self):
        target = self.bundle / "payload/kritaboost/KBVideoCapture.exe"
        if not target.is_file():
            self.skipTest("native video helper not packaged")
        target.write_bytes(b"damaged video helper")
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.profile.exists())

    def test_corrupted_native_helper_rejected(self):
        target = self.bundle / "payload/kritaboost/KBWindowCapture.exe"
        if not target.is_file():
            self.skipTest("native capture helper not packaged")
        target.write_bytes(b"damaged helper")
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.profile.exists())

    def test_corrupted_payload_rejected(self):
        (self.bundle / "payload/kritaboost/core.py").write_bytes(b"broken")
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.profile.exists())


if __name__ == "__main__":
    unittest.main()
