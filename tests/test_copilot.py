"""GitHub Copilot CLI adapter: copilot-state-hook, copilot-plugin, copilot-falken, ghsd,
and the Copilot facts and Ctrl+C reconcile in tmux-state-sync.

Payload shapes follow captures from Copilot CLI 1.0.114 (2026-11-18), with ids and paths
replaced. PascalCase events carry snake_case fields and ISO UTC timestamps; the
notification payload is camelCase with an epoch-ms timestamp and names no tool. A
permission prompt fires PreToolUse, then notification(permission_prompt); approval fires
PostToolUse with the same tool_use_id; a denial fires no tool hook. Ctrl+C fires no hook;
the session's events.jsonl gets abort {"reason": "user_initiated"}. Blocking hooks run
one at a time, in order; only the notification can arrive late.
"""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / 'bin/copilot-state-hook'
SYNC = ROOT / 'bin/tmux-state-sync'
LAUNCHER = ROOT / 'bin/copilot-falken'
GHSD = ROOT / 'bin/ghsd'
PLUGIN = ROOT / 'copilot-plugin'
SID = '00000000-0000-4000-8000-000000000001'
SESSION = 'copilot-test'
WIRED = {'SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse',
         'PostToolUseFailure', 'notification', 'Stop', 'SessionEnd'}
# System directories only: nothing from the developer's PATH (no ~/bin) leaks in.
SYSTEM_PATH = [d for d in ('/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin')
               if Path(d).is_dir()]

FAKE_TMUX = r'''#!/bin/sh
printf '%s\n' "$*" >> "$TMUX_CALLS"
session=${FAKE_SESSION-copilot-test}
case "$1" in
  display)
    [ -n "$DISPLAY_SLOW" ] && sleep 5
    [ -n "$DISPLAY_FAIL" ] && exit 1
    printf '%s\n' "$session" ;;
  list-sessions) printf '%s\n' "${LIVE_SESSIONS-$session}" | tr ',' '\n' ;;
  has-session) [ -n "$HAS_SESSION" ] || exit 1 ;;
  new-session) [ -n "$NEW_SESSION_FAIL" ] && exit 1; printf '$7\n' ;;
  send-keys) [ -n "$SEND_FAIL" ] && exit 1 ;;
  list-panes) exit 1 ;;
esac
exit 0
'''


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def write_all(cmd, data, env, deadline=30):
    """Run cmd, write all of data to its stdin, and fail if it stopped reading early or
    stalled (subprocess.run(input=...) would swallow the broken pipe)."""
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=env, start_new_session=True)
    broken, out = [], []

    def feed():
        try:
            proc.stdin.write(data)
            proc.stdin.close()
        except BrokenPipeError:
            broken.append(True)

    threads = [threading.Thread(target=feed, daemon=True),
               threading.Thread(target=lambda: out.append(proc.stdout.read()), daemon=True)]
    for thread in threads:
        thread.start()
    end = time.monotonic() + deadline
    for thread in threads:
        thread.join(max(0, end - time.monotonic()))
    if any(thread.is_alive() for thread in threads):
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        raise AssertionError(f'{cmd} stalled')
    proc.wait(timeout=max(1, end - time.monotonic()))
    proc.stdout.close()
    if broken:
        raise AssertionError(f'{cmd} exited without reading its whole payload')
    return proc.returncode, out[0]


class CopilotCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.fakebin = self.home / 'fakebin'
        self.fakebin.mkdir()
        self.calls = self.home / 'tmux-calls'
        # A /bin/sh fake: it answers well inside the hook's 1 s tmux timeout.
        (self.fakebin / 'tmux').write_text(FAKE_TMUX)
        for path in self.fakebin.iterdir():
            path.chmod(0o755)
            # macOS scans a new executable on its first run, which can outlast the hook's
            # 1 s tmux timeout on a busy machine: take that hit here, untimed.
            subprocess.run([str(path), 'warm-up'], capture_output=True, env={'TMUX_CALLS': os.devnull})
        # An allowlisted environment: nothing from the developer's shell leaks in.
        self.env = {'HOME': str(self.home), 'LANG': 'en_US.UTF-8', 'TMUX_PANE': '%1',
                    'TMPDIR': str(self.home), 'TMUX_CALLS': str(self.calls),
                    'COPILOT_HOME': str(self.home / '.copilot'),
                    'PATH': ':'.join([str(self.fakebin)] + SYSTEM_PATH)}
        self.state = self.home / '.claude/agent-state' / SESSION
        self.cwd = self.home / 'work'
        # A repo root with no package.json: the walk for the verify gate's opt-in stops
        # here, whatever directory the temp dir sits in.
        (self.cwd / '.git').mkdir(parents=True)

    # --- payloads -------------------------------------------------------------------
    def pascal(self, event, at=None, **fields):
        base = {'hook_event_name': event, 'session_id': SID, 'cwd': str(self.cwd),
                'timestamp': iso(time.time() if at is None else at)}
        return dict(base, **fields)

    def tool(self, event, tool_id, name='Bash', at=None, **extra):
        fields = {'tool_use_id': tool_id, 'tool_name': name, 'tool_input': {'command': 'echo hi'}}
        if event != 'PreToolUse':
            fields['tool_result'] = {'result_type': 'success', 'text_result_for_llm': 'ok'}
        return self.pascal(event, at=at, **dict(fields, **extra))

    def notification(self, kind='permission_prompt', sent=None):
        return {'sessionId': SID, 'timestamp': int((time.time() if sent is None else sent) * 1000),
                'cwd': str(self.cwd), 'message': 'Run command: echo hi',
                'title': 'Permission needed', 'hook_event_name': 'Notification',
                'notification_type': kind}

    def stop(self, **extra):
        return self.pascal('Stop', stop_reason='end_turn', stop_hook_active=False, **extra)

    # --- runners --------------------------------------------------------------------
    def hook(self, event, payload, **env):
        data = payload if isinstance(payload, str) else json.dumps(payload)
        result = subprocess.run([sys.executable, str(HOOK), event], input=data, text=True,
                                capture_output=True, env=dict(self.env, **env), timeout=60,
                                cwd=self.home)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
        return result

    def quiet(self, event, payload, **env):
        self.hook(event, payload, **env)
        return self.board()

    def board(self, session=SESSION):
        try:
            return (self.home / '.claude/agent-state' / session).read_text().strip()
        except FileNotFoundError:
            return None

    def set_board(self, value, session=SESSION):
        path = self.home / '.claude/agent-state' / session
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + '\n')

    def facts_path(self, session=SESSION):
        return self.home / '.falken/copilot' / (hashlib.sha256(session.encode()).hexdigest() + '.json')

    def facts(self, session=SESSION):
        try:
            return json.loads(self.facts_path(session).read_text())
        except FileNotFoundError:
            return None

    def prompt(self, at=None, **env):
        return self.quiet('UserPromptSubmit', self.pascal('UserPromptSubmit', at=at, prompt='go'), **env)

    def pre(self, tool_id, name='Bash', **kw):
        return self.quiet('PreToolUse', self.tool('PreToolUse', tool_id, name, **kw))

    def post(self, tool_id, name='Bash', event='PostToolUse', **kw):
        return self.quiet(event, self.tool(event, tool_id, name, **kw))

    def notify(self, kind='permission_prompt', sent=None, **env):
        return self.quiet('notification', self.notification(kind, sent), **env)


