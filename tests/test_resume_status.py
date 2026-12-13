"""Exercise the real status renderer against a private native turn database."""
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SYNC = ROOT / 'bin/tmux-state-sync'
THREAD = '10000000-0000-4000-8000-000000000001'


class ResumeStatusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        self.state = home / '.claude/agent-state/example'
        self.state.parent.mkdir(parents=True)
        self.state.write_text('idle')
        self.db = home / '.codex/thread_history_1.sqlite'
        self.db.parent.mkdir()
        with sqlite3.connect(self.db) as db:
            db.execute('CREATE TABLE thread_turns (thread_id,turn_id,status,rollout_ordinal)')
            db.executemany('INSERT INTO thread_turns VALUES(?,?,?,?)', [
                (THREAD, 'past', 'completed', 1), (THREAD, 'current', 'inProgress', 2),
                ('other', 'other', 'completed', 3)])
        fake = home / 'bin'
        fake.mkdir()
        self.env = dict(os.environ, HOME=str(home), CODEX_HOME=str(self.db.parent),
                        PATH=str(fake)+':'+os.environ['PATH'], ID=THREAD, REAL_SYNC=str(SYNC))
        (fake / 'tmux').write_text('''#!/bin/sh
case "$1" in
list-sessions) echo example; if [ -n "$ODD" ]; then printf "other\\tname\\n"; fi ;;
display|display-message) echo example ;;
list-panes)
 printf "%%2 10 0 %s /dev/ttys002\\n" "${PROVIDER:-codex}"
 if [ -n "$EXTRA" ]; then echo "%3 11 0 codex /dev/ttys003"; fi ;;
*) exit 1 ;;
esac
''')
        (fake / 'ps').write_text('''#!/bin/sh
if [ -n "$RACE" ]; then "$REAL_SYNC" --write-state example "$RACE" || exit 1; fi
echo "20 10 ${FOREGROUND:-20} 20 ttys002 /opt/bin/codex resume $ID$MORE"
''')
        for p in fake.iterdir():
            p.chmod(0o755)

    def sync(self, *args, success=True):
        # Advance past the normal five-second rate limit without delaying tests.
        (Path(self.env['HOME']) / '.falken/codex/reconcile-check').unlink(missing_ok=True)
        result = subprocess.run([str(SYNC), *args], env=self.env, capture_output=True, timeout=6)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return self.state.read_text().strip()

    def bind(self, success=True):
        return self.sync('--follow-resume', 'example', '20', success=success)

    def update(self, status, turn='current'):
        with sqlite3.connect(self.db) as db:
            row = db.execute("SELECT turn_id,rollout_ordinal FROM thread_turns WHERE thread_id=? "
                             "ORDER BY rollout_ordinal DESC LIMIT 1", (THREAD,)).fetchone()
            if row[0] == turn:
                db.execute('UPDATE thread_turns SET status=? WHERE turn_id=?',(status,turn))
            else:
                db.execute('INSERT INTO thread_turns VALUES(?,?,?,?)',(THREAD,turn,status,row[1]+1))

    def test_previous_or_ambiguous_completion_cannot_clear_latest_work(self):
        self.bind()
        self.update('inProgress', 'new')
        self.assertEqual(self.sync(), 'working')
        with sqlite3.connect(self.db) as db:
            db.execute("DELETE FROM thread_turns WHERE turn_id='new'")
            db.execute("UPDATE thread_turns SET status='completed'")
        self.assertEqual(self.sync(), 'working')
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO thread_turns VALUES(?,'different','completed',3)", (THREAD,))
        self.assertEqual(self.sync(), 'working')
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO thread_turns VALUES(?,'new','completed',3)", (THREAD,))
        self.assertEqual(self.sync(), 'working')

    def test_unrelated_malformed_name_does_not_block_ordinary_refresh(self):
        self.bind()
        self.env['ODD'] = 'yes'
        self.update('completed')
        self.assertEqual(self.sync(), 'idle')

    def test_replaced_history_cannot_clear_work(self):
        self.bind()
        self.update('completed')
        other = self.db.with_suffix('.copy')
        other.write_bytes(self.db.read_bytes())
        other.replace(self.db)
        self.assertEqual(self.sync(), 'working')

    def test_only_opted_in_resume_tracks_native_turns_without_claiming_verification(self):
        self.assertEqual(self.sync(), 'idle')
        self.assertEqual(self.bind(), 'working')
        self.update('completed')
        self.assertEqual(self.sync(), 'idle')
        self.update('in_progress', 'next')
        self.assertEqual(self.sync(), 'working')
        self.update('failed', 'next')
        self.assertEqual(self.sync(), 'needs')

    def test_existing_work_can_be_adopted_only_while_running(self):
        self.state.write_text('working')
        self.update('completed')
        self.bind(success=False)
        self.update('inProgress')
        self.assertEqual(self.bind(), 'working')
        self.update('interrupted')
        self.assertEqual(self.sync(), 'needs')

    def test_other_adapters_and_ambiguous_targets_stay_unchanged(self):
        for key, value in [('PROVIDER','claude'), ('PROVIDER','copilot'),
                           ('EXTRA','1'), ('FOREGROUND','21'), ('MORE',' prompt')]:
            with self.subTest(key=key, value=value):
                self.env[key] = value
                self.assertEqual(self.bind(success=False), 'idle')
                del self.env[key]
        for value in ('wrapped','needs','done'):
            self.state.write_text(value)
            self.assertEqual(self.bind(success=False), value)

    def test_another_writer_wins_even_if_it_writes_the_same_state(self):
        self.bind()
        self.update('completed')
        self.env['RACE'] = 'needs'
        self.assertEqual(self.sync(), 'needs')
        del self.env['RACE']
        self.state.write_text('working')
        self.assertEqual(self.sync(), 'working')

    def test_missing_db_different_thread_or_switched_provider_cannot_clear_work(self):
        self.bind()
        self.update('completed')
        self.env['PROVIDER'] = 'claude'
        self.assertEqual(self.sync(), 'working')
        del self.env['PROVIDER']
        self.env['ID'] = THREAD[:-1] + '2'
        self.assertEqual(self.sync(), 'working')
        self.env['ID'] = THREAD
        self.db.unlink()
        self.assertEqual(self.sync(), 'working')
        self.assertFalse(self.db.exists())

    def test_a_real_provider_hook_takes_priority_over_follower(self):
        for provider in ('claude', 'codex'):
            with self.subTest(provider=provider):
                self.state.write_text('idle')
                self.update('inProgress')
                self.bind()
                self.update('completed')
                hook = ROOT / 'bin' / (provider + '-state-hook')
                subprocess.run([str(hook)], env=dict(self.env, TMUX_PANE='%2'),
                               input=b'{"hook_event_name":"PermissionRequest"}',
                               check=True, capture_output=True, timeout=8)
                self.assertEqual(self.sync(), 'needs')

    def test_unfollow_leaves_board_untouched(self):
        self.bind()
        self.assertEqual(self.sync('--unfollow-resume','example'), 'working')
        self.update('completed')
        self.assertEqual(self.sync(), 'working')
