import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BOARD = ROOT / "bin/tmux-switch"
APP = runpy.run_path(str(BOARD))
TMUX = shutil.which("tmux")


class BoardTests(unittest.TestCase):
    def test_providers_and_unknown_use_only_display_metadata(self):
        fields = ["claude", "codex", "copilot", "node"]
        def read(*args, **kwargs):
            reply = ""
            if args[0] == "list-sessions":
                reply = "\n".join(f"${i}" for i in range(4))
            elif args[0] == "display-message":
                index = int(args[3][1:-1])
                reply = f"sample{index}\tworking\t{fields[index]}\n"
            elif args[0] != "show-options":
                self.fail(args)
            return subprocess.CompletedProcess(args, 0, stdout=reply)
        with mock.patch.dict(APP["sessions"].__globals__, tmux=read):
            board = APP["sessions"]()
        for cols, expected in [(42, ["CC", "CX", "GH", "?"]),
                               (100, ["Claude", "Codex", "Copilot", "Unknown"])]:
            self.assertEqual([r.split()[-1] for _, r in APP["rows"](board, cols)], expected)


@unittest.skipUnless(TMUX, "requires installed tmux")
class IsolatedServer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.env = {"HOME": str(self.home), "TMUX_TMPDIR": str(self.home),
                    "PATH": os.environ["PATH"], "SHELL": "/bin/sh", "LANG": "en_US.UTF-8"}
        self.addCleanup(subprocess.run, [TMUX, "-N", "kill-server"], env=self.env,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.ids = {}
        for name in ("first", "second", "orchestrator"):
            self.ids[name] = subprocess.check_output(
                [TMUX, "-f", "/dev/null", "new-session", "-dP", "-F", "#{session_id}",
                 "-s", name, "-c", str(self.home), "/bin/sleep 180"], env=self.env, text=True).strip()

    def board(self, *args, check=True):
        return subprocess.run([BOARD, *args], env=self.env, capture_output=True, text=True, check=check)

    def test_mark_filter_pin_and_closed_session(self):
        self.assertTrue(self.board("--list").stdout.startswith("orchestrator"))
        self.board("--mark", "done", "--session", self.ids["second"])
        self.assertEqual(self.board("--list", "--state", "done").stdout.split(),
                         ["second", "done", "Unknown", self.ids["second"]])
        self.board("--orchestrator", "--session", self.ids["first"])
        listing = self.board("--list").stdout.splitlines()
        self.assertTrue(listing[0].startswith("first"))
        self.assertIn("Orchestrator", listing[0])
        self.assertTrue(listing[1].startswith("second"))
        self.assertNotEqual(self.board("--mark", "working", check=False).returncode, 0)
        self.assertNotEqual(self.board("--mark", "working", "--session", "first", check=False).returncode, 0)
        subprocess.run([TMUX, "kill-session", "-t", self.ids["second"]], env=self.env, check=True)
        self.assertEqual(self.board("--list", "--state", "done").stdout, "")
        self.assertFalse((self.home / ".claude").exists())
        self.assertFalse((self.home / ".falken").exists())

    def test_selection_switches_only_to_offered_id(self):
        tools = self.home / "tools"
        tools.mkdir()
        wrapper = tools / "tmux"
        wrapper.write_text('#!/bin/sh\nif [ "$2" = switch-client ]; then echo "$4" > "$HOME/selected"; '
                           'else exec "$REAL_TMUX" "$@"; fi\n')
        wrapper.chmod(0o755)
        picker = tools / "fzf"
        picker.write_text('#!/bin/sh\n[ -z "$FZF_DEFAULT_OPTS" ] || exit 1\nhead -1\n')
        picker.chmod(0o755)
        self.env.update(PATH=str(tools) + ":" + self.env["PATH"], REAL_TMUX=TMUX,
                        FZF_DEFAULT_OPTS="fixture")
        self.board()
        selected = self.home / "selected"
        self.assertEqual(selected.read_text().strip(), self.ids["orchestrator"])
        selected.unlink()
        picker.write_text('#!/bin/sh\nprintf "%s\\n" "invalid result"\n')
        self.board()
        self.assertFalse(selected.exists())