class HookTests(CopilotCase):
    def test_prompt_then_stop_is_working_then_done(self):
        self.assertEqual(self.quiet('SessionStart', self.pascal('SessionStart', source='new')), 'idle')
        self.assertEqual(self.prompt(), 'working')
        self.assertEqual(self.quiet('Stop', self.stop()), 'done')
        # Each write is recorded as the hook's own, for the Ctrl+C reconcile.
        self.assertEqual(self.facts()['board_ns'], self.state.stat().st_mtime_ns)

    def test_permission_prompt_needs_until_its_tool_completes(self):
        self.prompt()
        self.pre('call_a')
        self.assertEqual(self.notify(), 'needs')
        self.assertEqual(self.post('call_a'), 'working')

    def test_parallel_tool_cannot_hide_the_prompt(self):
        # The notification names no tool: A or B may own it, so needs waits for both.
        self.prompt()
        self.pre('call_a')
        self.pre('call_b')
        self.assertEqual(self.notify(), 'needs')
        self.assertEqual(self.post('call_b'), 'needs')
        self.assertEqual(self.pre('call_c'), 'needs')
        self.assertEqual(self.post('call_a', event='PostToolUseFailure'), 'working')

    def test_a_tool_started_after_the_prompt_cannot_own_it(self):
        self.prompt()
        self.pre('call_a')
        sent = time.time()
        time.sleep(0.01)
        self.pre('call_b')
        self.assertEqual(self.notify(sent=sent), 'needs')
        self.assertEqual(self.post('call_a'), 'working')

    def test_a_denied_prompt_holds_needs_until_stop(self):
        self.prompt()
        self.pre('call_a')
        self.notify()
        self.assertEqual(self.quiet('Stop', self.stop()), 'done')

    def test_a_question_needs_until_answered(self):
        for name in ('AskUserQuestion', 'ask_user'):
            self.prompt()
            self.assertEqual(self.pre('call_q', name), 'needs')
            self.assertEqual(self.notify('elicitation_dialog'), 'needs')
            self.assertEqual(self.post('call_q', name), 'working')

    def test_answering_a_question_never_hides_another_tools_dialog(self):
        # The dialog names no tool: the question or the open MCP tool may own it.
        self.prompt()
        self.pre('call_mcp', 'github-mcp-server/create_issue')
        self.pre('call_q', 'ask_user')
        self.assertEqual(self.notify('elicitation_dialog'), 'needs')
        self.assertEqual(self.post('call_q', 'ask_user'), 'needs')
        self.assertEqual(self.post('call_mcp', 'github-mcp-server/create_issue'), 'working')

    def test_a_prompt_never_hides_a_question_asked_after_it_was_sent(self):
        t = time.time() - 60
        self.prompt(at=t)
        self.pre('call_a', at=t + 1)
        self.pre('call_q', 'ask_user', at=t + 3)
        self.assertEqual(self.notify(sent=t + 2), 'needs')    # call_a's prompt
        self.assertEqual(self.post('call_a', at=t + 4), 'needs')   # the question still waits
        self.assertEqual(self.post('call_q', 'ask_user', at=t + 5), 'working')

    def test_an_mcp_elicitation_needs_until_its_tool_finishes(self):
        self.prompt()
        self.pre('call_mcp', 'github-mcp-server/create_issue')
        self.assertEqual(self.notify('elicitation_dialog'), 'needs')
        self.assertEqual(self.post('call_mcp', 'github-mcp-server/create_issue'), 'working')

    def test_late_notifications_are_ignored(self):
        # After its tool finished, after the turn ended, and from an earlier turn.
        self.prompt()
        self.pre('call_a')
        sent = time.time()
        time.sleep(0.01)
        self.post('call_a')
        self.assertEqual(self.notify(sent=sent), 'working')
        self.quiet('Stop', self.stop())
        self.assertEqual(self.notify(sent=sent), 'done')
        self.prompt()
        self.pre('call_b')
        self.assertEqual(self.notify(sent=sent), 'working')

    def test_a_prompt_with_no_open_tool_is_unplaceable_and_dropped(self):
        self.prompt()
        self.assertEqual(self.notify(), 'working')

    def test_other_notifications_change_nothing(self):
        self.prompt()
        self.pre('call_a')
        self.assertEqual(self.notify('agent_idle'), 'working')

    def test_wrapped_is_sticky_until_a_human_prompt(self):
        self.prompt()
        self.set_board('wrapped')
        self.pre('call_a')
        self.notify()
        self.post('call_a')
        self.assertEqual(self.quiet('Stop', self.stop()), 'wrapped')
        self.assertEqual(self.prompt(), 'working')

    def test_subagent_work_never_ends_or_restarts_the_turn(self):
        self.prompt()
        self.assertEqual(self.quiet('Stop', self.stop(agent_id='task-1')), 'working')
        self.quiet('Stop', self.stop())
        # No subagent tracking once the root turn has stopped: its work shows done.
        child = 'child-session-1'
        self.assertEqual(self.pre('call_c', session_id=child), 'done')
        self.assertEqual(self.notify(), 'done')
        self.assertEqual(self.post('call_c', session_id=child), 'done')
        self.assertEqual(self.pre('call_q', 'ask_user', agent_id='task-1'), 'done')
        self.assertEqual(self.facts()['open'], {})

    def test_stop_forgets_every_tool_even_a_subagents(self):
        self.prompt()
        self.pre('call_c', session_id='child-1')
        self.assertEqual(self.pre('call_q', 'ask_user', agent_id='task-2'), 'needs')
        self.assertEqual(self.quiet('Stop', self.stop()), 'done')
        self.assertEqual(self.notify(), 'done')
        self.assertEqual(self.post('call_q', 'ask_user', agent_id='task-2'), 'done')
        self.assertEqual(self.post('call_c', session_id='child-1'), 'done')

    def test_a_tool_completion_with_no_start_changes_nothing(self):
        self.prompt()
        self.assertEqual(self.pre('call_q', 'ask_user'), 'needs')
        before = self.facts()
        self.assertEqual(self.post('call_x', event='PostToolUseFailure'), 'needs')
        self.assertEqual(self.facts(), before)

    def test_a_timestamp_from_the_future_is_ignored(self):
        self.prompt()
        self.pre('call_a')
        before = self.facts()
        self.assertEqual(self.quiet('notification', dict(self.notification(), timestamp=10**18)), 'working')
        self.assertEqual(self.notify(sent=time.time() + 30), 'working')   # even slightly ahead
        self.assertEqual(self.facts(), before)

    def test_a_subagent_prompt_or_end_is_not_the_humans(self):
        self.prompt()
        self.set_board('wrapped')
        self.assertEqual(self.quiet('UserPromptSubmit', self.pascal('UserPromptSubmit', prompt='go', agent_id='task-1')), 'wrapped')
        self.assertEqual(self.quiet('SessionEnd', self.pascal('SessionEnd', agentId='task-1')), 'wrapped')
        child = self.pascal('SessionStart', session_id='child-1', agent_id='task-1')
        self.assertEqual(self.quiet('SessionStart', child), 'wrapped')
        self.assertEqual(self.facts()['sid'], SID)
        self.assertEqual(self.prompt(), 'working')
        self.assertEqual(self.quiet('Stop', self.stop()), 'done')

    def test_any_agent_id_marks_a_subagent_event(self):
        self.prompt()
        self.pre('call_q', 'ask_user')
        for agent in ({}, 7, 'task-1'):
            self.assertEqual(self.quiet('Stop', self.stop(agent_id=agent)), 'needs', agent)
        self.quiet('Stop', self.stop())
        self.assertEqual(self.pre('call_s', agent_id='task-1'), 'done')   # no turn recovery

    def test_a_root_tool_recovers_a_missed_prompt_hook(self):
        self.prompt()
        self.quiet('Stop', self.stop())
        self.assertEqual(self.pre('call_a'), 'working')
        self.assertEqual(self.notify(), 'needs')

    def test_an_earlier_conversations_stop_or_end_is_ignored(self):
        self.prompt()
        old = '00000000-0000-4000-8000-000000000009'
        self.assertEqual(self.quiet('Stop', self.stop(session_id=old)), 'working')
        self.assertEqual(self.quiet('SessionEnd', self.pascal('SessionEnd', session_id=old)), 'working')

    def test_tool_events_before_any_conversation_change_nothing(self):
        self.set_board('done')
        self.pre('call_a')
        self.notify()
        self.post('call_a')
        self.quiet('Stop', self.stop())
        self.assertEqual(self.board(), 'done')

    def test_malformed_input_changes_nothing(self):
        self.prompt()
        before = self.facts()
        for event, payload in [
                ('Stop', 'not json'), ('Stop', '[1]'),
                ('Stop', {'timestamp': iso(time.time())}),                 # no session id
                ('UserPromptSubmit', self.pascal('UserPromptSubmit', session_id='../x')),   # not an id
                ('Stop', dict(self.stop(), timestamp='2026-11-21T18:52:02+01:00')),
                ('Stop', dict(self.stop(), timestamp=True)),
                ('Stop', dict(self.stop(), timestamp='9999-12-31T23:59:59.000Z')),   # the future
                ('PreToolUse', self.tool('PreToolUse', 7)),                 # tool id not a string
                ('PreToolUse', self.tool('PreToolUse', '')),
                ('Unknown', self.stop())]:
            self.assertEqual(self.quiet(event, payload), 'working', (event, payload))
        self.assertEqual(self.facts(), before)
        self.assertEqual(self.quiet('Stop', self.stop(), TMUX_PANE=''), 'working')

    def test_a_session_name_that_is_not_a_board_file_is_skipped(self):
        for name in ('.', '..', 'a/b'):
            self.prompt(FAKE_SESSION=name)
            self.assertIsNone(self.facts(name), name)
        self.assertFalse((self.home / '.claude/agent-state/a').exists())

    def test_a_late_notification_writes_only_over_the_hooks_own_board(self):
        # The pane was killed with a prompt pending (SessionEnd dropped) and another
        # agent now uses the session; the old notification is handled after that.
        self.prompt()
        self.pre('call_a')
        self.quiet('SessionEnd', self.pascal('SessionEnd'), DISPLAY_FAIL='1')
        self.set_board('done')
        self.assertEqual(self.notify(), 'done')

    def test_a_session_name_with_spaces_keeps_its_own_board(self):
        self.assertIsNone(self.prompt(FAKE_SESSION='my project'))
        self.assertEqual(self.board('my project'), 'working')

    def test_an_event_tmux_cannot_place_is_skipped_and_the_next_one_catches_up(self):
        self.prompt()
        self.pre('call_a')
        self.assertEqual(self.notify(DISPLAY_FAIL='1'), 'working')
        self.assertEqual(self.post('call_a'), 'working')
        self.quiet('Stop', self.stop(), DISPLAY_FAIL='1')
        self.assertEqual(self.prompt(), 'working')
        self.assertEqual(self.quiet('Stop', self.stop()), 'done')

    def test_a_wedged_tmux_cannot_stall_a_tool_hook(self):
        start = time.monotonic()
        self.quiet('PreToolUse', self.tool('PreToolUse', 'call_a'), DISPLAY_SLOW='1')
        self.assertLess(time.monotonic() - start, 3)

    def test_a_busy_board_lock_skips_the_event_in_time(self):
        self.prompt()
        locks = self.home / '.falken/codex/state-locks'
        with (locks / hashlib.sha256(SESSION.encode()).hexdigest()).open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            start = time.monotonic()
            self.assertEqual(self.quiet('Stop', self.stop()), 'working')
            self.assertLess(time.monotonic() - start, 4.5)

    def test_a_relative_copilot_home_records_no_event_log(self):
        self.prompt(COPILOT_HOME='relative/.copilot')
        self.assertEqual(self.facts()['events'], '')
        self.prompt(COPILOT_HOME='')
        self.assertEqual(self.facts()['events'], str(self.home / '.copilot/session-state' / SID / 'events.jsonl'))


