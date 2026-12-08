import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FV = ROOT / 'bin' / 'fv'
SWITCH = ROOT / 'bin' / 'tmux-switch'


class SessionIndicatorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.env = {k: v for k, v in os.environ.items() if k not in ('TMUX', 'TMUX_PANE')}
        self.env.update(HOME=str(self.home), TMUX_TMPDIR=str(self.home), PATH=str(self.home) + ':' + self.env['PATH'])
        self.board = self.home / '.claude' / 'agent-state'
        self.board.mkdir(parents=True)
        # Give real isolated tmux panes a deterministic foreground process snapshot.
        ps = self.home / 'ps'
        ps.write_text('#!/bin/sh\ncat "$HOME/processes"\n')
        ps.chmod(0o755)
        self.processes = self.home / 'processes'
        self.processes.touch()
        self.addCleanup(subprocess.run, ['tmux', 'kill-server'], env=self.env, capture_output=True)

    def call(self, *args, check=True, **env):
        return subprocess.run(args, env=dict(self.env, **env), capture_output=True,
                              text=True, timeout=10, check=check)

    def session(self, name, program, state):
        self.call('tmux', '-f', '/dev/null', 'new-session', '-d', '-s', name, 'sleep 120')
        pid, tty = self.call('tmux', 'display-message', '-p', '-t', '=' + name + ':',
                             '#{pane_pid} #{pane_tty}').stdout.split()
        with self.processes.open('a') as f:
            f.write(f'{pid} 1 {pid} {pid} {Path(tty).name} {program}\n')
        (self.board / name).write_text(state + '\n')

    def rows(self, narrow=False):
        text = self.call(SWITCH, '--list', FALKEN_SWITCH_NARROW=str(int(narrow))).stdout
        result = {}
        for line in re.sub(r'\x1b\[[0-9;]*m', '', text).splitlines():
            display, name = line.split('\t')
            result[name] = display
        return result

    def test_independent_indicators_in_wide_phone_and_voice_views(self):
        sessions = [('design', 'claude', 'Claude', 'CC'),
                    ('planning-with-a-long-name', 'node /example/bin/codex.js', 'Codex', 'CX'),
                    ('tools', 'copilot', 'Copilot', 'GH'),
                    ('codex-in-name-only', 'node unrelated.js', 'Unknown', '?')]
        for name, program, _, _ in sessions:
            self.session(name, program, 'wrapped')
        for name, _, _, _ in sessions:
            with self.subTest(coordinator=name):
                self.call(FV, 'orchestrator', 'set', name)
                self.assertEqual(self.call(FV, 'orchestrator').stdout.strip(), 'Orchestrator: ' + name)
                wide, narrow = self.rows(), self.rows(True)
                status = self.call(FV, 'status').stdout.splitlines()[1:]
                for key, _, label, short in sessions:
                    for line, width, provider, role in ((wide[key], 24, label, 'Orchestrator'),
                                                         (narrow[key], 12, short, 'ORCH')):
                        prefix = key if len(key) <= width else key[:width - 1] + '…'
                        self.assertEqual(line[:width], prefix.ljust(width))
                        self.assertEqual(line[width + 1:width + 8], 'wrapped')
                        self.assertEqual(line[width + 15:].split()[0], provider)
                        self.assertEqual(role in line.split(), key == name)
                        if len(key) > width:
                            self.assertTrue(line.endswith(key))
                    row = next(line for line in status if line.startswith(key + ' - '))
                    self.assertIn('wrapped', row)
                    if label != 'Unknown':
                        self.assertNotIn('cannot identify the foreground program', row)
                    self.assertEqual('orchestrator' in row.split(' - '), key == name)
                    self.assertIn({'CC': 'claude', 'CX': 'codex', 'GH': 'copilot',
                                   '?': 'unknown harness'}[short], row.split(' - '))
                    self.assertEqual((self.board / key).read_text(), 'wrapped\n')

    def test_done_and_needs_share_columns_and_long_names_still_match(self):
        self.session('design', 'claude', 'needs')
        long_name = 'planning-with-a-distinctive-suffix'
        self.session(long_name, 'codex', 'done')
        (self.home / '.claude/agent-tracks').write_text('2\t' + long_name + '\n')
        for narrow in (True, False):
            rows = self.rows(narrow)
            done, needs = rows[long_name], rows['design']
            self.assertEqual(done.index('done'), needs.index('needs'))
            # The hand occupies two display cells.
            self.assertEqual(done.index('CX' if narrow else 'Codex'),
                             needs.index('CC' if narrow else 'Claude') + 1)
            self.assertIn('✓', done)
            self.assertIn('[2]', done)
            match = self.call(SWITCH, '--list', FALKEN_SWITCH_NARROW=str(int(narrow))).stdout
            result = subprocess.run(['fzf', '--ansi', '--delimiter=\t', '--with-nth=1',
                                     '--filter=distinctive-suffix'], input=match, env=self.env,
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.rstrip('\n').split('\t')[1], long_name)

    def test_switcher_pins_only_the_matching_orchestrator(self):
        self.session('track', 'claude', 'idle')
        self.session('team-fix', 'copilot', 'needs')
        self.session('team-build', 'claude', 'working')
        self.session('team-plan', 'codex', 'wrapped')
        (self.home / '.claude/agent-tracks').write_text('1\ttrack\n')
        # Untracked idle sessions tie on all three numeric keys. Labels must not break the tie.
        for name, harness in [('aaa', 'codex'), ('zzz', 'claude')]:
            self.session(name, harness, 'idle')
            (self.board / name).unlink()
        ordinary = ['track', 'team-fix', 'team-build', 'aaa', 'zzz', 'team-plan']
        state_filter = self.home / '.claude/falken-switcher-filter'

        for narrow in (False, True):
            with self.subTest(narrow=narrow):
                self.assertEqual(list(self.rows(narrow)), ordinary)
                for coordinator in ('team-plan', 'team-build', 'team-fix', 'track'):
                    self.call(FV, 'orchestrator', 'set', coordinator)
                    expected = [coordinator] + [s for s in ordinary if s != coordinator]
                    rows = self.rows(narrow)
                    self.assertEqual(list(rows), expected)
                    # fzf's text search, including when the coordinator does not match.
                    matches = subprocess.run(
                        ['fzf', '--no-sort', '--delimiter=\t', '--with-nth=1', '--filter=team'],
                        input=''.join(f'{display}\t{name}\n' for name, display in rows.items()),
                        env=self.env, capture_output=True, text=True, check=True, timeout=10)
                    self.assertEqual([line.split('\t')[1] for line in matches.stdout.splitlines()],
                                     [s for s in expected if s.startswith('team-')])
                    state_filter.write_text('working needs')
                    self.assertEqual(list(self.rows(narrow)),
                                     [s for s in expected if s in ('team-build', 'team-fix')])
                    state_filter.unlink()
                self.call(FV, 'orchestrator', 'clear')
                self.assertEqual(list(self.rows(narrow)), ordinary)

    def test_unreadable_process_list_keeps_sessions_selectable(self):
        for name, program in [('design', 'claude'), ('planning', 'codex'), ('tools', 'copilot')]:
            self.session(name, program, 'wrapped')
        self.call(FV, 'orchestrator', 'set', 'planning')
        with self.processes.open('ab') as f:
            f.write(b'99 1 99 99 tty99 bad-\xff\n')
        for narrow in (False, True):
            rows = self.rows(narrow)
            self.assertEqual(list(rows), ['planning', 'design', 'tools'])
            self.assertTrue(all(('?' if narrow else 'Unknown') in display.split() for display in rows.values()))
            self.assertIn('ORCH' if narrow else 'Orchestrator', rows['planning'].split())

    def test_codex_launcher_needing_input_is_listed_without_claiming_thread_ownership(self):
        self.session('planning', 'node /example/bin/codex.js', 'needs')
        self.call(FV, 'orchestrator', 'set', 'planning')
        summary, row = self.call(FV, 'status').stdout.splitlines()
        self.assertIn('Needs you: planning.', summary)
        self.assertRegex(row, r'^planning - needs you for [0-9]+s - codex - orchestrator$')
        detailed = self.call(FV, 'status', '--details').stdout.splitlines()[1]
        self.assertRegex(detailed, r'^planning - needs you for [0-9]+s - codex - orchestrator - '
                              r'FV cannot verify the active conversation\. Check the session on the host\.$')
        self.assertRegex(self.rows(True)['planning'], r'^planning +needs +✋ *\d+s CX ORCH')

    def test_exact_designation_rename_replacement_and_clear(self):
        self.session('orchestrator', 'copilot', 'idle')
        self.session('team', 'claude', 'wrapped')
        self.assertIn('Orchestrator: orchestrator', self.call(FV, 'orchestrator').stdout)
        self.assertNotEqual(self.call(FV, 'orchestrator', 'set', 'tea', check=False).returncode, 0)
        self.call(FV, 'orchestrator', 'set', 'team')
        self.call('tmux', 'rename-session', '-t', '=team', 'crew')
        self.assertIn('Orchestrator: crew', self.call(FV, 'orchestrator').stdout)
        self.call('tmux', 'kill-session', '-t', '=crew')
        self.session('crew', 'codex', 'done')
        self.assertIn('No orchestrator', self.call(FV, 'orchestrator').stdout)
        self.call(FV, 'orchestrator', 'set', 'orchestrator')
        self.call(FV, 'orchestrator', 'clear')
        self.assertIn('No orchestrator', self.call(FV, 'orchestrator').stdout)
        self.assertFalse(any('Orchestrator' in row.split() for row in self.rows().values()))
