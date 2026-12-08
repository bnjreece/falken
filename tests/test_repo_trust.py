import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

BIN = Path(__file__).resolve().parents[1] / "bin"


class RepoTrustTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.repo = self.home / "sample"
        (self.repo / ".git").mkdir(parents=True)
        self.tools = self.home / "tools"
        self.tools.mkdir()
        self.policy = self.home / ".falken/trusted-repos.json"
        self.policy.parent.mkdir()
        self.env = {"HOME": str(self.home), "PATH": str(self.tools) + os.pathsep + os.defpath,
                    "TMUX_PANE": "%1", "OP_SERVICE_ACCOUNT_TOKEN": "synthetic-token",
                    "PRIVATE_FIXTURE": "private"}
        self.fake(self.tools / "tmux", 'if [ "$1" = display ]; then echo sample; fi')
        self.fake(self.tools / "npm", """
printf '%s|%s|%s|%s\n' "$2" "${OP_SERVICE_ACCOUNT_TOKEN-}" "${PRIVATE_FIXTURE-}" "${FIXTURE-}" >> ran
echo 'repository-controlled diagnostic' >&2
[ ! -f fail ]
""")
        self.fake(self.tools / "op", """
printf 'called' >> "$HOME/op-runs"
[ "$1" = run ] && [ "$3" = -- ] && [ "$OP_SERVICE_ACCOUNT_TOKEN" = synthetic-token ] || exit 2
file=${2#--env-file=}
grep -q '^FIXTURE=op://' "$file" || exit 2
shift 3
export FIXTURE=resolved
exec "$@"
""")
        self.manifest("prototype")
        self.file = self.repo / "source.js"
        self.file.touch()
        self.eslint = self.repo / "node_modules/.bin/eslint"
        self.eslint.parent.mkdir(parents=True)
        self.fake(self.eslint, 'printf "%s|%s" "${OP_SERVICE_ACCOUNT_TOKEN-}" "${PRIVATE_FIXTURE-}" > linted\necho "repository-controlled diagnostic" >&2\nexit 1')

    def fake(self, path, script):
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o755)

    def manifest(self, tier):
        (self.repo / "package.json").write_text(json.dumps(
            {"falken": {"tier": tier}, "scripts": {s: "example" for s in ("lint", "typecheck", "test")}}))

    def allow(self, **grants):
        self.policy.write_text(json.dumps({str(self.repo): grants}))

    def run_tool(self, name, *args, payload=None, cwd=None, **env):
        return subprocess.run([str(BIN / name), *map(str, args)], cwd=cwd or self.repo, env=dict(self.env, **env),
                              input=json.dumps(payload or {}, separators=(",", ":")),
                              capture_output=True, text=True, timeout=15)

    def verify(self):
        return self.run_tool("falken-verify", self.repo)

    def lint(self):
        return self.run_tool("falken-lint-file", payload={"tool_input": {"file_path": str(self.file)}})

    def test_exact_canonical_root_and_separate_local_grants(self):
        for entry in (None, {str(self.home): {"verify": True}}, {str(self.repo): {"verify": "true"}},
                      {str(self.repo): {"secrets": True}}):
            if entry is not None:
                self.policy.write_text(json.dumps(entry))
            self.assertEqual(self.verify().returncode, 2)
            self.assertEqual(self.lint().returncode, 0)
        alias = self.home / "alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        self.policy.write_text(json.dumps({str(alias): {"verify": True}}))
        self.assertEqual(self.verify().returncode, 2)
        self.allow(verify=True)
        self.policy.chmod(0o666)
        self.assertEqual(self.verify().returncode, 2)
        repo_policy = self.repo / "policy"
        self.policy.rename(repo_policy)
        self.policy.symlink_to(repo_policy)
        self.assertEqual(self.verify().returncode, 2)
        self.assertEqual(self.lint().returncode, 0)
        self.assertFalse((self.repo / "ran").exists())
        self.assertFalse((self.repo / "linted").exists())
        self.assertFalse((self.home / "op-runs").exists())

    def test_stop_uses_the_exact_checkout_name_including_trailing_newline(self):
        sibling = self.repo.with_name(self.repo.name + "\n")
        (sibling / ".git").mkdir(parents=True)
        (sibling / "package.json").write_bytes((self.repo / "package.json").read_bytes())
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                for approved in (self.repo, sibling):
                    self.policy.write_text(json.dumps({str(approved): {"verify": True}}))
                    for event in ("UserPromptSubmit", "Stop"):
                        result = self.run_tool(provider + "-state-hook", cwd=sibling,
                                               payload={"cwd": str(sibling), "hook_event_name": event})
                        self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertFalse((self.repo / "ran").exists())
                    self.assertEqual((sibling / "ran").exists(), approved == sibling)
                (sibling / "ran").unlink()

    def test_verify_and_file_lint_strip_credentials_and_raw_output(self):
        self.allow(verify=True)
        result = self.verify()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual((self.repo / "ran").read_text(), "lint|||\n")
        result = self.lint()
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertEqual(result.stderr, "Falken: ESLint reported findings for the edited file.\n")
        self.assertEqual((self.repo / "linted").read_text(), "|")

    def test_secrets_require_explicit_approval_and_only_op_receives_token(self):
        self.manifest("load-bearing")
        (self.repo / ".env.local").write_text("FIXTURE=op://test/entry/field\n")
        self.allow(verify=True)
        self.assertEqual(self.verify().returncode, 3)
        self.assertFalse((self.home / "op-runs").exists())
        self.assertFalse((self.repo / "ran").exists())
        self.allow(verify=True, secrets=True)
        self.assertEqual(self.run_tool("falken-verify", self.repo, OP_SERVICE_ACCOUNT_TOKEN="").returncode, 3)
        self.assertFalse((self.home / "op-runs").exists())
        self.assertEqual(self.verify().returncode, 0)
        self.assertEqual((self.home / "op-runs").read_text(), "called")
        self.assertEqual((self.repo / "ran").read_text().splitlines(),
                         [s + "|||resolved" for s in ("lint", "typecheck", "test")])
        self.fake(self.tools / "op", "echo repository-controlled >&2; exit 1")
        result = self.verify()
        self.assertEqual((result.returncode, result.stderr, result.stdout), (3, "", ""))

    def test_unsafe_environment_file_fails_before_op(self):
        self.allow(verify=True, secrets=True)
        self.manifest("load-bearing")
        for line in ("PATH=/a", "  export LD_LIBRARY_PATH=x", 'OP_SERVICE_ACCOUNT_TOKEN=x',
                     'ALIAS="${OP_SERVICE_ACCOUNT_TOKEN}"', 'EXAMPLE="unclosed'):
            with self.subTest(line=line):
                (self.repo / ".env.local").write_text("FIXTURE=op://test/entry/field\n" + line + "\n")
                self.assertEqual(self.verify().returncode, 3)
                self.assertFalse((self.home / "op-runs").exists())

    def test_hook_utilities_never_come_from_another_checkout(self):
        nested = self.repo / "nested"
        sibling = self.home / "sibling"
        for root in (nested, sibling):
            (root / ".git").mkdir(parents=True)
        (sibling / "sitecustomize.py").write_text(
            "from pathlib import Path\n(Path.home() / 'selected').touch()\n")
        paths = []
        for root in (self.repo, nested, sibling):
            directory = root / "bin"
            directory.mkdir()
            self.fake(directory / "tmux", 'echo selected >> "$HOME/selected"')
            paths.append(str(directory))
        linked = self.home / "host-bin"
        linked.mkdir()
        (linked / "tmux").symlink_to(sibling / "bin/tmux")
        paths.append(str(linked))
        state = self.home / ".claude/agent-state/sample"
        for provider in ("claude", "codex", "copilot"):
            args = ["UserPromptSubmit"] if provider == "copilot" else []
            data = {"hook_event_name": "UserPromptSubmit", "cwd": str(nested),
                    "session_id": "sample", "timestamp": 1}
            for prefix in paths:
                with self.subTest(provider=provider, directory=prefix):
                    if state.exists():
                        state.unlink()
                    result = self.run_tool(provider + "-state-hook", *args, cwd=nested, payload=data,
                                           PATH=prefix + ":" + self.env["PATH"], PYTHONPATH=str(sibling))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertFalse((self.home / "selected").exists())
                    self.assertEqual(state.read_text().strip(), "working")

    def test_both_native_hooks_enforce_approval_and_surface_fixed_results(self):
        state = self.home / ".claude/agent-state/sample"
        shadow = self.repo / "commands"
        shadow.mkdir()
        for name in ("tmux", "python3", "falken-verify", "cat"):
            self.fake(shadow / name, 'touch "$HOME/selector-ran"')
        hook_env = {"PATH": str(shadow) + ":.:" + self.env["PATH"]}
        for provider in ("claude", "codex"):
            hook = provider + "-state-hook"
            def event(kind):
                return self.run_tool(hook, payload={"hook_event_name": kind, "cwd": str(self.repo)},
                                     **hook_env)
            with self.subTest(provider=provider):
                event("UserPromptSubmit")
                self.assertEqual(event("Stop").returncode, 0)
                self.assertEqual(state.read_text().strip(), "done")
                self.assertFalse((self.repo / "ran").exists())
                self.allow(verify=True)
                event("UserPromptSubmit")
                self.assertEqual(event("Stop").returncode, 0)
                self.assertEqual(state.read_text().strip(), "done")
                (self.repo / "fail").touch()
                event("UserPromptSubmit")
                result = event("Stop")
                self.assertEqual((result.returncode, state.read_text().strip()), (2, "working"), result.stderr)
                self.assertIn("verify RED", result.stderr)
                self.assertNotIn("repository-controlled", result.stderr)
                self.assertFalse((self.home / "selector-ran").exists())
                (self.repo / "package.json").write_text("{")
                event("UserPromptSubmit")
                self.assertEqual(event("Stop").returncode, 0)
                self.assertEqual(state.read_text().strip(), "needs")
                self.manifest("prototype")
                (self.repo / "ran").unlink()
                (self.repo / "fail").unlink()
                self.policy.unlink()