class SessionEndTests(CopilotCase):
    def test_exit_removes_the_board_and_late_callbacks_recreate_nothing(self):
        self.prompt()
        self.pre('call_a')
        self.assertIsNone(self.quiet('SessionEnd', self.pascal('SessionEnd', reason='user_exit')))
        self.assertEqual(self.facts(), {'sid': SID, 'closed': True})
        self.assertIsNone(self.notify())
        self.assertIsNone(self.post('call_a'))
        self.assertIsNone(self.quiet('Stop', self.stop()))

    def test_a_new_copilot_after_exit_starts_clean(self):
        self.prompt()
        self.quiet('SessionEnd', self.pascal('SessionEnd'))
        self.assertEqual(self.quiet('SessionStart', self.pascal('SessionStart', session_id='new-1')), 'idle')
        self.assertEqual(self.facts()['sid'], 'new-1')

    def test_exit_after_a_wrap_still_removes_the_board(self):
        self.prompt()
        self.set_board('wrapped')
        self.assertIsNone(self.quiet('SessionEnd', self.pascal('SessionEnd')))

    def test_a_killed_pane_keeps_its_last_word_until_the_session_ends(self):
        self.prompt()
        self.assertEqual(self.quiet('SessionEnd', self.pascal('SessionEnd'), DISPLAY_FAIL='1'), 'working')
        subprocess.run([sys.executable, str(SYNC)], env=dict(self.env, LIVE_SESSIONS='other'),
                       check=True, timeout=20)
        self.assertIsNone(self.board())


