"""Exercise provider hook configuration without starting a model turn."""
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import tempfile
import time
import unittest

BIN = Path(__file__).resolve().parents[1] / 'bin'


class ProviderLauncherTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        self.home = self.root / "Operator's $work files"
        self.bin = self.home / 'bin'
        self.bin.mkdir(parents=True)
        self.profile = self.home / '.codex'
        self.profile.mkdir()
        self.env = dict(HOME=str(self.home), CODEX_HOME=str(self.profile),
                        PATH=str(self.bin) + os.pathsep + os.environ['PATH'],
                        SHELL='/bin/sh', TMPDIR=str(self.root))

    def install_tmux_fixture(self):
        tmux = self.bin / 'tmux'
        tmux.write_text('#!/bin/sh\necho fixture\n')
        tmux.chmod(0o755)

    @unittest.skipUnless(shutil.which('claude') and shutil.which('sandbox-exec'),
                         'requires native Claude Code and the macOS offline sandbox')
    def test_native_claude_fires_existing_hook_alongside_falken(self):
        self.install_tmux_fixture()
        (self.bin / 'claude-state-hook').symlink_to(BIN / 'claude-state-hook')
        profile = self.home / '.claude'
        profile.mkdir()
        settings = {
            'permissions': {'defaultMode': 'default', 'deny': ['Bash(false)']},
            'hooks': {'SessionStart': [
                {'hooks': [{'type': 'command', 'command': 'echo ran > "$HOME/native-start"'}]},
                {'hooks': [{'type': 'command', 'command': '"$HOME/bin/claude-state-hook"'}]},
            ]},
        }
        (profile / 'settings.json').write_text(json.dumps(settings))
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(profile), TMUX_PANE='%9',
                   ANTHROPIC_BASE_URL='http://127.0.0.1:1', ANTHROPIC_API_KEY='fixture',
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',
                   DISABLE_AUTOUPDATER='1')
        # --init-only runs startup hooks without a turn. Restrict even managed
        # hooks on the host to the disposable fixture for writes, with no network.
        policy = ('(version 1)(allow default)(deny network*)(deny file-write*)'
                  '(allow file-write* (subpath ' + json.dumps(str(self.root)) + ')'
                  ' (literal "/dev/null"))')
        subprocess.run(['sandbox-exec', '-p', policy, 'claude', '--init-only'],
                       cwd=self.project, env=env, capture_output=True, check=True, timeout=20)
        self.assertEqual((self.home / 'native-start').read_text().strip(), 'ran')
        self.assertEqual((profile / 'agent-state/fixture').read_text().strip(), 'idle')
        self.assertEqual(json.loads((profile / 'settings.json').read_text()), settings)

    def test_ordinary_launch_only_adds_hook_settings_and_forwards_arguments(self):
        codex = self.bin / 'codex'
        codex.write_text('#!/bin/sh\nprintf "%s\\0" "$@"\n')
        codex.chmod(0o755)
        args = ['--profile', 'work', 'resume', 'session with spaces']
        output = subprocess.check_output([BIN / 'codex-falken', *args], env=self.env)
        passed = output.decode().rstrip('\0').split('\0')
        self.assertEqual(passed[-len(args):], args)
        settings = passed[:-len(args)]
        self.assertTrue(settings)
        self.assertEqual(settings[::2], ['-c'] * len(settings[1::2]))
        self.assertTrue(all(setting.startswith('hooks.') for setting in settings[1::2]))

    @unittest.skipUnless(shutil.which('codex'), 'Codex CLI is optional')
    def test_native_hooks_and_policy_survive_and_falken_publishes_state(self):
        # Native settings and a trusted project handle the same event as Falken. The provider itself
        # reports the retained commands, their trust, and the effective permissions.
        config = ('approval_policy="on-request"\nsandbox_mode="read-only"\n[hooks]\n'
                  'SessionStart=[{hooks=[{type="command",command="echo inline-native"}]}]\n')
        config += '\n[projects.' + json.dumps(str(self.project)) + ']\ntrust_level="trusted"\n'
        (self.profile / 'config.toml').write_text(config)
        (self.project / '.git').mkdir()
        project = self.project / '.codex'
        project.mkdir()
        (project / 'hooks.json').write_text(json.dumps({'hooks': {'SessionStart': [
            {'hooks': [{'type': 'command', 'command': 'echo project-native'}]}
        ]}}))
        (self.profile / 'hooks.json').write_text(json.dumps({'hooks': {'SessionStart': [
            {'hooks': [{'type': 'command', 'command': 'echo file-native'}]}
        ]}}))
        for name in ['codex-state-hook', 'tmux-state-sync']:
            (self.bin / name).symlink_to(BIN / name)
        self.install_tmux_fixture()
        proc = subprocess.Popen([BIN / 'codex-falken', 'app-server', '--stdio'],
                                cwd=self.project, env=self.env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        try:
            def request(number, method, params):
                message = {'id': number, 'method': method, 'params': params}
                proc.stdin.write(json.dumps(message).encode() + b'\n')
                deadline = time.monotonic() + 12
                while select.select([proc.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                    line = proc.stdout.readline()
                    self.assertTrue(line, 'Codex closed before replying to ' + method)
                    record = json.loads(line)
                    if record.get('id') == number:
                        self.assertNotIn('error', record)
                        return record['result']
                self.fail('Codex timed out on ' + method)

            request(1, 'initialize', {'clientInfo': {'name': 'fixture', 'version': '1'},
                                      'capabilities': {'experimentalApi': True}})
            hooks = request(2, 'hooks/list', {'cwds': [str(self.project)]})['data'][0]
            self.assertEqual(hooks['errors'], [])
            native = [h for h in hooks['hooks'] if h['source'] == 'user']
            self.assertEqual({h['command'] for h in native}, {'echo inline-native', 'echo file-native'})
            project_hooks = [h for h in hooks['hooks'] if h['source'] == 'project']
            self.assertEqual([h['command'] for h in project_hooks], ['echo project-native'])
            falken = [h for h in hooks['hooks'] if h['source'] == 'sessionFlags']
            self.assertEqual({h['eventName'] for h in falken}, {
                'sessionStart', 'userPromptSubmit', 'preToolUse', 'postToolUse',
                'permissionRequest', 'stop', 'sessionEnd'})
            self.assertTrue(all(h['enabled'] and h['trustStatus'] == 'untrusted' for h in native + project_hooks + falken))
            effective = request(3, 'config/read', {'cwd': str(self.project)})['config']
            self.assertEqual(effective['sandbox_mode'], 'read-only')
            self.assertEqual(effective['approval_policy'], 'on-request')
        finally:
            proc.terminate()
            proc.communicate(timeout=10)

        # Exercise the command returned by the provider without trusting or running
        # hooks from the host. A home containing shell metacharacters still works.
        command = next(h['command'] for h in falken if h['eventName'] == 'sessionStart')
        subprocess.run(['/bin/sh', '-c', command], input='{"hook_event_name":"SessionStart"}',
                       text=True, capture_output=True, check=True, cwd=self.project,
                       env=dict(self.env, TMUX_PANE='%9'))
        self.assertEqual((self.home / '.claude/agent-state/fixture').read_text().strip(), 'idle')
