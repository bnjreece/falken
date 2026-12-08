import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class InstallCommandsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.bin = self.home / "bin"

    def install(self, *args, check=True):
        return subprocess.run([ROOT / "scripts/install-commands", *args],
                              env={**os.environ, "HOME": str(self.home)},
                              capture_output=True, check=check)

    def test_standard_and_bypass_installs(self):
        self.install()
        for command in ("codex-falken", "copilot-falken", "claude-state-hook", "fv"):
            self.assertTrue((self.bin / command).samefile(ROOT / "bin" / command))
        for command in ("xsd", "ghsd"):
            self.assertFalse((self.bin / command).is_symlink())
        self.install("--with-bypass-launchers")
        self.install()
        for command in ("xsd", "ghsd"):
            self.assertTrue((self.bin / command).samefile(ROOT / "bin" / command))

    def test_conflict_is_preserved_without_partial_install(self):
        self.bin.mkdir()
        (self.bin / "wrap").symlink_to("my-missing-script")
        self.assertNotEqual(self.install(check=False).returncode, 0)
        self.assertEqual(list(self.bin.iterdir()), [self.bin / "wrap"])
        self.assertEqual(os.readlink(self.bin / "wrap"), "my-missing-script")