class AbortReconcileTests(CopilotCase):
    def setUp(self):
        super().setUp()
        self.events = self.home / '.copilot/session-state' / SID / 'events.jsonl'
        self.events.parent.mkdir(parents=True)
        self.t0 = time.time() - 60

    def start_turn(self, needs=False):
        self.prompt(at=self.t0)
        if needs:
            self.pre('call_a', at=self.t0 + 1)
            self.notify(sent=self.t0 + 2)
        self.age_board(self.t0 + 3)

    def age_board(self, at, session=SESSION, own=True):
        """Backdate the board. own: it is the hook's own write, as if made at `at`."""
        path = self.home / '.claude/agent-state' / session
        os.utime(path, (at, at))
        if own:
            facts = json.loads(self.facts_path(session).read_text())
            facts['board_ns'] = path.stat().st_mtime_ns
            self.facts_path(session).write_text(json.dumps(facts))

    def log(self, *records):
        with self.events.open('a') as log:
            for record in records:
                log.write(record if isinstance(record, str) else json.dumps(record, ensure_ascii=False) + '\n')

    def abort(self, at=None, reason='user_initiated'):
        return {'type': 'abort', 'timestamp': iso(self.t0 + 30 if at is None else at),
                'data': {'reason': reason}}

    def refresh(self, **env):
        subprocess.run([sys.executable, str(SYNC)], env=dict(self.env, **env), check=True, timeout=20)
        return self.board()

    def test_an_abort_after_the_last_write_ends_the_turn(self):
        self.start_turn()
        self.log({'type': 'assistant.turn_end', 'timestamp': iso(self.t0 + 29), 'data': {}}, self.abort())
        self.assertEqual(self.refresh(), 'done')
        self.assertEqual(self.facts()['ended'], True)
        # The turn is over: subagent work after it is not tracked, as after a Stop.
        self.assertEqual(self.pre('call_s', agent_id='task-1'), 'done')
        self.assertEqual(self.prompt(), 'working')

    def test_a_cancelled_prompt_also_ends(self):
        self.start_turn(needs=True)
        self.assertEqual(self.board(), 'needs')
        self.log(self.abort())
        self.assertEqual(self.refresh(), 'done')

    def test_only_the_observed_abort_shape_counts(self):
        self.start_turn()
        for record in (self.abort(reason='other'), {'type': 'abort', 'timestamp': iso(self.t0 + 30)},
                       dict(self.abort(), type='tool.execution_complete'),
                       dict(self.abort(), timestamp='2026-11-21T18:52:02.912+00:00')):
            self.log(record)
            self.assertEqual(self.refresh(), 'working', record)

    def test_an_abort_older_than_the_newest_event_is_ignored(self):
        self.start_turn()
        self.pre('call_a', at=self.t0 + 5)
        self.age_board(self.t0 + 6)
        self.log(self.abort(at=self.t0 + 4))         # after the turn began, before its last tool
        self.assertEqual(self.refresh(), 'working')
        self.log(self.abort(at=self.t0 - 5))         # before the turn began
        self.assertEqual(self.refresh(), 'working')

    def test_a_notification_handled_after_the_abort_cannot_block_it(self):
        # The prompt appeared before Ctrl+C, but its async hook ran after the abort.
        self.prompt(at=self.t0)
        self.pre('call_a', at=self.t0 + 1)
        self.log(self.abort(at=time.time() - 10))
        self.assertEqual(self.notify(sent=self.t0 + 2), 'needs')
        self.age_board(time.time() - 5)
        self.assertEqual(self.refresh(), 'done')

    def test_an_ignored_event_after_the_abort_cannot_hide_it(self):
        # /new ended the old conversation in the background just after a Ctrl+C.
        self.prompt(at=self.t0)
        self.assertEqual(self.pre('call_q', 'ask_user', at=self.t0 + 1), 'needs')
        self.log(self.abort(at=time.time() - 10))
        old = self.pascal('SessionEnd', session_id='00000000-0000-4000-8000-000000000009')
        self.assertEqual(self.quiet('SessionEnd', old), 'needs')
        self.age_board(time.time() - 5)
        self.assertEqual(self.refresh(), 'done')

    def test_stale_facts_never_end_another_agents_turn(self):
        # The Copilot pane was killed (its SessionEnd dropped), another agent in the
        # session now waits on the human, and the conversation resumed elsewhere.
        self.start_turn()
        self.quiet('SessionEnd', self.pascal('SessionEnd'), DISPLAY_FAIL='1')
        self.set_board('needs')
        self.age_board(self.t0 + 20, own=False)
        self.log(self.abort())
        self.assertEqual(self.refresh(), 'needs')

    def test_after_an_unwrap_the_next_event_reclaims_the_board(self):
        self.start_turn()
        self.set_board('working')                    # wrap -c writes working
        self.age_board(self.t0 + 4, own=False)
        self.log(self.abort(at=self.t0 + 10))
        self.assertEqual(self.refresh(), 'working')
        self.pre('call_a', at=self.t0 + 20)
        self.assertEqual(self.facts()['board_ns'], self.state.stat().st_mtime_ns)   # rewritten as its own
        self.age_board(self.t0 + 21)
        self.log(self.abort(at=self.t0 + 30))
        self.assertEqual(self.refresh(), 'done')

    def test_a_late_notification_never_lowers_the_newest_event_seen(self):
        self.start_turn(needs=True)                                    # call_a at t0 + 1
        self.log(self.abort(at=self.t0 + 5))
        self.pre('call_b', at=self.t0 + 10)
        self.assertEqual(self.notify(sent=self.t0 + 2), 'needs')       # sent before the abort
        self.age_board(time.time() - 5)
        self.assertEqual(self.refresh(), 'needs')

    def test_a_ctrl_c_during_a_hook_logs_the_turn_end_after_the_abort(self):
        # Seen live on 1.0.114: hook.start, abort, hook.end, assistant.turn_end.
        self.start_turn()
        self.log(self.abort(), {'type': 'assistant.turn_end', 'timestamp': iso(self.t0 + 31), 'data': {}})
        self.assertEqual(self.refresh(), 'done')

    def test_an_unmatched_completion_after_the_abort_cannot_hide_it(self):
        # The subagent's PreToolUse was dropped; its completion lands after the Ctrl+C.
        self.start_turn(needs=True)
        self.log(self.abort(at=time.time() - 10))
        self.assertEqual(self.post('call_x', agent_id='task-1'), 'needs')
        self.age_board(time.time() - 5)
        self.assertEqual(self.refresh(), 'done')

    def test_a_new_turn_after_the_abort_stays_working(self):
        self.start_turn()
        self.log(self.abort(), {'type': 'user.message', 'timestamp': iso(self.t0 + 31), 'data': {}})
        self.assertEqual(self.refresh(), 'working')

    def test_an_unfinished_or_unreadable_last_record_is_not_trusted(self):
        self.start_turn()
        self.log(self.abort(), json.dumps(self.abort(at=self.t0 + 31)))   # no newline yet
        self.assertEqual(self.refresh(), 'working')
        self.events.write_text(json.dumps(self.abort()) + '\nnot json\n')
        self.assertEqual(self.refresh(), 'working')

    def test_a_line_separator_inside_a_record_does_not_split_it(self):
        self.start_turn()
        self.log(self.abort(), {'type': 'session.info', 'data': {'message': 'a {"type": "x"}'}})
        self.assertIn(' ', self.events.read_text())
        self.assertEqual(self.refresh(), 'done')

    def test_the_tail_window_skips_a_large_earlier_record(self):
        self.start_turn()
        self.log({'type': 'tool.execution_complete', 'timestamp': iso(self.t0 + 10),
                  'data': {'result': 'x' * 300_000}}, self.abort())
        self.assertEqual(self.refresh(), 'done')

    def test_a_fresh_board_waits_for_in_flight_hooks(self):
        self.start_turn()
        self.age_board(time.time() - 1)
        self.log(self.abort(at=time.time()))
        self.assertEqual(self.refresh(), 'working')

    def test_done_wrapped_dead_and_closed_sessions_are_never_touched(self):
        self.start_turn()
        self.log(self.abort())
        self.assertIsNone(self.refresh(LIVE_SESSIONS='other'))   # pruned, not reconciled
        for value in ('done', 'wrapped'):
            self.start_turn()
            self.set_board(value)
            self.age_board(self.t0 + 3, own=False)
            self.assertEqual(self.refresh(), value)
        self.start_turn()
        self.quiet('SessionEnd', self.pascal('SessionEnd'))
        self.assertEqual(self.refresh(), 'idle')   # reseeded by the refresh, not reconciled

    def test_one_bad_session_does_not_stop_the_others(self):
        self.start_turn()
        self.log(self.abort())
        # Sorted first, with a log path that cannot be read.
        self.facts_path('a').write_text(json.dumps({'events': str(self.home), 'active': True,
                                                    'turn_ns': 1, 'last_ns': 1}))
        self.set_board('working', 'a')
        self.age_board(self.t0, 'a')
        self.assertEqual(self.refresh(LIVE_SESSIONS=f'a,{SESSION}'), 'done')
        self.assertEqual(self.board('a'), 'working')

    def test_iso_timestamps_are_exact_to_the_nanosecond(self):
        code = ('import importlib.machinery, importlib.util, sys\n'
                'sys.dont_write_bytecode = True\n'
                'loader = importlib.machinery.SourceFileLoader("sync", sys.argv[1])\n'
                'spec = importlib.util.spec_from_loader("sync", loader)\n'
                'module = importlib.util.module_from_spec(spec); loader.exec_module(module)\n'
                'for value in sys.argv[2:]: print(module.iso_ns(value))\n')
        values = ['2026-11-21T18:52:02.912Z', '2026-11-21T18:52:02.123456789Z',
                  '2026-11-21T18:52:02Z', '2026-11-21T18:52:02.912+01:00', '2026-11-21 18:52:02Z',
                  '2026-02-30T00:00:00Z', '2026-11-21T18:51:61.000Z', '2026-11-21T18:51:60Z']
        out = subprocess.run([sys.executable, '-c', code, str(SYNC), *values], env=self.env,
                             capture_output=True, text=True, check=True).stdout.split()
        base = int(datetime(2026, 11, 21, 18, 52, 2, tzinfo=timezone.utc).timestamp()) * 10**9
        self.assertEqual(out, [str(base + 912_000_000), str(base + 123_456_789), str(base),
                               'None', 'None', 'None', 'None', 'None'])


FAKE_VERIFY = r"""#!/usr/bin/env python3
# A stand-in for falken-verify, driven by env: VERIFY_RC (exit code), VERIFY_OUT (output),
# VERIFY_ABORT (an events.jsonl to append a Ctrl+C abort to while it runs), VERIFY_WRAP
# (a board file to wrap while it runs), VERIFY_LOCK (a lock file to try, recording whether
# verify runs outside the board lock), VERIFY_FACTS + VERIFY_PATCH (facts to change while it
# runs), VERIFY_SLEEP (seconds to hang), VERIFY_LINGER (a pid file for a child left holding
# the output open), VERIFY_WRAP_AS (another word than wrapped),
# VERIFY_PARTIAL (an events.jsonl to leave an unfinished record in). Each run appends its argv to VERIFY_CALLS.
import datetime, fcntl, json, os, sys
with open(os.environ['VERIFY_CALLS'], 'a') as calls:
    calls.write(json.dumps(sys.argv[1:]) + '\n')
if os.environ.get('VERIFY_LOCK'):
    with open(os.environ['VERIFY_LOCK'], 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            state = 'free'
        except BlockingIOError:
            state = 'held'
        with open(os.environ['VERIFY_LOCK'] + '.observed', 'w') as record:
            record.write(state)
if os.environ.get('VERIFY_ABORT'):
    stamp = os.environ.get('VERIFY_ABORT_AT') or datetime.datetime.now(
        datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    with open(os.environ['VERIFY_ABORT'], 'a') as log:
        log.write(json.dumps({'type': 'abort', 'timestamp': stamp, 'data': {'reason': 'user_initiated'}}) + '\n')
if os.environ.get('VERIFY_SHOW_BOARD'):
    with open(os.environ['VERIFY_SHOW_BOARD']) as board:
        with open(os.environ['VERIFY_SHOW_BOARD'] + '.observed', 'w') as record:
            record.write(board.read().strip())
if os.environ.get('VERIFY_LINGER'):
    import subprocess
    child = subprocess.Popen(['sleep', '30'], stdout=sys.stdout, stderr=sys.stdout)
    with open(os.environ['VERIFY_LINGER'], 'w') as pid:
        pid.write(str(child.pid))
if os.environ.get('VERIFY_SLEEP'):
    import time
    time.sleep(float(os.environ['VERIFY_SLEEP']))
if os.environ.get('VERIFY_PATCH'):
    with open(os.environ['VERIFY_FACTS']) as facts:
        state = json.load(facts)
    state.update(json.loads(os.environ['VERIFY_PATCH']))
    with open(os.environ['VERIFY_FACTS'], 'w') as facts:
        json.dump(state, facts)
if os.environ.get('VERIFY_WRAP'):
    with open(os.environ['VERIFY_WRAP'], 'w') as board:
        board.write(os.environ.get('VERIFY_WRAP_AS', 'wrapped') + '\n')
if os.environ.get('VERIFY_PARTIAL'):
    with open(os.environ['VERIFY_PARTIAL'], 'a') as log:
        log.write('{"type": "tool.execution_st')   # a record Copilot is still writing
sys.stdout.buffer.write(os.environ.get('VERIFY_OUT', '').encode('utf-8', 'surrogateescape'))
sys.exit(int(os.environ.get('VERIFY_RC', '0')))
"""


