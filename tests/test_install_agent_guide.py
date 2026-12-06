import os
from pathlib import Path
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
INSTALL = REPO / "scripts" / "install-agent-guide"
SKILL = Path("skills/falken-voice")


class InstallAgentGuideTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.env = {**os.environ, "HOME": str(self.home)}
        self.env.pop("CLAUDE_CONFIG_DIR", None)
        self.claude = self.home / ".claude" / SKILL
        self.codex = self.home / ".agents" / SKILL

    def install(self, check=True):
        return subprocess.run([INSTALL], cwd=self.home, env=self.env, capture_output=True,
                              text=True, check=check)

    def test_both_harnesses_reference_the_checkout_after_reinstall(self):
        self.install()
        self.install()
        for path in (self.claude, self.codex):
            self.assertTrue(path.is_symlink())
            self.assertTrue((path / "SKILL.md").samefile(REPO / SKILL / "SKILL.md"))

    def test_upgrade_from_existing_voice_only_links(self):
        for voice in (self.claude, self.codex):
            voice.parent.mkdir(parents=True)
            voice.symlink_to(REPO / SKILL, target_is_directory=True)
        self.install()
        for voice in (self.claude, self.codex):
            self.assertTrue((voice / "SKILL.md").samefile(REPO / SKILL / "SKILL.md"))
            sessions = voice.with_name("falken-sessions")
            self.assertTrue((sessions / "SKILL.md").samefile(REPO / "skills/falken-sessions/SKILL.md"))

    def test_terminal_and_external_voice_routes_in_both_harnesses(self):
        self.install()
        for voice in (self.claude, self.codex):
            sessions = voice.with_name("falken-sessions")
            self.assertTrue((sessions / "SKILL.md").samefile(REPO / "skills/falken-sessions/SKILL.md"))
            guide = (voice / "SKILL.md").read_text()
            self.assertIn("disable-model-invocation: true", guide.split("---")[1])
            self.assertIn("allow_implicit_invocation: false", (voice / "agents/openai.yaml").read_text())
            self.assertIn("../falken-sessions/SKILL.md", guide)
            self.assertIn("fv send", guide)
            self.assertNotIn("fv send", (sessions / "SKILL.md").read_text())

    def test_existing_session_skill_preserved_before_any_install(self):
        custom = self.codex.with_name("falken-sessions")
        custom.mkdir(parents=True)
        self.assertNotEqual(self.install(check=False).returncode, 0)
        self.assertFalse(self.claude.is_symlink())
        self.assertFalse(self.claude.with_name("falken-sessions").is_symlink())
        self.assertTrue(custom.is_dir())

    def test_existing_codex_skill_blocks_install_for_both(self):
        self.codex.mkdir(parents=True)
        custom = self.codex / "SKILL.md"
        custom.write_text("private custom guide")
        result = self.install(check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(custom.read_text(), "private custom guide")
        self.assertFalse(self.claude.exists())

    def test_preserves_dangling_claude_link(self):
        self.claude.parent.mkdir(parents=True)
        self.claude.symlink_to("missing-skill")
        self.assertNotEqual(self.install(check=False).returncode, 0)
        self.assertEqual(os.readlink(self.claude), "missing-skill")
        self.assertFalse(self.codex.exists())

    def test_harnesses_sharing_one_skills_directory(self):
        self.codex.parent.mkdir(parents=True)
        self.claude.parent.parent.mkdir(parents=True)
        self.claude.parent.symlink_to(self.codex.parent, target_is_directory=True)
        self.install()
        self.assertTrue((self.claude / "SKILL.md").samefile(self.codex / "SKILL.md"))

    def test_custom_claude_configuration(self):
        custom = self.home / "configuration"
        self.env["CLAUDE_CONFIG_DIR"] = str(custom)
        self.install()
        self.assertTrue((custom / SKILL / "SKILL.md").samefile(self.codex / "SKILL.md"))
        self.assertFalse(self.claude.exists())