class GateTests(CopilotCase):
    def setUp(self):
        super().setUp()
        self.bin = self.home / 'falken-bin'
        self.bin.mkdir()
        for name in ('copilot-state-hook', 'tmux-state-sync'):
            shutil.copy2(ROOT / 'bin' / name, self.bin / name)
        scripts = self.home / 'scripts'
        scripts.mkdir()
        shutil.copy2(ROOT / 'scripts/falken_repo.py', scripts)
        verify = self.bin / 'falken-verify'
        verify.write_text(FAKE_VERIFY)
        verify.chmod(0o755)
        self.repo = self.home / 'repo'
        (self.repo / '.git').mkdir(parents=True)
        (self.repo / 'package.json').write_text('{"falken": {"tier": "prototype"}}')
        self.policy = self.home / '.falken/trusted-repos.json'
        self.policy.parent.mkdir(exist_ok=True)
        self.policy.write_text(json.dumps({str(self.repo.resolve()): {"verify": True}}))
        self.cwd = self.repo / 'src'          # a session started below the repo root
        self.cwd.mkdir()
        self.verify_calls = self.home / 'verify-calls'
        self.events = self.home / '.copilot/session-state' / SID / 'events.jsonl'
        self.events.parent.mkdir(parents=True)
        self.events.touch()
        self.env['VERIFY_CALLS'] = str(self.verify_calls)

    def run_hook(self, event, payload, **env):
        result = subprocess.run([sys.executable, str(self.bin / 'copilot-state-hook'), event],
                                input=json.dumps(payload), text=True, capture_output=True,
                                env=dict(self.env, **env), timeout=60, cwd=self.home)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def gate_stop(self, rc=1, out='lint failed: \x1b[31mbin/example: syntax error\x1b[0m\n', **env):
        """Run a root Stop with verify exiting rc; returns (board, block or None, stderr)."""
        result = self.run_hook('Stop', self.stop(), VERIFY_RC=str(rc), VERIFY_OUT=out, **env)
        block = json.loads(result.stdout) if result.stdout else None
        return self.board(), block, result.stderr

    def gate_prompt(self, prompt='go'):
        self.run_hook('UserPromptSubmit', self.pascal('UserPromptSubmit', prompt=prompt))
        return self.board()

    def verify_runs(self):
        return [json.loads(line) for line in self.verify_calls.read_text().splitlines()] \
            if self.verify_calls.exists() else []

    def nonce(self, block):
        return re.search(r'\[(falken-gate-[0-9a-f]+)\]', block['reason'])[1]

    def refresh(self):
        subprocess.run([sys.executable, str(self.bin / 'tmux-state-sync')], env=self.env,
                       check=True, timeout=20)
        return self.board()

    def log_abort(self):
        time.sleep(0.01)                               # strictly after the last hook event
        with self.events.open('a') as log:
            log.write(json.dumps({'type': 'abort', 'timestamp': iso(time.time()),
                                  'data': {'reason': 'user_initiated'}}) + '\n')

    def age_board(self, at):
        path = self.home / '.claude/agent-state' / SESSION
        os.utime(path, (at, at))
        facts = self.facts()
        facts['board_ns'] = path.stat().st_mtime_ns
        self.facts_path().write_text(json.dumps(facts))

    def test_an_ungated_repo_never_verifies(self):
        (self.repo / 'package.json').write_text('{"name": "x", "dependencies": {"falken-utils": "1"}}')
        self.gate_prompt()
        self.assertEqual(self.gate_stop(rc=1), ('done', None, ''))
        (self.repo / 'package.json').write_text('not json')
        self.gate_prompt()
        self.assertEqual(self.gate_stop(rc=1), ('needs', None, ''))
        self.assertEqual(self.verify_runs(), [])

    def test_repository_alone_cannot_enable_the_gate(self):
        self.policy.unlink()
        self.gate_prompt()
        self.assertEqual(self.gate_stop(), ('done', None, ''))
        self.assertEqual(self.verify_runs(), [])

    def test_the_opt_in_is_read_at_the_git_root(self):
        (self.cwd / 'package.json').write_text('{"name": "a-workspace-package"}')
        self.gate_prompt()
        self.gate_stop(rc=0)
        self.assertEqual(self.verify_runs(), [[str(self.repo.resolve())]])

    def test_green_is_done_and_verify_gets_the_repo_root(self):
        self.gate_prompt()
        self.assertEqual(self.gate_stop(rc=0), ('done', None, ''))
        self.assertEqual(self.verify_runs(), [[str(self.repo.resolve())]])
        self.assertEqual(self.facts().get('tries', 0), 0)
        self.assertNotIn('verifying', self.facts())

    def test_red_blocks_the_stop_with_a_fixed_message_and_nonce(self):
        self.gate_prompt()
        board, block, err = self.gate_stop(rc=1)
        self.assertEqual((board, err), ('working', ''))
        self.assertEqual(set(block), {'decision', 'reason'})
        self.assertEqual(block['decision'], 'block')
        self.assertNotIn('syntax error', block['reason'])
        self.assertNotIn('\x1b', block['reason'])
        self.assertIn('verify RED (attempt 1/3)', block['reason'])
        self.assertEqual(self.facts()['pending'], [self.nonce(block)])

    def test_the_gates_own_prompt_keeps_the_chain_and_a_wrap(self):
        self.gate_prompt()
        _, block, _ = self.gate_stop(rc=1)
        self.set_board('wrapped')
        self.assertEqual(self.gate_prompt(block['reason']), 'wrapped')
        self.assertEqual((self.facts().get('tries', 0), self.facts()['pending']), (1, []))
        self.assertEqual(self.gate_stop(rc=1)[:2], ('wrapped', None))   # parked: no verify, no block
        self.assertEqual(len(self.verify_runs()), 1)

    def test_red_three_times_surfaces_needs_without_blocking(self):
        self.gate_prompt()
        for attempt in (1, 2):
            board, block, _ = self.gate_stop(rc=1)
            self.assertIn(f'(attempt {attempt}/3)', block['reason'])
            self.assertEqual(self.gate_prompt(block['reason']), 'working')
        board, block, err = self.gate_stop(rc=1)
        self.assertEqual((board, block), ('needs', None))
        self.assertIn('verify still RED after 3 attempts', err)
        self.assertEqual((self.facts()['held'], self.facts().get('tries', 0)), (True, 3))
        self.assertEqual(self.gate_prompt('a human prompt'), 'working')
        self.assertEqual(self.facts().get('tries', 0), 0)

    def test_green_ends_the_chain(self):
        self.gate_prompt()
        _, block, _ = self.gate_stop(rc=1)
        self.gate_prompt(block['reason'])
        self.assertEqual(self.gate_stop(rc=0), ('done', None, ''))
        self.assertEqual(self.facts().get('tries', 0), 0)

    def test_a_prompt_typed_during_verify_runs_first_and_the_cap_still_holds(self):
        # Seen live on 1.0.119: the queued human prompt runs before the gate's continuation.
        self.gate_prompt()
        _, a, _ = self.gate_stop(rc=1)
        self.assertEqual(self.gate_prompt('the human, queued'), 'working')
        self.assertEqual((self.facts().get('tries', 0), self.facts()['pending']), (0, [self.nonce(a)]))
        blocks = []
        _, b, _ = self.gate_stop(rc=1)
        blocks.append(b)
        queue = [a, b]
        for _ in range(3):                             # a, b, then the block a's turn raised
            self.gate_prompt(queue.pop(0)['reason'])
            board, block, _ = self.gate_stop(rc=1)
            if block:
                blocks.append(block)
                queue.append(block)
        self.assertEqual(queue, [])                    # (a cap that never holds fails here)
        self.assertEqual(len(blocks), 2)   # attempts 1 and 2 block; attempt 3 holds (cap 3)
        self.assertEqual(board, 'needs')

    def test_a_late_continuation_after_a_hold_reverifies_but_never_blocks(self):
        self.gate_prompt()
        _, a, _ = self.gate_stop(rc=1)
        self.gate_prompt('the human, queued')          # runs before a's continuation
        _, b, _ = self.gate_stop(rc=1)
        self.gate_prompt(a['reason'])
        self.assertEqual(self.gate_stop(rc=3)[:2], ('needs', None))   # infra: held
        self.assertEqual(self.gate_prompt(b['reason']), 'working')    # b still queued
        self.assertEqual(self.facts().get('tries', 0), 3)
        self.assertEqual(self.gate_stop(rc=1)[:2], ('needs', None))   # re-verified, no block
        self.gate_prompt('the human')
        self.assertEqual(self.gate_stop(rc=0)[:2], ('done', None))

    def test_verify_that_cannot_run_honestly_surfaces_needs(self):
        for rc in (2, 3):
            self.gate_prompt()
            board, block, err = self.gate_stop(rc=rc, out='op: not signed in\n')
            self.assertEqual((board, block), ('needs', None), rc)
            self.assertNotIn('op: not signed in', err)
            self.assertIn('verify could not run honestly', err)
        (self.bin / 'falken-verify').chmod(0o644)
        self.gate_prompt()
        board, block, err = self.gate_stop(rc=1)
        self.assertEqual((board, block), ('needs', None))
        self.assertIn('falken-verify is missing', err)
        (self.bin / 'falken-verify').write_text('#!/nonexistent/interpreter\n')
        (self.bin / 'falken-verify').chmod(0o755)
        self.gate_prompt()
        board, block, err = self.gate_stop(rc=1)
        self.assertEqual((board, block), ('needs', None))
        self.assertIn('could not start', err)

    def test_repo_output_is_never_in_the_block(self):
        for out in ('bad byte: \udcff\n', 'x' * 200_000 + 'END', '\x1b[31msecret'):
            self.gate_prompt()
            board, block, err = self.gate_stop(rc=1, out=out)
            self.assertEqual((board, err), ('working', ''))
            self.assertTrue(block['reason'].startswith('--- falken gate ['))
            self.assertLess(len(block['reason']), 200)

    def test_a_new_conversation_does_not_inherit_a_red_tree(self):
        self.gate_prompt()
        self.gate_stop(rc=1)
        events = self.home / '.copilot/session-state/new-1/events.jsonl'
        events.parent.mkdir(parents=True)
        events.touch()
        self.run_hook('UserPromptSubmit', self.pascal('UserPromptSubmit', session_id='new-1', prompt='hi'))
        self.assertNotIn('red', self.facts())
        self.age_board(time.time() - 10)
        self.events = events
        self.log_abort()
        self.assertEqual(self.refresh(), 'done')

    def test_with_eight_blocks_unanswered_red_surfaces_needs_and_every_nonce_is_kept(self):
        blocks = []
        for _ in range(8):
            self.gate_prompt('the human')
            blocks.append(self.gate_stop(rc=1)[1])
        self.gate_prompt('the human')
        board, block, stderr = self.gate_stop(rc=1)
        self.assertEqual((board, block), ('needs', None))
        self.assertIn('8 gate blocks unanswered', stderr)
        self.set_board('wrapped')
        self.gate_prompt(blocks[0]['reason'])          # the oldest is still the gate's own
        self.assertEqual(self.board(), 'wrapped')
        self.assertEqual(len(self.facts()['pending']), 7)

    def test_a_relative_cwd_is_taken_from_the_hooks_directory(self):
        self.gate_prompt()
        self.run_hook('Stop', self.stop(cwd='repo/src'), VERIFY_RC='0')   # (the hook runs in HOME)
        self.assertEqual(self.verify_runs(), [[os.path.realpath(self.repo)]])

    def test_a_manifest_that_is_not_a_regular_file_never_gates(self):
        (self.repo / 'package.json').unlink()
        os.mkfifo(self.repo / 'package.json')          # a read would wait for a writer forever
        self.gate_prompt()
        self.assertEqual(self.gate_stop(rc=1), ('needs', None, ''))

    def test_an_opt_out_after_an_undecided_verify_ends_done(self):
        self.gate_prompt()
        facts = self.facts()
        facts.update(verifying=time.time_ns() + 300 * 10**9, tries=1)   # phase 2 never got the lock
        self.facts_path().write_text(json.dumps(facts))
        (self.repo / 'package.json').write_text('{"name": "x"}')
        self.assertEqual(self.gate_stop(rc=1)[:2], ('done', None))     # (its prompt was dropped)
        self.assertNotIn('verifying', self.facts())

    def test_a_root_tool_after_an_undecided_verify_retires_its_deadline(self):
        self.gate_prompt()
        facts = self.facts()
        facts.update(verifying=time.time_ns() + 300 * 10**9, tries=1, active=False)   # phase 2 never got the lock
        self.facts_path().write_text(json.dumps(facts))
        self.run_hook('PreToolUse', self.tool('PreToolUse', 'call_x'))   # (its prompt was dropped)
        self.assertEqual(self.board(), 'working')
        self.assertNotIn('verifying', self.facts())
        self.assertTrue(self.facts()['red'])

    def test_red_with_an_unreadable_ctrl_c_log_surfaces_needs(self):
        self.gate_prompt()
        self.events.unlink()
        self.events.mkdir()                            # reading it fails for any user
        board, block, stderr = self.gate_stop(rc=1)
        self.assertEqual((board, block), ('needs', None))
        self.assertIn('Ctrl+C log could not be read', stderr)

    def test_a_ctrl_c_in_the_stops_own_millisecond_never_lets_red_block(self):
        self.gate_prompt()
        at = time.time()
        result = self.run_hook('Stop', self.stop(at=at), VERIFY_RC='1', VERIFY_OUT='red\n',
                               VERIFY_ABORT=str(self.events), VERIFY_ABORT_AT=iso(at))
        self.assertEqual((self.board(), result.stdout), ('needs', ''))
        self.assertIn('could not be read for certain', result.stderr)

    def test_with_a_relative_copilot_home_red_surfaces_needs_without_blocking(self):
        for rc, want in ((1, 'needs'), (0, 'done')):
            self.run_hook('UserPromptSubmit', self.pascal('UserPromptSubmit', prompt='go'),
                          COPILOT_HOME='.copilot')
            self.assertEqual(self.facts()['events'], '')
            board, block, _ = self.gate_stop(rc=rc, COPILOT_HOME='.copilot')
            self.assertEqual((board, block), (want, None), rc)

    def test_a_log_whose_tail_window_holds_no_turn_record_never_lets_red_block(self):
        window = 256 * 1024
        line = json.dumps({'type': 'hook.start', 'data': {'pad': 'x' * 200}}) + '\n'
        count, extra = divmod(window, len(line))
        filler = line * (count - 1) + json.dumps({'type': 'hook.start', 'data': {'pad': 'x' * (200 + extra)}}) + '\n'
        self.assertEqual(len(filler), window)          # the window starts exactly after the abort
        self.gate_prompt()
        with self.events.open('a') as log:
            log.write(json.dumps({'type': 'abort', 'timestamp': iso(time.time() + 0.5),
                                  'data': {'reason': 'user_initiated'}}) + '\n' + filler)
        board, block, stderr = self.gate_stop(rc=1)
        self.assertEqual((board, block), ('needs', None))
        self.assertIn('could not be read for certain', stderr)

    def test_a_green_verify_is_done_while_a_leftover_process_holds_its_output(self):
        pidfile = self.home / 'linger.pid'
        self.addCleanup(lambda: pidfile.exists() and subprocess.run(['kill', '-9', pidfile.read_text()]))
        self.gate_prompt()
        began = time.monotonic()
        self.assertEqual(self.gate_stop(rc=0, VERIFY_LINGER=str(pidfile))[:2], ('done', None))
        self.assertTrue(pidfile.is_file())              # verify ran and left its child behind
        self.assertLess(time.monotonic() - began, 15)   # not after the leftover's 30 s

    def test_a_hung_verify_is_cut_off_by_the_backstop(self):
        hook = self.bin / 'copilot-state-hook'
        source = hook.read_text()
        self.assertIn('\nVERIFY_TIMEOUT = 330 ', source)
        hook.write_text(source.replace('\nVERIFY_TIMEOUT = 330 ', '\nVERIFY_TIMEOUT = 1 '))
        self.gate_prompt()
        board, block, stderr = self.gate_stop(rc=1, VERIFY_SLEEP='30')
        self.assertEqual((board, block), ('needs', None))
        self.assertIn('did not finish within 1 s', stderr)
        self.assertNotIn('verifying', self.facts())

    def test_a_nonce_from_another_conversation_is_a_human_prompt(self):
        self.gate_prompt()
        _, block, _ = self.gate_stop(rc=1)
        self.set_board('wrapped')
        self.run_hook('UserPromptSubmit', self.pascal('UserPromptSubmit', session_id='new-1',
                                                      prompt=block['reason']))
        self.assertEqual(self.board(), 'working')     # the human's prompt clears the wrap
        self.assertEqual(self.facts().get('tries', 0), 0)

    def test_a_verify_the_refresh_already_settled_never_blocks(self):
        self.gate_prompt()
        patch = json.dumps({'verifying': None, 'held': True, 'tries': 3})
        board, block, _ = self.gate_stop(rc=1, VERIFY_FACTS=str(self.facts_path()), VERIFY_PATCH=patch)
        self.assertEqual((board, block), ('working', None))   # (the refresh owns the board)
        self.assertNotIn('pending', self.facts())

    def test_an_error_deciding_surfaces_needs_and_never_blocks(self):
        self.gate_prompt()
        board, block, _ = self.gate_stop(rc=1, VERIFY_FACTS=str(self.facts_path()),
                                         VERIFY_PATCH=json.dumps({'tries': 'bad'}))
        self.assertEqual((board, block), ('needs', None))
        self.assertEqual((self.facts()['held'], self.facts()['tries'], 'verifying' in self.facts()),
                         (True, 3, False))

    def test_the_board_shows_working_while_verify_runs(self):
        board = self.home / '.claude/agent-state' / SESSION
        self.gate_prompt()
        _, block, _ = self.gate_stop(rc=1, out='', VERIFY_SHOW_BOARD=str(board))
        self.assertEqual(Path(str(board) + '.observed').read_text(), 'working')

    def test_verify_runs_outside_the_board_lock(self):
        lock = self.home / '.falken/codex/state-locks' / hashlib.sha256(SESSION.encode()).hexdigest()
        self.gate_prompt()
        _, block, _ = self.gate_stop(rc=1, out='', VERIFY_LOCK=str(lock))
        self.assertEqual(Path(str(lock) + '.observed').read_text(), 'free')

    def test_a_ctrl_c_during_verify_is_decided_by_the_gate(self):
        self.gate_prompt()
        board, block, _ = self.gate_stop(rc=1, VERIFY_ABORT=str(self.events))
        self.assertEqual((board, block), ('needs', None))   # Copilot would ignore a block now
        self.assertEqual(self.refresh(), 'needs')
        self.age_board(time.time() - 10)
        self.assertEqual(self.refresh(), 'needs')
        self.gate_prompt('the human')
        self.assertEqual(self.gate_stop(rc=0, VERIFY_ABORT=str(self.events))[:2], ('done', None))
        # The gate accounted for the abort: the refresh must never act on it again.
        abort = json.loads(self.events.read_text().splitlines()[-1])
        stamp = datetime.strptime(abort['timestamp'], '%Y-%m-%dT%H:%M:%S.%fZ').replace(tzinfo=timezone.utc)
        self.assertGreaterEqual(self.facts()['last_ns'], round(stamp.timestamp() * 1000) * 10**6)

    def test_a_wrap_during_verify_is_kept_and_nothing_blocks(self):
        self.gate_prompt()
        board = self.home / '.claude/agent-state' / SESSION
        self.assertEqual(self.gate_stop(rc=1, VERIFY_WRAP=str(board))[:2], ('wrapped', None))
        self.assertNotIn('verifying', self.facts())

    def test_a_result_reached_during_a_wrap_still_counts_after_the_unwrap(self):
        board = self.home / '.claude/agent-state' / SESSION
        for rc, after in ((1, 'needs'), (0, 'done')):   # red stands; a green clears an earlier red
            self.gate_prompt()
            self.assertEqual(self.gate_stop(rc=rc, VERIFY_WRAP=str(board))[:2], ('wrapped', None))
            self.gate_prompt('the human')                # clears the wrap
            self.age_board(time.time() - 10)
            self.log_abort()
            self.assertEqual(self.refresh(), after, rc)

    def test_a_human_prompt_after_an_undecided_verify_keeps_the_tree_unproven(self):
        self.gate_prompt()
        facts = self.facts()
        facts.update(verifying=time.time_ns() + 300 * 10**9, tries=1)   # phase 2 never got the lock
        self.facts_path().write_text(json.dumps(facts))
        self.gate_prompt('the human')
        self.assertEqual((self.facts().get('red'), self.facts().get('tries', 0)), (True, 0))
        self.age_board(time.time() - 10)
        self.log_abort()
        self.assertEqual(self.refresh(), 'needs')

    def test_opting_out_retires_the_gates_last_result(self):
        self.gate_prompt()
        self.gate_stop(rc=1)
        (self.repo / 'package.json').write_text('{"name": "x"}')
        self.gate_prompt('the human')
        self.assertEqual(self.gate_stop(rc=1)[:2], ('done', None))
        self.assertNotIn('red', self.facts())
        self.gate_prompt('again')
        self.age_board(time.time() - 10)
        self.log_abort()
        self.assertEqual(self.refresh(), 'done')

    def test_a_board_another_agent_took_during_verify_is_left_alone(self):
        board = self.home / '.claude/agent-state' / SESSION
        for rc, red in ((0, None), (1, True)):           # (a rename let another agent reuse the name)
            self.gate_prompt()
            got = self.gate_stop(rc=rc, VERIFY_WRAP=str(board), VERIFY_WRAP_AS='needs')
            self.assertEqual(got[:2], ('needs', None), rc)
            self.assertEqual(self.facts().get('red'), red, rc)

    def test_a_log_copilot_is_still_writing_never_lets_red_block(self):
        self.gate_prompt()
        board, block, stderr = self.gate_stop(rc=1, VERIFY_PARTIAL=str(self.events))
        self.assertEqual((board, block), ('needs', None))
        self.assertIn('Ctrl+C log could not be read for certain', stderr)
        self.events.write_text('')
        self.gate_prompt('the human')
        self.assertEqual(self.gate_stop(rc=0, VERIFY_PARTIAL=str(self.events))[:2], ('done', None))

    def test_a_subagent_stop_never_verifies(self):
        self.gate_prompt()
        self.run_hook('Stop', self.stop(agent_id='task-1'), VERIFY_RC='1')
        self.assertEqual((self.board(), self.verify_runs()), ('working', []))

    def test_a_ctrl_c_in_a_fix_turn_surfaces_needs_not_done(self):
        self.gate_prompt()
        _, block, _ = self.gate_stop(rc=1)
        self.gate_prompt(block['reason'])
        self.age_board(time.time() - 10)
        self.log_abort()
        self.assertEqual(self.refresh(), 'needs')
        self.assertEqual((self.facts()['held'], self.facts().get('tries', 0)), (True, 3))

    def test_a_ctrl_c_after_a_green_ends_done(self):
        self.gate_prompt()
        _, block, _ = self.gate_stop(rc=1)
        self.gate_prompt(block['reason'])
        self.gate_stop(rc=0)
        self.gate_prompt('the human')
        self.age_board(time.time() - 10)
        self.log_abort()
        self.assertEqual(self.refresh(), 'done')
        # (also when the next turn's prompt hook was missed and a root tool started it)
        self.gate_prompt('again')
        self.gate_stop(rc=0)
        self.run_hook('PreToolUse', self.tool('PreToolUse', 'call_x'))
        self.assertEqual(self.board(), 'working')
        self.age_board(time.time() - 10)
        self.log_abort()
        self.assertEqual(self.refresh(), 'done')

    def test_a_ctrl_c_after_a_human_prompt_on_a_red_tree_surfaces_needs(self):
        for rc in (1, 3):                              # red, or never verified honestly
            self.gate_prompt()
            self.gate_stop(rc=rc)
            self.gate_prompt('the human')              # a fresh allowance, not a green tree
            self.assertEqual(self.facts().get('tries', 0), 0)
            self.age_board(time.time() - 10)
            self.log_abort()
            self.assertEqual(self.refresh(), 'needs', rc)

    def test_a_dropped_prompt_after_a_hold_still_lets_green_be_done(self):
        self.gate_prompt()
        for _ in range(2):
            _, block, _ = self.gate_stop(rc=1)
            self.gate_prompt(block['reason'])
        self.assertEqual(self.gate_stop(rc=1)[:2], ('needs', None))      # held
        self.run_hook('UserPromptSubmit', self.pascal('UserPromptSubmit', prompt='go on'),
                      DISPLAY_FAIL='1')                                   # dropped
        self.assertEqual(self.gate_stop(rc=1)[:2], ('needs', None))      # still capped: no block
        self.assertEqual(self.gate_stop(rc=0)[:2], ('done', None))       # green was observed

    def test_an_undecided_verify_surfaces_needs_without_any_ctrl_c(self):
        self.gate_prompt()
        facts = self.facts()
        facts.update(verifying=time.time_ns() - 10**9, tries=1)          # the hook never came back
        self.facts_path().write_text(json.dumps(facts))
        self.age_board(time.time() - 10)
        self.assertEqual(self.refresh(), 'needs')
        self.assertEqual((self.facts()['held'], self.facts()['tries']), (True, 3))

    def test_the_refresh_waits_for_verify_then_surfaces_an_undecided_one(self):
        self.gate_prompt()
        facts = self.facts()
        facts.update(verifying=time.time_ns() + 100 * 10**9, tries=1)
        self.facts_path().write_text(json.dumps(facts))
        self.age_board(time.time() - 10)
        self.log_abort()
        self.assertEqual(self.refresh(), 'working')     # the gate will decide
        facts = self.facts()
        facts['verifying'] = time.time_ns() - 10**9     # the hook never came back
        self.facts_path().write_text(json.dumps(facts))
        self.assertEqual(self.refresh(), 'needs')
        self.assertNotIn('verifying', self.facts())


class PluginTests(CopilotCase):
    def commands(self):
        hooks = json.loads((PLUGIN / 'hooks.json').read_text())['hooks']
        self.assertEqual(set(hooks), WIRED)
        for event, entries in hooks.items():
            self.assertEqual(len(entries), 1)
            # Stop runs the verify gate: its window is the hook's VERIFY_WINDOW.
            window = int(re.search(r'^VERIFY_WINDOW = (\d+)', HOOK.read_text(), re.M)[1])
            self.assertEqual((entries[0]['type'], entries[0]['timeoutSec']),
                             ('command', window if event == 'Stop' else 5))
        return {event: entries[0]['bash'] for event, entries in hooks.items()}

    def test_every_command_drains_and_exits_zero_even_without_the_hook(self):
        payload = json.dumps(dict(self.stop(), pad='x' * 1_000_000)).encode()
        env = dict(self.env, COPILOT_PLUGIN_ROOT=str(self.home / 'missing'))
        for event, command in self.commands().items():
            self.assertEqual(write_all(['/bin/bash', '-c', command], payload, env), (0, b''), event)

    def test_every_command_drains_and_exits_zero_under_inherited_shell_options(self):
        # The real hook, but no python3 on PATH, with errexit and nounset exported.
        payload = json.dumps(self.stop()).encode()
        for root in (str(PLUGIN), None):
            env = dict(self.env, PATH=str(self.fakebin), SHELLOPTS='errexit:nounset')
            if root:
                env['COPILOT_PLUGIN_ROOT'] = root
            for event, command in self.commands().items():
                self.assertEqual(write_all(['/bin/bash', '-c', command], payload, env), (0, b''), event)

    def test_the_commands_drive_the_real_hook(self):
        env = dict(self.env, COPILOT_PLUGIN_ROOT=str(PLUGIN))
        commands = self.commands()
        for event, payload, expected in (
                ('UserPromptSubmit', self.pascal('UserPromptSubmit', prompt='go'), 'working'),
                ('Stop', self.stop(), 'done')):
            data = json.dumps(payload).encode()
            self.assertEqual(write_all(['/bin/bash', '-c', commands[event]], data, env), (0, b''))
            self.assertEqual(self.board(), expected)

    def test_the_hook_leaves_no_bytecode_beside_it(self):
        copy = self.home / 'falken-bin'
        copy.mkdir()
        for name in ('copilot-state-hook', 'tmux-state-sync'):
            shutil.copy2(ROOT / 'bin' / name, copy / name)
        scripts = self.home / 'scripts'
        scripts.mkdir()
        shutil.copy2(ROOT / 'scripts/falken_repo.py', scripts)
        result = subprocess.run([sys.executable, str(copy / 'copilot-state-hook'), 'UserPromptSubmit'],
                                input=json.dumps(self.pascal('UserPromptSubmit', prompt='go')), text=True,
                                capture_output=True, env=self.env, timeout=60)
        self.assertEqual((result.returncode, self.board()), (0, 'working'), result.stderr)
        self.assertEqual(sorted(p.name for p in copy.iterdir()), ['copilot-state-hook', 'tmux-state-sync'])
        self.assertEqual(sorted(p.name for p in scripts.iterdir()), ['falken_repo.py'])

    def test_launcher_scopes_the_plugin_to_one_process(self):
        (self.fakebin / 'copilot').write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$HOME/copilot-args"\n')
        (self.fakebin / 'copilot').chmod(0o755)
        linked = self.home / 'bin'
        linked.mkdir()
        (linked / 'copilot-falken').symlink_to(LAUNCHER)
        subprocess.run([str(linked / 'copilot-falken'), '--yolo'], env=self.env, check=True, timeout=20)
        self.assertEqual((self.home / 'copilot-args').read_text().split('\n'),
                         [f'--plugin-dir={PLUGIN}', '--yolo', ''])

    def ghsd(self, *args, **env):
        for name in ('copilot-falken', 'falken'):
            (self.fakebin / name).write_text('#!/bin/sh\nexit 0\n')
            (self.fakebin / name).chmod(0o755)
        return subprocess.run([str(GHSD), *args, str(self.cwd)], env=dict(self.env, **env),
                              capture_output=True, text=True, timeout=20)

    def test_xsd_uses_only_an_exact_match_or_the_new_session_id(self):
        launcher = self.fakebin / 'codex-falken'
        launcher.write_text('#!/bin/sh\nexit 0\n')
        launcher.chmod(0o755)
        for flags, expected_code, expected_calls in [
                ({'HAS_SESSION': '1'}, 0, ['has-session -t =my-agent', 'attach -t =my-agent']),
                ({'NEW_SESSION_FAIL': '1'}, 1, ['has-session -t =my-agent',
                    f'new-session -d -P -F #{{session_id}} -s my-agent -n codex-danger -c {self.cwd}']),
                ({}, 0, ['has-session -t =my-agent',
                    f'new-session -d -P -F #{{session_id}} -s my-agent -n codex-danger -c {self.cwd}',
                    'send-keys -t $7 codex-falken --dangerously-bypass-approvals-and-sandbox Enter',
                    'attach -t $7'])]:
            with self.subTest(flags=flags):
                self.calls.write_text('')
                result = subprocess.run([ROOT / 'bin/xsd', 'my-agent', str(self.cwd)],
                                        env=dict(self.env, **flags), capture_output=True, timeout=20)
                self.assertEqual(result.returncode, expected_code)
                self.assertEqual(self.calls.read_text().splitlines(), expected_calls)

    def test_ghsd_types_only_into_the_session_it_created(self):
        self.assertEqual(self.ghsd('my-agent').returncode, 0)
        calls = self.calls.read_text().splitlines()
        self.assertIn(f'new-session -d -P -F #{{session_id}} -s my-agent -n copilot-danger -c {self.cwd}', calls)
        self.assertIn('send-keys -t $7 copilot-falken --yolo Enter', calls)
        self.assertEqual(calls[-1], 'attach -t $7')

    def test_ghsd_never_types_into_a_session_it_failed_to_create(self):
        self.assertNotEqual(self.ghsd('my-agent', NEW_SESSION_FAIL='1').returncode, 0)
        self.assertFalse([c for c in self.calls.read_text().splitlines()
                          if c.startswith(('send-keys', 'attach'))])

    def test_ghsd_never_attaches_when_it_could_not_start_copilot(self):
        self.assertNotEqual(self.ghsd('my-agent', SEND_FAIL='1').returncode, 0)
        self.assertFalse([c for c in self.calls.read_text().splitlines() if c.startswith('attach')])

    def test_ghsd_attaches_to_an_existing_session_by_exact_name(self):
        self.assertEqual(self.ghsd('my-agent', HAS_SESSION='1').returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines(), ['has-session -t =my-agent', 'attach -t =my-agent'])


if __name__ == '__main__':
    unittest.main()
