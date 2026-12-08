"""fv against a private tmux server (TMUX_TMPDIR, no config), a temporary HOME and fake agents.

Nothing here talks to the real tmux server or the real board: TMUX/TMUX_PANE are dropped
from the environment so every tmux call lands on the test socket, and every server starts
with -f /dev/null.
"""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FV = ROOT / 'bin/fv'

AGENT = r"""#!/bin/bash
# agent SCREEN ARGV0 OUT: a stand-in agent named ARGV0. "none" is a plain program (cat). The
# others draw a screen like an agent's and, if it has an input box, show typed text in it;
# Enter appends the box's text to OUT.
mode=$1 out=$3
[ "$mode" = none ] && exec -a "$2" cat > "$out"
[ "$mode" = draft ] && buf='half typed' || buf=''
[ "$mode" = codexdraft ] && buf='old draft'
home=0; [ "$mode" = spaces ] && buf='  ' && home=1     # spaces in the box, cursor moved before them
R=$'\xe2\x94\x80\xe2\x94\x80\xe2\x94\x80' P=$'\xe2\x9d\xaf\xc2\xa0' C=$'\xe2\x80\xba '
# scroll*: a long draft scrolling inside the box, drawn by a child (SCROLL, below).
[[ $mode == scroll* ]] && { python3 "$HOME/scroll.py" "$mode" "$out"; exit; }
draw() {
  printf '\033[2J\033[H'
  case $mode in
    menu) printf 'Do you want to proceed?\r\n\xe2\x9d\xaf 1. Yes\r\n  2. No\r\n'; return ;;
    codexmenu) printf 'Allow command?\r\n\xe2\x80\xba 1. Yes, proceed\r\n  2. No\r\n'; return ;;
    picker) printf 'Restore the code to this point?\r\n  Enter to select \xc2\xb7 Esc to cancel\r\n'; return ;;
    blank) printf 'an editor with no box\r\n'; return ;;
    codex*) if [ -n "$buf" ]; then printf '%s%s\r\n' "$C" "$buf"
            else printf '%s\033[2mAsk Codex to do anything\033[0m\r\n' "$C"; fi
            printf '\r\n\033[2m  model \xc2\xb7 ~\033[0m\r\n'; return ;;
  esac
  printf '%s\r\n' "$R"
  if [ -n "$buf" ]; then printf '%s%s\r\n' "$P" "$buf"
  elif [ "$mode" = ghost ]; then printf '%s\033[2mcheck the build\033[0m\r\n' "$P"
  else printf '%s\r\n' "$P"; fi
  [ "$mode" = draft2 ] && printf '  second row of a draft\r\n'
  # While a turn runs, Claude Code's footer offers Esc, but not while text sits in the box.
  case $mode$buf in busy|busyback) printf '%s\r\n  footer \xc2\xb7 esc to interrupt\r\n' "$R" ;; *) printf '%s\r\n  footer\r\n' "$R" ;; esac
  # Like Claude Code, keep the terminal cursor on the text cursor (row 2, after the glyph).
  [ "$home" = 1 ] && col=3 || col=$((3 + ${#buf}))
  printf '\033[2;%dH' "$col"
}
stty raw -echo
draw
while IFS= read -r -n1 -d '' ch; do
  if [ "$ch" = $'\r' ] || [ "$ch" = $'\n' ]; then
    printf '%s\n' "$buf" >> "$out"; buf=''
    name=${out##*typed-}                               # like the agent's hook: submitting starts work
    [ -f "$HOME/start-on-enter-$name" ] && printf 'working\n' > "$HOME/.claude/agent-state/$name"
  elif [ "$ch" = $'\x1b' ] && [[ $mode == busy* ]]; then  # Esc ends the turn; busyback restores its prompt
    printf 'ESC\n' >> "$out"; [ "$mode" = busyback ] && buf='the old prompt'; mode=claude
    # Like Claude Code after it has started replying: the transcript records the interrupt.
    t="$HOME/.claude/projects/-proj/sid-${out##*typed-}.jsonl"
    [ -f "$t" ] && printf '{"type":"user","timestamp":"%s","message":{"role":"user","content":"[Request interrupted by user]"}}\n' \
      "$(date -u +%Y-%m-%dT%H:%M:%S.999Z)" >> "$t"
  elif [ "$ch" = $'\x05' ]; then home=0                 # Ctrl-E: end of line
  elif [ "$ch" = $'\x15' ]; then buf=''; home=0          # Ctrl-U: delete to the start of the line
  elif [ "$ch" = $'\x7f' ]; then buf=${buf%?}
  else buf+=$ch; fi
  draw
done
"""


SCROLL = r"""
# Like Claude Code with a long draft: a 40-column box shows 3 rows of the text, wrapped at 36
# columns and scrolled to keep the text cursor in view, under "↑ N more" / over "↓ N more"
# borders. Ctrl-A goes to the first row, Down one row on, Ctrl-E to the end, Enter submits.
# scrollswap turns a hidden "keep" into "wipe" when Ctrl-A arrives, like an edit fv did not make.
import os, select, sys, termios, tty
mode, out = sys.argv[1], sys.argv[2]
buf, cur, top = '', -1, 0
fd = sys.stdin.fileno()
tty.setraw(fd)
def rows():
    lines, line = [], ''
    for w in buf.split(' '):
        if not line:
            line = w
        elif len(line) + 1 + len(w) <= 36:
            line += ' ' + w
        else:
            lines.append(line)
            line = w
    return lines + [line]
def rule(label=''):
    return label + '\u2500' * (40 - len(label))
def draw():
    global cur, top
    lines = rows()
    n = len(lines)
    if cur < 0 or cur >= n:
        cur = n - 1
    top = min(top, cur)
    top = max(top, cur - 2) if n > 3 else 0
    o = [rule('\u2500\u2500\u2500 \u2191 %d more ' % top if top else '')]
    for i in range(top, min(top + 3, n)):
        o.append(('\u276f\xa0' if i == 0 else '  ') + lines[i])
    o.append(rule('\u2500\u2500\u2500 \u2193 %d more ' % (n - top - 3)) if top + 3 < n else rule())
    o.append('  footer')
    col = 3 + len(lines[cur]) if cur == n - 1 else 3
    sys.stdout.write('\x1b[2J\x1b[H' + '\r\n'.join(o) + '\x1b[%d;%dH' % (2 + cur - top, col))
    sys.stdout.flush()
draw()
pending = b''
while True:
    if not select.select([fd], [], [], 0.1)[0]:
        continue
    data = pending + os.read(fd, 65536)
    pending = b''
    text = data.decode('utf-8', 'replace')
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == '\x1b':
            if text[i:i + 3] == '\x1b[B':
                cur = min(cur + 1, len(rows()) - 1)
            i += 3
            continue
        if ch in '\r\n':
            with open(out, 'a') as f:
                f.write(buf + '\n')
            buf = ''
        elif ch == '\x01':
            cur, top = 0, 0
            if mode == 'scrollswap':
                buf = buf.replace('keep', 'wipe')
        elif ch == '\x05':
            cur = -1
        elif ch == '\x15':
            buf, cur, top = '', -1, 0
        elif ch == '\x7f':
            buf = buf[:-1]
        else:
            buf += ch
            cur = -1
        i += 1
    draw()
"""


_INSTALL = None


def fake_install():
    """A directory holding a runnable copy of bash, standing in for an installed Claude Code: fv
    checks the real executable, so a fixture launched from here passes as Claude and one launched
    from /bin/bash does not. macOS refuses to run a copied system binary until it is re-signed."""
    global _INSTALL
    if _INSTALL is None:
        d = tempfile.TemporaryDirectory()
        exe = Path(d.name) / '9.9.9'
        shutil.copyfile('/bin/bash', exe)          # no copystat: system file flags cannot be copied
        exe.chmod(0o755)
        if sys.platform == 'darwin':
            subprocess.run(['codesign', '-s', '-', '-f', str(exe)], capture_output=True, check=True)
        _INSTALL = d
    return Path(_INSTALL.name)


def load_fv():
    loader = importlib.machinery.SourceFileLoader('fv_under_test', str(FV))
    spec = importlib.util.spec_from_loader('fv_under_test', loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Chain:
    """Transcript records linked by uuid/parentUuid the way Claude Code writes them."""

    def __init__(self):
        self.n, self.last, self.ids = 0, None, {}

    def __call__(self, kind, content=None, parent='auto', key=None, **extra):
        r = {'type': kind}
        if content is not None:
            r['message'] = {'role': 'user' if kind == 'user' else 'assistant', 'content': content}
        r.update(extra)
        if kind in ('user', 'assistant', 'attachment', 'system'):
            self.n += 1
            r['uuid'] = 'u%d' % self.n
            r['parentUuid'] = self.last if parent == 'auto' else parent
            if not r.get('isSidechain'):
                self.last = r['uuid']
            if key:
                self.ids[key] = r['uuid']
        return json.dumps(r, ensure_ascii=False)


def say(text):
    return [{'type': 'text', 'text': text}]


def transcript(c):
    return [
        c('ai-title', aiTitle='Old title'),
        c('user', 'first question'),
        c('assistant', say('first answer'), key='first'),
        c('ai-title', aiTitle='Fix the login bug'),
        c('user', 'please fix the login bug and say codeword when done'),
        c('assistant', say('Looking at the login code first.')),
        c('assistant', [{'type': 'thinking', 'thinking': 'hmm'}, {'type': 'tool_use', 'name': 'Bash', 'input': {}}]),
        c('user', [{'type': 'tool_result', 'content': 'ok'}]),
        c('user', '<system-reminder>noise</system-reminder>'),
        c('user', 'meta note', isMeta=True),
        c('assistant', say('side agent text'), isSidechain=True),
        c('assistant', say('Fixed the login bug. The codeword stays out.')),
        'not json at all',
    ]


class FvCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        sock = self.home / 'sock'
        sock.mkdir()
        self.env = {k: v for k, v in os.environ.items() if k not in ('TMUX', 'TMUX_PANE')}
        self.env.update(HOME=str(self.home), TMUX_TMPDIR=str(sock))
        self.board = self.home / '.claude/agent-state'
        self.board.mkdir(parents=True)
        (self.home / '.claude/sessions').mkdir()
        (self.home / '.claude/projects/-proj').mkdir(parents=True)
        (self.home / '.falken').mkdir()
        versions = self.home / '.local/share/claude'
        versions.mkdir(parents=True)
        (versions / 'versions').symlink_to(fake_install())
        self.words = self.home / '.falken/fv-blocked-words'
        self.words.write_text('# private\ncodeword\n')
        self.addCleanup(self.tmux, 'kill-server')
        agent = self.home / 'agent'
        agent.write_text(AGENT)
        agent.chmod(0o755)
        (self.home / 'scroll.py').write_text(SCROLL)
        # alpha: Claude Code (session file + transcript); beta: Codex; gamma: no agent at all.
        self.new('alpha', 'claude', 'claude', claude='sid-alpha')
        self.new('beta', 'codex', 'codex')
        self.new('gamma', 'none', 'cat')
        pane = self.tmux('list-panes', '-t', '=alpha:', '-F', '#{pane_id}').strip()
        # A stale record for the same pane (dead pid) must be ignored.
        (self.home / '.claude/sessions/999999.json').write_text(json.dumps(
            {'pid': 999999, 'sessionId': 'sid-dead', 'startedAt': 9, 'tmux': 'alpha:@0.' + pane}))
        self.chain = Chain()
        self.transcript = self.home / '.claude/projects/-proj/sid-alpha.jsonl'
        self.transcript.write_text('\n'.join(transcript(self.chain)) + '\n')

    def tmux(self, *args):
        r = subprocess.run(['tmux', '-f', '/dev/null'] + list(args), env=self.env, capture_output=True,
                           text=True, timeout=10)
        return r.stdout

    def new(self, name, draws, argv0, cmd=None, claude=None, state='done'):
        shell = '"$HOME/.local/share/claude/versions/9.9.9"' if argv0 == 'claude' else 'bash'
        cmd = cmd or 'exec -a %s %s "$HOME/agent" %s %s "$HOME/typed-%s"' % (argv0, shell, draws, argv0, name)
        subprocess.run(['tmux', '-f', '/dev/null', 'new-session', '-d', '-s', name, '-x', '120', '-y', '30', cmd],
                       env=self.env, check=True, timeout=10)
        end = time.time() + 3
        while draws != 'none' and time.time() < end and not self.tmux('capture-pane', '-p', '-t', '=%s:' % name).strip():
            time.sleep(0.05)
        if claude:
            pane, pid = self.tmux('list-panes', '-t', '=%s:' % name, '-F', '#{pane_id} #{pane_pid}').split()
            (self.home / ('.claude/sessions/%s.json' % pid)).write_text(json.dumps(
                {'pid': int(pid), 'sessionId': claude, 'cwd': '/proj', 'startedAt': 2, 'tmux': name + ':@0.' + pane}))
        if state:
            self.set_state(name, state)

    def append(self, *lines):
        with self.transcript.open('a', encoding='utf-8') as f:
            for line in lines:
                f.write(line + '\n')

    def set_state(self, name, state, age=60):
        f = self.board / name
        f.write_text(state + '\n')
        t = time.time() - age
        os.utime(f, (t, t))

    def fv(self, *args, timeout=40, stdin=None):
        r = subprocess.run([str(FV)] + list(args), env=self.env, capture_output=True, text=True, timeout=timeout,
                           input=stdin)
        return r.returncode, r.stdout.strip()

    def typed(self, name, wait=3.0):
        f = self.home / ('typed-' + name)
        end = time.time() + wait
        while time.time() < end:
            if f.exists() and f.read_text():
                return f.read_text()
            time.sleep(0.1)
        return f.read_text() if f.exists() else ''

    def start_on_enter(self, name):
        (self.home / ('start-on-enter-' + name)).touch()

    def later(self, delay, fn):
        t = threading.Timer(delay, fn)
        t.start()
        self.addCleanup(t.cancel)

    def in_process(self):
        """fv loaded as a module against this test's HOME and tmux server."""
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        return load_fv()


class StatusReadTests(FvCase):
    def test_detailed_status_orders_by_urgency_and_reads_the_transcript(self):
        self.set_state('gamma', 'needs', age=300)
        self.set_state('beta', 'working')
        rc, out = self.fv('status', '--details')
        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertIn('3 sessions.', lines[0])
        self.assertIn('Needs you: gamma.', lines[0])
        self.assertTrue(lines[1].startswith('gamma - needs you for 5m'))
        beta = next(line for line in lines if line.startswith('beta - '))
        self.assertIn('in an unknown state - codex', beta)
        self.assertIn('history', beta)
        alpha = [l for l in lines if l.startswith('alpha')][0]
        self.assertIn('claude', alpha)
        self.assertIn('topic: Fix the login bug', alpha)
        self.assertIn('last reply: Fixed the login bug.', alpha)
        self.assertNotIn('codeword', out)
        self.assertIn('[blocked word]', alpha)

    def test_default_status_lists_recorded_state_without_reading_turns_or_panes(self):
        self.set_state('gamma', 'needs', age=300)
        (self.board / 'alpha').unlink()
        fv = self.in_process()
        with mock.patch.object(fv, 'viewport', side_effect=AssertionError('implicit viewport')), \
                mock.patch.object(fv, 'screen', side_effect=AssertionError('implicit screen')), \
                mock.patch.object(fv, 'last_turn', side_effect=AssertionError('read Claude conversation')):
            out = fv.cmd_status([])
        self.assertIn('Recorded states.', out)
        self.assertIn('Needs you: gamma.', out)
        self.assertIn('alpha - in an unknown state', out)
        self.assertNotIn('login bug', out)
        self.assertNotIn('topic:', out)
        self.assertNotIn('last reply:', out)

    def test_unknown_status_arguments_do_not_expose_session_details(self):
        for args in [('--detail',), ('--details', 'extra'), ('alpha',)]:
            rc, out = self.fv('status', *args)
            self.assertNotEqual(rc, 0)
            self.assertIn('Usage: fv status [--details]', out)
            self.assertNotIn('login bug', out)

    def test_a_name_that_looks_like_a_path_reads_no_file(self):
        secret = self.home / 'secret.txt'
        secret.write_text('do not show\n')
        self.new(str(secret), 'none', 'cat', state=None)
        rc, out = self.fv('status')
        self.assertNotIn('do not show', out)
        self.set_state('beta', 'weird-state')
        self.assertIn('beta - in an unknown state', self.fv('status')[1])

    def test_a_reused_pid_does_not_borrow_an_old_transcript(self):
        pane = self.tmux('list-panes', '-t', '=alpha:', '-F', '#{pane_pid}').strip()
        f = self.home / ('.claude/sessions/%s.json' % pane)
        info = json.loads(f.read_text())
        info['procStart'] = 'Mon Jan  1 00:00:00 2001'
        f.write_text(json.dumps(info))
        rc, out = self.fv('read', 'alpha')
        self.assertNotIn('Fix the login bug', out)
        self.assertIn('Screen', out)

    def test_an_interrupted_turn_reads_as_stopped_though_the_board_says_working(self):
        # Esc fires no Claude Code hook, so the board keeps saying working; the transcript knows.
        from datetime import datetime, timezone
        def iso(t):
            return datetime.fromtimestamp(t, timezone.utc).isoformat().replace('+00:00', 'Z')
        self.set_state('alpha', 'working', age=60)
        self.append(self.chain('user', 'write a long story', timestamp=iso(time.time() - 59)),
                    self.chain('assistant', say('Once upon'), timestamp=iso(time.time() - 50)),
                    self.chain('user', '[Request interrupted by user]', timestamp=iso(time.time() - 40)))
        fv = self.in_process()
        def guard_transcript_open(path, *args, **kwargs):
            if Path(path) == self.transcript:
                self.fail('Compact status opened a Claude transcript')
            return open(path, *args, **kwargs)

        with mock.patch.object(fv, 'transcript_path', side_effect=AssertionError('Claude transcript lookup')), \
                mock.patch.object(fv, 'open', guard_transcript_open, create=True), \
                mock.patch.object(fv, 'viewport', side_effect=AssertionError('implicit viewport')):
            self.assertIn('alpha - working', fv.cmd_status([]))
        self.assertIn('alpha - stopped (interrupted) for', self.fv('status', '--details')[1])
        self.assertIn('alpha is stopped (interrupted)', self.fv('read', 'alpha')[1])
        t = time.time()
        self.assertIn('alpha is stopped', self.fv('wait', 'alpha')[1])
        self.assertLess(time.time() - t, 5)
        self.assertIn('not working on anything', self.fv('stop', 'alpha')[1])
        self.start_on_enter('alpha')
        rc, out = self.fv('send', 'alpha', 'try again')            # no --queue needed
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.typed('alpha'), 'try again\n')
        # An interrupt older than the board's last write is an earlier turn: still working.
        self.set_state('alpha', 'working', age=10)
        self.assertIn('alpha - working', self.fv('status')[1])

    def test_a_prompt_quoting_the_marker_is_a_prompt(self):
        self.append(self.chain('user', '[Request interrupted by user] shows in my logs. Why?'),
                    self.chain('assistant', say('It means Esc was pressed.')))
        out = self.fv('read', 'alpha')[1]
        self.assertIn('Last prompt: [Request interrupted by user] shows in my logs. Why?', out)
        self.assertIn('It means Esc was pressed.', out)
        self.assertNotIn('interrupted.', out)

    def test_only_the_newest_exact_interrupt_marker_means_stopped(self):
        from datetime import datetime, timezone
        fv = self.in_process()
        def iso(t):
            return datetime.fromtimestamp(t, timezone.utc).isoformat().replace('+00:00', 'Z')
        now = time.time()
        marker = self.chain('user', '[Request interrupted by user]', timestamp=iso(now - 5))
        cases = {
            'marker then bookkeeping': ([marker, json.dumps({'type': 'ai-title', 'aiTitle': 'x'})], True),
            'a prompt quoting the marker': ([self.chain('user', '[Request interrupted by user] in my logs, why?',
                                                        timestamp=iso(now - 5))], False),
            'a newer queued prompt': ([marker, self.chain('attachment', timestamp=iso(now - 2),
                                                          attachment={'type': 'queued_command', 'prompt': 'go'})], False),
            'a newer request': ([marker, json.dumps({'type': 'api-request', 'timestamp': iso(now - 2)})], False),
        }
        for label, (lines, stopped) in cases.items():
            self.transcript.write_text('\n'.join(lines) + '\n')
            self.assertEqual(fv.interrupted_at(str(self.transcript), now - 60) is not None, stopped, label)
        self.transcript.write_text(marker + '\n{"type": "user", "timest')      # still being written
        self.assertIsNone(fv.interrupted_at(str(self.transcript), now - 60))
        self.transcript.write_text(marker + '\n')
        self.assertIsNone(fv.interrupted_at(str(self.transcript), now - 1))      # board written after it

    def test_a_running_turn_on_screen_outweighs_an_interrupt_marker(self):
        from datetime import datetime, timezone
        (self.home / '.claude/projects/-proj/sid-delta.jsonl').write_text(json.dumps(
            {'type': 'user', 'timestamp': datetime.fromtimestamp(time.time() - 30, timezone.utc).isoformat(),
             'message': {'role': 'user', 'content': '[Request interrupted by user]'}}) + '\n')
        self.new('delta', 'busy', 'claude', claude='sid-delta', state='working')
        self.assertIn('delta - working', self.fv('status')[1])
        self.assertIn('delta - working', self.fv('status', '--details')[1])
        rc, out = self.fv('send', 'delta', 'more')
        self.assertIn('delta is busy', out)
        self.assertEqual(self.typed('delta', wait=0.3), '')
        # --queue: typing hides the running footer, but the old marker must not turn it into "stopped".
        rc, out = self.fv('send', '--queue', 'delta', 'more')
        self.assertEqual(rc, 0, out)
        self.assertTrue(out.startswith('QUEUED:'), out)

    def test_a_running_turn_on_screen_refuses_a_plain_send_whatever_the_board_says(self):
        for state in ('idle', 'done', 'wrapped'):
            name = 'run-' + state
            self.new(name, 'busy', 'claude', state=state)
            rc, out = self.fv('send', name, 'more')
            self.assertIn('%s is busy' % name, out)
            self.assertEqual(self.typed(name, wait=0.3), '', state)
            rc, out = self.fv('send', '--queue', name, 'more')
            self.assertEqual(rc, 0, out)
            self.assertTrue(out.startswith('QUEUED:'), (state, out))
            self.assertEqual(self.typed(name), 'more\n', state)
            # The busy footer guards sends even while the switcher and FV keep a parked session wrapped.
            display = 'wrapped' if state == 'wrapped' else 'working'
            self.assertIn(f'{name} - {display}', self.fv('status', '--details')[1])
            rc, out = self.fv('wait', name, '0')
            self.assertTrue(out.startswith('RUNNING:'), (state, out))
            rc, out = self.fv('stop', name)
            self.assertNotIn('not working on anything', out)
            self.assertIn('ESC', self.typed(name))

    def test_quoted_question_text_does_not_hide_a_running_turn_from_status(self):
        fv = load_fv()
        top = '\u2500' * 40
        rows = ['Earlier: Do you want to proceed?', top, '\u276f\u00a0', top, '  esc to interrupt']
        self.assertTrue(fv.footer_running(rows))
        self.assertIsNotNone(fv.turn_running(rows))          # keys stay strict
        self.assertFalse(fv.footer_running(rows[:-1] + ['  ? for shortcuts']))
        base = rows[:-1]
        self.assertTrue(fv.footer_running(base + ['  a', '  b', '  esc to interrupt']))       # third row
        self.assertFalse(fv.footer_running(base + ['  a', '  b', '  c', '  esc to interrupt']))  # fourth

    def test_stale_needs_reads_as_idle(self):
        self.set_state('gamma', 'needs', age=9 * 3600)
        rc, out = self.fv('status')
        self.assertIn('gamma - idle for 9h', out)

    def test_read_gives_last_prompt_and_reply_and_redacts(self):
        rc, out = self.fv('read', 'alpha')
        self.assertEqual(rc, 0)
        self.assertIn('alpha is done (1m).', out)
        self.assertIn('Topic: Fix the login bug', out)
        self.assertIn('Last prompt: please fix the login bug and say [blocked word] when done', out)
        self.assertIn('Reply (its last message; --full adds the earlier ones):\nFixed the login bug.', out)
        for absent in ('Looking at the login code', 'side agent text', 'first answer', 'codeword', 'noise'):
            self.assertNotIn(absent, out)

    def test_read_while_working_shows_previous_reply(self):
        self.append(self.chain('user', 'next task'))
        self.set_state('alpha', 'working')
        rc, out = self.fv('read', 'alpha')
        self.assertIn('Last prompt: next task', out)
        self.assertIn('No reply to that prompt yet; it is still working.', out)
        self.assertIn('Previous reply:\nFixed the login bug.', out)

    def test_long_reply_is_clipped_unless_full(self):
        long = ''.join('Sentence number %d is here. ' % i for i in range(200))
        self.append(self.chain('user', 'long one ' + 'x' * 600), self.chain('assistant', say(long)))
        rc, out = self.fv('read', 'alpha')
        self.assertIn('more characters; fv read alpha --full for all of it)', out)
        self.assertLess(len(out), 2600)
        rc, full = self.fv('read', 'alpha', '--full')
        self.assertIn('Sentence number 199 is here.', full)
        self.assertIn('x' * 600, full)               # --full does not clip the prompt either

    def test_full_read_includes_the_whole_turn(self):
        rc, out = self.fv('read', 'alpha', '--full')
        self.assertIn('Reply:\nLooking at the login code first.\n\nFixed the login bug.', out)

    def test_a_rewound_branch_is_skipped(self):
        self.append(self.chain('user', 'second try', parent=self.chain.ids['first']),
                    self.chain('assistant', say('second answer')))
        rc, out = self.fv('read', 'alpha')
        self.assertIn('Last prompt: second try', out)
        self.assertIn('Reply:\nsecond answer', out)
        self.assertNotIn('login', out.split('Topic:')[1].split('\n', 1)[1])

    def test_compaction_is_bridged(self):
        last = self.chain.last
        self.append(self.chain('system', subtype='compact_boundary', parent=None, logicalParentUuid=last),
                    self.chain('user', 'summary of everything', isCompactSummary=True),
                    self.chain('assistant', say('Carrying on after the summary.')))
        rc, out = self.fv('read', 'alpha', '--full')
        self.assertIn('Last prompt: please fix the login bug', out)
        self.assertIn('Fixed the login bug.', out)
        self.assertIn('Carrying on after the summary.', out)

    def test_queued_prompts_notifications_and_slash_commands_start_turns(self):
        self.append(self.chain('attachment', attachment={'type': 'queued_command', 'commandMode': 'prompt',
                                                         'prompt': 'also update the docs'}),
                    self.chain('assistant', say('Docs updated.')))
        self.assertIn('Last prompt: also update the docs\nReply:\nDocs updated.', self.fv('read', 'alpha')[1])
        self.append(self.chain('user', '<task-notification>\n<task-id>x</task-id>\n</task-notification>'),
                    self.chain('assistant', say('The background job passed.')))
        self.assertIn('Last prompt: (a background task finished)\nReply:\nThe background job passed.',
                      self.fv('read', 'alpha')[1])
        self.append(self.chain('user', '<command-message>review</command-message>\n'
                                       '<command-name>/review</command-name>\n<command-args>PR 5</command-args>'),
                    self.chain('user', 'expanded skill text', isMeta=True),
                    self.chain('assistant', say('Reviewed.')))
        self.assertIn('Last prompt: /review PR 5\nReply:\nReviewed.', self.fv('read', 'alpha')[1])
        self.append(self.chain('user', '<pasted_content>a pasted note</pasted_content> summarize this'),
                    self.chain('assistant', say('Summary.')))
        self.assertIn('Last prompt: <pasted_content>a pasted note', self.fv('read', 'alpha')[1])

    def test_an_image_prompt_starts_a_turn(self):
        image = [{'type': 'image', 'source': {'type': 'base64', 'data': ''}}]
        self.append(self.chain('user', image), self.chain('assistant', say('That is a cat.')))
        self.assertIn('Last prompt: [image]\nReply:\nThat is a cat.', self.fv('read', 'alpha')[1])
        self.append(self.chain('attachment', attachment={'type': 'queued_command', 'commandMode': 'prompt',
                                                         'prompt': image}),
                    self.chain('assistant', say('A dog this time.')))
        self.assertIn('Last prompt: [image]\nReply:\nA dog this time.', self.fv('read', 'alpha')[1])

    def test_help_goes_through_the_word_list_too(self):
        self.words.write_text('status\n')
        rc, out = self.fv('help')
        self.assertEqual(rc, 0)
        self.assertIn('fv [blocked word]', out)
        self.words.chmod(0)
        self.addCleanup(self.words.chmod, 0o600)
        if os.geteuid() != 0:
            self.assertEqual(self.fv('help')[0], 1)
            self.assertEqual(self.fv('bogus')[0], 1)

    def test_a_bash_mode_command_is_a_turn(self):
        self.append(self.chain('user', '<bash-input>pwd</bash-input>'),
                    self.chain('user', '<bash-stdout>/proj</bash-stdout><bash-stderr></bash-stderr>'))
        self.assertIn('Last prompt: !pwd\nReply:\n/proj', self.fv('read', 'alpha')[1])
        self.append(self.chain('user', '<bash-input>true</bash-input>'),
                    self.chain('user', '<bash-stdout></bash-stdout><bash-stderr></bash-stderr>'))
        self.assertIn('Last prompt: !true\nReply:\n(no output)', self.fv('read', 'alpha')[1])

    def test_an_interrupted_turn_says_so(self):
        self.append(self.chain('user', 'do the big thing'), self.chain('assistant', say('Starting on it.')),
                    self.chain('user', say('[Request interrupted by user]')))
        rc, out = self.fv('read', 'alpha')
        self.assertIn('Last prompt: do the big thing\nThat turn was interrupted.\nPartial reply:\nStarting on it.', out)

    def test_line_separators_inside_json_strings_survive(self):
        self.append(self.chain('user', 'odd text'), self.chain('assistant', say('one two')))
        rc, out = self.fv('read', 'alpha')
        self.assertIn('Reply:\none two', out)

    def test_redaction_catches_the_word_inside_other_text(self):
        self.append(self.chain('user', 'show the hook'), self.chain('assistant', say(r'It matches \bcodeword\b.')))
        rc, out = self.fv('read', 'alpha')
        self.assertIn(r'It matches \b[blocked word]\b.', out)

    def test_read_falls_back_to_the_screen_without_a_transcript(self):
        self.tmux('send-keys', '-t', '=gamma:', 'visible line', 'Enter')
        self.typed('gamma')
        rc, out = self.fv('read', 'gamma')
        self.assertIn('gamma is done', out)
        self.assertIn('shell has no transcript fv can read, so this is the screen', out)
        self.assertIn('visible line', out)
        rc, out = self.fv('read', 'alpha', '--screen')
        self.assertIn('alpha is done (1m). Screen:', out)

    def test_names_resolve_loosely_for_reading(self):
        self.assertIn('alpha is done', self.fv('read', 'ALP')[1])
        self.assertIn('gamma is done', self.fv('read', 'gama')[1])
        rc, out = self.fv('read', 'zzz')
        self.assertEqual(rc, 1)
        self.assertIn('No session called "zzz". Sessions: alpha, beta, gamma.', out)

    def test_errors_are_redacted_too(self):
        rc, out = self.fv('read', 'codeword')
        self.assertEqual(rc, 1)
        self.assertIn('No session called "[blocked word]"', out)

    def test_an_unreadable_word_list_stops_everything(self):
        if os.geteuid() == 0:
            self.skipTest('root reads anything')
        self.words.chmod(0)
        self.addCleanup(self.words.chmod, 0o600)
        for args in (('status',), ('read', 'alpha'), ('send', 'alpha', 'hi')):
            rc, out = self.fv(*args)
            self.assertEqual((rc, out), (1, 'fv cannot read its blocked-word list, so it will not run. '
                                            'Check ~/.falken/fv-blocked-words.'))

    def test_a_missing_word_list_allows_reading_but_not_sending(self):
        self.words.unlink()
        self.assertIn('codeword', self.fv('read', 'alpha')[1])
        rc, out = self.fv('send', 'alpha', 'hi')
        self.assertEqual(rc, 1)
        self.assertIn('fv sends only when ~/.falken/fv-blocked-words exists', out)
        self.words.write_text('﻿codeword\n')      # a BOM must not hide the first word
        self.assertNotIn('codeword', self.fv('read', 'alpha')[1])


class SendTests(FvCase):
    def test_send_types_one_line_and_confirms_the_agent_started(self):
        self.start_on_enter('alpha')
        rc, out = self.fv('send', 'alpha', 'run the', 'tests\nplease')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.typed('alpha'), 'run the tests please\n')
        self.assertEqual(out, 'SENT: to alpha; it is working on it now. Tell the user, then stop and listen. '
                              'When they ask for the result, run fv wait alpha (it returns the reply once done).')

    def test_send_reads_text_from_stdin(self):
        self.start_on_enter('alpha')
        rc, out = self.fv('send', 'alpha', stdin="it's $HOME and `this`\n")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.typed('alpha'), "it's $HOME and `this`\n")

    def test_send_reports_when_the_agent_has_not_started(self):
        rc, out = self.fv('send', 'alpha', 'hello')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.typed('alpha'), 'hello\n')
        self.assertIn('UNSURE: fv typed into alpha and pressed Enter, but it has not started yet.', out)

    def test_send_never_types_into_a_plain_shell(self):
        rc, out = self.fv('send', 'gamma', 'rm -rf /')
        self.assertEqual(rc, 1)
        self.assertIn('fv never types into a shell', out)
        self.assertEqual(self.typed('gamma', wait=0.5), '')

    def test_a_background_agent_in_a_shell_does_not_count(self):
        # set -m gives the background job its own process group, as an interactive shell does.
        self.new('eps', None, None, cmd="bash -c 'set -m; (exec -a codex sleep 60) & exec cat > \"$HOME/typed-eps\"'")
        rc, out = self.fv('send', 'eps', 'hi')
        self.assertEqual(rc, 1, out)
        self.assertIn('fv never types into a shell', out)

    def test_a_program_named_in_arguments_is_not_an_agent(self):
        self.new('eps', None, None, cmd="bash -c 'exec -a \"grep codex\" cat > \"$HOME/typed-eps\"'")
        rc, out = self.fv('send', 'eps', 'hi')
        self.assertIn('fv never types into a shell', out)

    def test_send_refuses_a_session_waiting_on_a_question(self):
        for age in (60, 9 * 3600):                    # an old question still holds the box
            self.set_state('alpha', 'needs', age=age)
            rc, out = self.fv('send', 'alpha', '1')
            self.assertEqual(rc, 1)
            self.assertIn('waiting on a question or approval', out)
        self.assertEqual(self.typed('alpha', wait=0.5), '')

    def test_send_refuses_missing_or_unknown_state(self):
        self.set_state('alpha', 'confused')
        self.assertIn('a state fv does not know', self.fv('send', 'alpha', 'hi')[1])
        (self.board / 'alpha').unlink()
        rc, out = self.fv('send', 'alpha', 'hi')
        self.assertEqual(rc, 1)
        self.assertIn('no readable state for alpha', out)

    def test_send_refuses_a_choice_on_screen_even_when_the_board_missed_it(self):
        self.new('delta', 'menu', 'claude', claude='sid-delta')
        rc, out = self.fv('send', 'delta', 'hi')
        self.assertEqual(rc, 1, out)
        self.assertIn('shows a choice on its screen', out)
        # The Claude hook shows an open question as working: --queue must not type into it.
        self.set_state('delta', 'working')
        self.assertIn('shows a choice on its screen', self.fv('send', '--queue', 'delta', '1')[1])
        self.assertEqual(self.typed('delta', wait=0.5), '')

    def test_send_needs_the_prompt_box_on_screen(self):
        self.new('delta', 'picker', 'claude', claude='sid-delta')
        rc, out = self.fv('send', 'delta', 'hi')
        self.assertEqual(rc, 1)
        self.assertIn('shows a choice', out)                 # its "Enter to select" footer
        self.new('eps', 'blank', 'claude', claude='sid-eps')    # an editor or blank screen: no box
        rc, out = self.fv('send', 'eps', 'hi')
        self.assertIn('prompt box is not on screen', out)

    def test_send_refuses_a_half_typed_draft(self):
        self.new('delta', 'draft', 'claude', claude='sid-delta')
        rc, out = self.fv('send', 'delta', 'hi')
        self.assertEqual(rc, 1)
        self.assertIn('half-typed text in its prompt box', out)

    def test_a_draft_on_a_later_row_or_of_only_spaces_counts(self):
        self.new('delta', 'draft2', 'claude', claude='sid-delta')
        self.new('eps', 'spaces', 'claude', claude='sid-eps')
        for name in ('delta', 'eps'):
            rc, out = self.fv('send', name, 'hi')
            self.assertEqual(rc, 1, out)
            self.assertIn('half-typed text in its prompt box', out)
        self.assertEqual(self.typed('eps', wait=0.5), '')

    def test_synchronized_panes_are_refused(self):
        self.new('syn', 'claude', 'claude', claude='sid-syn')
        self.tmux('split-window', '-d', '-t', '=syn:', 'cat > "$HOME/typed-syn2"')
        self.tmux('set-window-option', '-t', '=syn:', 'synchronize-panes', 'on')
        rc, out = self.fv('send', 'syn', 'hi')
        self.assertEqual(rc, 1, out)
        self.assertIn('synchronized panes', out)
        self.assertEqual(self.typed('syn2', wait=0.5), '')

    def test_a_reader_beside_the_agent_in_the_foreground_is_refused(self):
        # As with `copilot | less`: the agent shares the foreground with a program that reads keys.
        self.new('eps', None, None, cmd="bash -c 'exec -a codex sleep 60 | cat > \"$HOME/typed-eps\"'")
        rc, out = self.fv('send', 'eps', 'hi')
        self.assertEqual(rc, 1, out)
        self.assertIn('cannot verify which program owns the foreground', out)
        self.assertEqual(self.typed('eps', wait=0.5), '')

    def test_options_go_before_the_name_and_the_text_is_verbatim(self):
        self.start_on_enter('alpha')
        rc, out = self.fv('send', 'alpha', 'explain', '--queue')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.typed('alpha'), 'explain --queue\n')
        self.new('delta', 'busy', 'claude', claude='sid-delta', state='working')
        self.assertIn('delta is busy', self.fv('send', 'delta', 'x', '--queue')[1])
        self.assertIn('Unknown option --now', self.fv('send', '--now', 'delta', 'x')[1])
        rc, out = self.fv('send', '--queue', '--', 'delta', '--literally')
        self.assertEqual((rc, out), (0, 'QUEUED: in delta behind the current task. Tell the user, then stop and listen. When they ask for the result, run fv wait delta.'))
        self.assertEqual(self.typed('delta'), '--literally\n')

    def test_stdin_that_never_ends_is_refused_in_time(self):
        p = subprocess.Popen([str(FV), 'send', 'alpha'], env=self.env, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
        p.stdin.write('hello')
        p.stdin.flush()
        start = time.time()
        try:
            p.wait(timeout=60)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
            self.fail('fv waited for stdin past its budget')
        finally:
            p.stdin.close()
        out = p.stdout.read()
        p.stdout.close()
        self.assertLess(time.time() - start, 28)       # inside the 27 s budget, plus start-up
        self.assertIn('never ended. Nothing was typed.', out)
        self.assertEqual(self.typed('alpha', wait=0.5), '')

    def test_unverified_codex_and_copilot_receive_no_input(self):
        self.new('eps', 'blank', 'copilot')
        for name, kind in (('beta', 'codex'), ('eps', 'copilot')):
            rc, out = self.fv('send', name, 'hi')
            self.assertEqual(rc, 1)
            self.assertIn('native Codex executable' if kind == 'codex' else '(copilot)', out)
        self.assertEqual(self.typed('beta', wait=0.5), '')

    def test_long_stdin_is_refused_not_cut(self):
        rc, out = self.fv('send', 'alpha', stdin='a' + ' ' * 3000 + 'b')
        self.assertEqual(rc, 1)
        self.assertIn('longer than fv sends', out)
        self.assertEqual(self.typed('alpha', wait=0.5), '')

    def test_a_dimmed_prompt_suggestion_is_not_a_draft(self):
        self.new('delta', 'ghost', 'claude', claude='sid-delta')
        self.start_on_enter('delta')
        rc, out = self.fv('send', 'delta', 'hi')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.typed('delta'), 'hi\n')

    def test_send_refuses_shell_escapes_and_unasked_slash_commands(self):
        rc, out = self.fv('send', 'alpha', '!rm -rf ~')
        self.assertEqual(rc, 1)
        self.assertIn('runs a shell command', out)
        rc, out = self.fv('send', 'alpha', '  /clear')
        self.assertEqual(rc, 1)
        self.assertIn('Add --slash', out)
        self.assertEqual(self.typed('alpha', wait=0.5), '')
        self.start_on_enter('alpha')
        rc, out = self.fv('send', '--slash', 'alpha', '/compact')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.typed('alpha'), '/compact\n')

    def test_send_refuses_control_and_invisible_characters(self):
        for text in ('code\x7fword', 'hi\x1b[Z', 'a\x01b', 'zero​width'):
            rc, out = self.fv('send', 'alpha', text)
            self.assertEqual(rc, 1, text)
            self.assertIn('control or invisible characters', out)
        self.assertEqual(self.typed('alpha', wait=0.5), '')

    def test_send_to_a_busy_session_needs_queue(self):
        self.set_state('alpha', 'working')
        rc, out = self.fv('send', 'alpha', 'later')
        self.assertEqual(rc, 1)
        self.assertIn('alpha is busy', out)
        self.assertEqual(self.typed('alpha', wait=0.5), '')
        rc, out = self.fv('send', '--queue', 'alpha', 'later')
        self.assertEqual(rc, 0, out)
        # alpha's screen shows no running turn (as after an Esc interrupt the board missed), so the
        # text did not wait in line and fv does not say it did.
        self.assertNotIn('Queued', out)
        self.assertEqual(self.typed('alpha'), 'later\n')
        self.new('delta', 'busy', 'claude', state='working')
        rc, out = self.fv('send', '--queue', 'delta', 'later')
        self.assertEqual(rc, 0, out)
        self.assertEqual(out, 'QUEUED: in delta behind the current task. Tell the user, then stop and listen. When they ask for the result, run fv wait delta.')
        self.assertEqual(self.typed('delta'), 'later\n')

    def test_send_refuses_blocked_words_in_any_form(self):
        for text in ('ok send it CodeWord', 'ok ｃｏｄｅｗｏｒｄ'):
            rc, out = self.fv('send', 'alpha', text)
            self.assertEqual(rc, 1)
            self.assertIn('contains a word fv is told never to type', out)
        self.assertEqual(self.typed('alpha', wait=0.5), '')
        # A blocked word inside a longer word is not a match, as in the send hook.
        self.start_on_enter('alpha')
        rc, out = self.fv('send', 'alpha', 'codewords are fine')
        self.assertEqual(rc, 0, out)

    def test_send_refuses_copy_mode(self):
        self.tmux('copy-mode', '-t', '=alpha:')
        rc, out = self.fv('send', 'alpha', 'hi')
        self.assertEqual(rc, 1)
        self.assertIn('copy mode', out)

    def test_send_needs_the_exact_name_and_bounded_text(self):
        for name in ('alpah', 'alp', ''):
            rc, out = self.fv('send', name, 'hi')
            self.assertEqual(rc, 1)
        self.assertEqual(self.fv('send', 'alp', 'hi')[1],
                         'No session called "alp". Sessions: alpha, beta, gamma.')
        rc, out = self.fv('send', 'alpha', 'x' * 701)
        self.assertIn('fv sends at most 700', out)
        rc, out = self.fv('send', 'alpha', '  \n ')
        self.assertIn('Nothing to send.', out)
        self.assertEqual(self.typed('alpha', wait=0.5), '')

    def test_enter_is_held_back_if_a_question_opens_while_typing(self):
        fv = self.in_process()
        real_sleep = time.sleep

        def question_appears(secs):
            if secs == 0.5:                                  # the pause between typing and Enter
                self.set_state('alpha', 'needs', age=0)
            real_sleep(secs)
        with mock.patch.object(fv.time, 'sleep', question_appears):
            with self.assertRaises(fv.Refuse) as e:
                fv.cmd_send(['alpha', 'hello'])
        self.assertIn('typed into alpha but Enter was not pressed', str(e.exception))
        self.assertEqual(self.typed('alpha', wait=0.5), '')      # cat only sees a line after Enter

    def test_a_failed_ctrl_e_stops_before_typing(self):
        fv = self.in_process()
        real = fv.tmux

        def tmux(*args, **kw):
            if any('C-e' in a for a in args):
                if kw.get('check'):
                    raise fv.Refuse('tmux said: no')
                return None
            return real(*args, **kw)
        fv.tmux = tmux
        with self.assertRaises(fv.Refuse) as e:
            fv.cmd_send(['alpha', 'hi'])
        self.assertIn('tmux said: no', str(e.exception))
        self.assertNotIn('was typed', str(e.exception))
        self.assertEqual(self.typed('alpha', wait=0.5), '')

    def test_invalid_utf8_on_stdin_is_refused(self):
        r = subprocess.run([str(FV), 'send', 'alpha'], env=self.env, input=b'caf\xe9 ok\n', capture_output=True,
                           timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn(b'not valid UTF-8', r.stdout)
        self.assertEqual(self.typed('alpha', wait=0.5), '')

    def test_wide_characters_are_sent(self):
        self.start_on_enter('alpha')
        rc, out = self.fv('send', 'alpha', 'say \u754c and cafe\u0301')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.typed('alpha'), 'say \u754c and cafe\u0301\n')

    def _during_pause(self, fv, action):
        real_sleep = time.sleep
        done = []

        def act_then_sleep(secs):
            if not done:
                done.append(1)
                action()
            real_sleep(secs)
        return mock.patch.object(fv.time, 'sleep', act_then_sleep), done

    def test_a_session_renamed_mid_send_gets_nothing(self):
        fv = self.in_process()
        patch, done = self._during_pause(fv, lambda: self.tmux('rename-session', '-t', '=alpha', 'archive'))
        with patch, self.assertRaises(fv.Refuse):
            fv.cmd_send(['alpha', 'secret plan'])
        self.assertTrue(done)
        self.assertEqual(self.typed('alpha', wait=0.5), '')
        self.assertNotIn('secret', self.tmux('capture-pane', '-p', '-t', '=archive:'))   # not even a draft

    def test_a_question_opening_mid_send_stops_typing(self):
        fv = self.in_process()
        patch, done = self._during_pause(fv, lambda: self.set_state('alpha', 'needs', age=0))
        with patch, self.assertRaises(fv.Refuse) as e:
            fv.cmd_send(['alpha', 'secret plan'])
        self.assertIn('waiting on a question', str(e.exception))
        self.assertNotIn('was typed', str(e.exception))
        self.assertNotIn('secret', self.tmux('capture-pane', '-p', '-t', '=alpha:'))

    def test_typing_from_an_attached_client_holds_enter(self):
        fv = self.in_process()
        clocks = iter([100, 100, 100, 250])      # before any key, before Ctrl-E, after it, before Enter
        with mock.patch.object(fv, 'typing_clock', lambda p: next(clocks)):
            with self.assertRaises(fv.Refuse) as e:
                fv.cmd_send(['alpha', 'hello'])
        self.assertIn('someone typed in alpha', str(e.exception))
        self.assertIn('Enter was not pressed', str(e.exception))
        self.assertEqual(self.typed('alpha', wait=0.5), '')
        # Someone typing right now gets no keys at all, not even Ctrl-E.
        sent = []
        with mock.patch.object(fv, 'typing_clock', lambda p: time.time()), \
                mock.patch.object(fv, 'keys', lambda *a, **k: sent.append(a)):
            with self.assertRaises(fv.Refuse) as e:
                fv.cmd_send(['alpha', 'hello'])
        self.assertIn('someone is typing in alpha', str(e.exception))
        self.assertEqual(sent, [])

    def test_text_ending_in_a_semicolon_arrives_whole(self):
        self.start_on_enter('alpha')
        rc, out = self.fv('send', 'alpha', 'run it; then stop;')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.typed('alpha'), 'run it; then stop;\n')

    def test_odd_session_names_are_never_typed_into(self):
        self.new('a b', 'claude', 'claude', claude='sid-ab')
        rc, out = self.fv('send', 'a b', 'hi')
        self.assertEqual(rc, 1)
        self.assertIn('sessions named with letters, digits', out)
        self.assertEqual(self.typed('a b', wait=0.5), '')

    def test_a_program_that_only_calls_itself_claude_gets_nothing(self):
        # Same screen, session record and name as alpha, but the executable is /bin/bash.
        self.new('delta', 'claude', None, claude='sid-delta',
                 cmd='exec -a claude bash "$HOME/agent" claude claude "$HOME/typed-delta"')
        rc, out = self.fv('send', 'delta', 'secret plan')
        self.assertEqual(rc, 1, out)
        self.assertIn('could not verify the program in delta against the configured Claude Code install', out)
        self.assertEqual(self.typed('delta', wait=0.5), '')
        self.assertIn('delta - done', self.fv('status')[1])      # reading still works

    def test_more_install_places_can_be_listed(self):
        elsewhere = Path(tempfile.mkdtemp(dir=self.home))
        (elsewhere / 'claude-bin').symlink_to(fake_install() / '9.9.9')
        self.new('delta', 'claude', None, claude='sid-delta', state='idle',
                 cmd='exec -a claude "%s" "$HOME/agent" claude claude "$HOME/typed-delta"' % (elsewhere / 'claude-bin'))
        (self.home / '.local/share/claude/versions').unlink()
        self.assertIn('could not verify the program', self.fv('send', 'delta', 'x')[1])
        (self.home / '.falken/fv-agent-roots').write_bytes(b'claude \xff codeword\n')
        rc, out = self.fv('send', 'delta', 'x')
        self.assertEqual(rc, 1)
        self.assertIn('could not be read as UTF-8', out)
        self.assertNotIn('Traceback', out)
        (self.home / '.falken/fv-agent-roots').write_text('# extra\nclaude %s\n' % fake_install())
        self.start_on_enter('delta')
        rc, out = self.fv('send', 'delta', 'hello')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.typed('delta'), 'hello\n')

    def test_a_pane_swapped_mid_send_gets_nothing(self):
        fv = self.in_process()
        real_sleep = time.sleep
        swapped = []

        def swap_then_sleep(secs):
            if not swapped:
                swapped.append(1)
                self.tmux('swap-pane', '-s', '=alpha:', '-t', '=gamma:')
            real_sleep(secs)
        with mock.patch.object(fv.time, 'sleep', swap_then_sleep):
            with self.assertRaises(fv.Refuse) as e:
                fv.cmd_send(['alpha', 'secret plan'])
        self.assertTrue(swapped)
        self.assertNotIn('was typed', str(e.exception))      # stopped before any text went in
        self.assertEqual(self.typed('alpha', wait=0.5), '')
        self.assertEqual(self.typed('gamma', wait=0.5), '')

    def test_stop_interrupts_a_running_turn_and_keeps_the_session(self):
        (self.home / '.claude/projects/-proj/sid-delta.jsonl').write_text('')
        self.new('delta', 'busy', 'claude', claude='sid-delta', state='working')
        rc, out = self.fv('stop', 'delta')
        self.assertEqual(rc, 0, out)
        self.assertEqual(out, 'STOPPED: the current turn in delta. The session is still open.')
        self.assertIn('delta - stopped (interrupted)', self.fv('status', '--details')[1])
        self.assertEqual(self.typed('delta'), 'ESC\n')
        self.assertIn('delta', self.tmux('list-sessions', '-F', '#{session_name}'))

    def test_an_old_interrupt_marker_does_not_confirm_a_new_stop(self):
        from datetime import datetime, timezone
        # The screen shows a turn running, so the old marker is not this turn; the fake writes no
        # new one (no transcript for busyback's name), so the stop stays unconfirmed.
        old = json.dumps({'type': 'user', 'timestamp': datetime.fromtimestamp(time.time() - 20, timezone.utc).isoformat(),
                          'message': {'role': 'user', 'content': '[Request interrupted by user]'}})
        (self.home / '.claude/projects/-proj/sid-older.jsonl').write_text(old + '\n')
        self.new('old', 'busyback', 'claude', claude='sid-older', state='working')
        rc, out = self.fv('stop', 'old')
        self.assertEqual(rc, 0, out)
        self.assertIn('transcript does not confirm', out)

    def test_stop_without_a_transcript_record_says_it_is_unconfirmed(self):
        # Stopped before replying: Claude Code records nothing and puts the prompt back in the box.
        self.new('delta', 'busyback', 'claude', state='working')
        rc, out = self.fv('stop', 'delta')
        self.assertEqual(rc, 0, out)
        self.assertIn('UNSURE: fv pressed Esc in delta', out)
        self.assertIn('transcript does not confirm', out)
        self.assertIn('fv send --queue delta', out)

    def test_a_long_draft_is_read_back_whole_before_enter(self):
        text = 'Please keep the file. ' + ' '.join('Filler sentence number %d goes here.' % i for i in range(1, 15))
        self.new('long', 'scroll', 'claude')
        rc, out = self.fv('send', 'long', text)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.typed('long'), text + '\n')
        # A hidden word that changes while fv reads it back: Enter is held.
        self.new('swap', 'scrollswap', 'claude')
        rc, out = self.fv('send', 'swap', text)
        self.assertEqual(rc, 1)
        self.assertIn('could not read back all of the long text', out)
        self.assertIn('Enter was not pressed', out)
        self.assertEqual(self.typed('swap', wait=0.5), '')

    def test_clear_deletes_a_draft_and_says_what_it_was(self):
        self.new('delta', 'draft', 'claude')
        rc, out = self.fv('send', 'delta', 'hello')
        self.assertIn('fv clear delta deletes it', out)
        rc, out = self.fv('clear', 'delta')
        self.assertEqual(rc, 0, out)
        self.assertIn('CLEARED: the draft in delta. It said: "half typed"', out)
        self.assertIn('Ctrl-Y', out)
        rc, out = self.fv('clear', 'delta')
        self.assertIn('EMPTY: there is no draft in delta', out)
        self.start_on_enter('delta')
        rc, out = self.fv('send', 'delta', 'hello')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.typed('delta'), 'hello\n')

    def test_clear_never_presses_down_twice_from_one_row(self):
        self.new('delta', 'draft', 'claude')
        fv = self.in_process()
        p, _ = fv._owned('delta')
        top = '\u2500' * 40
        n = [0]

        def frozen(pane):                    # the box never moves; only a spinner above it changes
            n[0] += 1
            return (['spin %d' % n[0], top, '\u276f\u00a0first line', '  second line', top, '  footer'], (5, 2))
        sent = []
        with mock.patch.object(fv, 'snapshot', frozen), \
                mock.patch.object(fv, 'guard', lambda *a, **k: None), \
                mock.patch.object(fv, 'typing_clock', lambda p: 0), \
                mock.patch.object(fv, 'keys', lambda *a, **k: sent.append(a[1:])):
            with self.assertRaises(fv.Refuse) as e:
                fv.cmd_clear(['delta'])
        self.assertIn('did not show', str(e.exception))
        self.assertEqual([k for k in sent if 'Down' in k], [('Down',)])

    def test_a_blank_first_row_under_a_scroll_border_is_still_the_box(self):
        fv = load_fv()
        top = '\u2500' * 10 + ' \u2191 3 more ' + '\u2500' * 10
        rule = '\u2500' * len(top)
        self.assertEqual(fv.box_window([top, '', '  text', rule]), (3, [1, 2], 0))
        self.assertEqual(fv.composer([top, '', '  text', rule], 'claude'), [1, 2])

    def test_clear_removes_spaces_the_cursor_sits_before(self):
        self.new('sp', 'spaces', 'claude')
        rc, out = self.fv('clear', 'sp')
        self.assertEqual(rc, 0, out)
        self.assertIn('CLEARED: blank space', out)
        self.start_on_enter('sp')
        rc, out = self.fv('send', 'sp', 'hi')
        self.assertEqual(rc, 0, out)

    def test_clear_empties_a_long_scrolled_draft(self):
        self.new('long', 'scroll', 'claude')
        self.tmux('send-keys', '-t', '=long:', '-l', ' '.join('Draft sentence number %d.' % i for i in range(1, 16)))
        time.sleep(0.5)
        rc, out = self.fv('clear', 'long')
        self.assertEqual(rc, 0, out)
        self.assertIn('CLEARED: the draft in long', out)
        self.assertIn('only part of a long draft', out)
        self.assertIn('EMPTY: there is no draft', self.fv('clear', 'long')[1])

    def test_clear_refuses_questions_menus_shells_and_loose_names(self):
        self.new('delta', 'draft', 'claude', state='needs')
        self.assertIn('waiting on a question', self.fv('clear', 'delta')[1])
        self.new('menu', 'menu', 'claude')
        fv = self.in_process()
        sent = []
        with mock.patch.object(fv, 'keys', lambda *a, **k: sent.append(a)):
            with self.assertRaises(fv.Refuse) as e:
                fv.cmd_clear(['menu'])
        self.assertIn('not on screen', str(e.exception))
        self.assertEqual(sent, [])                                   # not even Ctrl-E
        self.assertIn('Not cleared:', self.fv('clear', 'gamma')[1])
        self.assertIn('No session called', self.fv('clear', 'delt')[1])
        self.assertIn('Usage: fv clear NAME', self.fv('clear')[1])
        self.set_state('delta', 'done')
        self.assertIn('half typed', self.tmux('capture-pane', '-p', '-t', '=delta:'))   # untouched

    def test_stop_refuses_unless_a_turn_is_running(self):
        rc, out = self.fv('stop', 'alpha')                      # board says done
        self.assertEqual(rc, 1)
        self.assertIn('not working on anything', out)
        self.set_state('alpha', 'working')                       # board says working, screen does not
        rc, out = self.fv('stop', 'alpha')
        self.assertIn('does not show a running turn', out)
        self.new('delta', 'busy', 'claude', state='needs')
        rc, out = self.fv('stop', 'delta')
        self.assertIn('waiting on a question', out)
        self.new('menu', 'menu', 'claude', state='working')
        rc, out = self.fv('stop', 'menu')
        self.assertIn('Esc would answer it', out)
        for name in ('alpha', 'delta', 'menu'):
            self.assertEqual(self.typed(name, wait=0.3), '')

    def test_stop_needs_the_exact_name_and_the_real_claude(self):
        self.new('delta', 'busy', 'claude', state='working')
        rc, out = self.fv('stop', 'delt')
        self.assertIn('No session called', out)
        self.set_state('beta', 'working')
        rc, out = self.fv('stop', 'beta')
        self.assertEqual(rc, 1)
        self.assertIn('Not stopped: use the Codex terminal', out)
        self.new('fake', 'busy', 'claude', cmd='exec -a claude bash "$HOME/agent" busy claude "$HOME/typed-fake"',
                 state='working')
        rc, out = self.fv('stop', 'fake')
        self.assertIn('could not verify the program', out)
        rc, out = self.fv('stop')
        self.assertIn('Usage: fv stop NAME', out)
        for name in ('delta', 'beta', 'fake'):
            self.assertEqual(self.typed(name, wait=0.3), '')

    def test_wrapped_session_can_be_re_engaged(self):
        self.set_state('alpha', 'wrapped')
        self.start_on_enter('alpha')
        rc, out = self.fv('send', 'alpha', 'pick this back up')
        self.assertEqual(rc, 0, out)
        self.assertIn('SENT: to alpha', out)


class WaitSwitchTests(FvCase):
    def test_wait_returns_when_the_session_finishes(self):
        self.set_state('alpha', 'working')
        self.later(1.0, lambda: self.set_state('alpha', 'done', age=0))
        start = time.time()
        rc, out = self.fv('wait', 'alpha', '10')
        self.assertLess(time.time() - start, 6)
        self.assertTrue(out.startswith('DONE: alpha is done'), out)
        self.assertIn('Last prompt:', out)                        # the reply comes with it: no fv read

    def test_wait_times_out_and_is_capped(self):
        self.set_state('alpha', 'working')
        rc, out = self.fv('wait', 'alpha', '1')
        self.assertEqual(out, 'RUNNING: alpha is still working. Tell the user it is still running. Do not run '
                              'fv wait again unless the user asks.')
        fv = load_fv()
        self.assertEqual((fv.WAIT_DEFAULT, fv.WAIT_MAX), (8, 20))
        self.assertLess(fv.WAIT_MAX, fv.BUDGET)
        start = time.time()
        self.fv('wait', 'alpha')                                  # the default is short: dead air for a voice
        self.assertLess(time.time() - start, 11)

    def test_wait_never_reads_a_session_that_replaced_the_one_it_waited_on(self):
        fv = self.in_process()
        real = fv.panes()
        swapped = dict(real)
        swapped['alpha'] = dict(real['alpha'], pane='%999')
        calls = iter([real, swapped])
        with mock.patch.object(fv, 'panes', lambda: next(calls)), \
                mock.patch.object(fv, 'live_state', lambda *a, **k: ('done', 1)):
            out = fv.cmd_wait(['alpha'])
        self.assertEqual(out, 'GONE: alpha closed or changed while fv waited.')
        # Same pane, but Claude restarted there with a new conversation: not that one's reply either.
        paths = iter([('claude', '/old.jsonl', 111), ('claude', '/new.jsonl', 222)])
        with mock.patch.object(fv, 'agent_pid', lambda *a: next(paths)), \
                mock.patch.object(fv, 'live_state', lambda *a, **k: ('done', 1)):
            out = fv.cmd_wait(['alpha'])
        self.assertIn('GONE: the program fv waited on in alpha has ended', out)
        # A replacement without any transcript (a shell) is never read out.
        pids = iter([('claude', None, 111), ('shell', None, None)])
        with mock.patch.object(fv, 'agent_pid', lambda *a: next(pids)), \
                mock.patch.object(fv, 'live_state', lambda *a, **k: ('done', 1)):
            out = fv.cmd_wait(['alpha'])
        self.assertIn('GONE:', out)
        # The same Claude writing its first transcript while fv waited is not GONE.
        pids = iter([('claude', None, 111), ('claude', '/first.jsonl', 111)])
        with mock.patch.object(fv, 'agent_pid', lambda *a: next(pids)), \
                mock.patch.object(fv, 'live_state', lambda *a, **k: ('done', 1)):
            out = fv.cmd_wait(['alpha'])
        self.assertTrue(out.startswith('DONE: alpha is done'), out)
        # No agent at all (Claude exited, board left at working): UNSURE, never RUNNING.
        with mock.patch.object(fv, 'agent_pid', lambda *a: ('shell', None, None)), \
                mock.patch.object(fv, 'live_state', lambda *a, **k: ('working', 1)):
            out = fv.cmd_wait(['alpha', '0'])
        self.assertTrue(out.startswith('UNSURE: fv sees no coding agent'), out)
        # Out of time to check identity: UNSURE, never RUNNING.
        with mock.patch.object(fv, 'left', lambda: 2.0), \
                mock.patch.object(fv, 'live_state', lambda *a, **k: ('working', 1)):
            out = fv.cmd_wait(['alpha', '0'])
        self.assertTrue(out.startswith('UNSURE:'), out)
        # Still working, but the agent left: GONE, not RUNNING.
        pids = iter([('claude', '/a.jsonl', 111), ('shell', None, None)])
        with mock.patch.object(fv, 'agent_pid', lambda *a: next(pids)), \
                mock.patch.object(fv, 'live_state', lambda *a, **k: ('working', 1)):
            out = fv.cmd_wait(['alpha', '0'])
        self.assertIn('GONE:', out)

    def test_every_call_is_logged_without_the_text_sent(self):
        self.start_on_enter('alpha')
        self.fv('send', 'alpha', 'secret plan words')
        self.fv('status')
        log = (self.home / '.falken/fv.log').read_text()
        self.assertRegex(log, r'send alpha [0-9.]+s rc=0\n')
        self.assertRegex(log, r'status - [0-9.]+s rc=0\n')
        self.assertNotIn('secret', log)
        self.fv('status', 'private words here')
        self.fv('private', 'words')
        self.fv('send', 'private thought', stdin='')
        log = (self.home / '.falken/fv.log').read_text()
        self.assertNotIn('private', log)
        self.assertIn(' other - ', log)
        self.assertEqual((self.home / '.falken/fv.log').stat().st_mode & 0o777, 0o600)

    def test_switch_without_a_phone_connection_says_so(self):
        rc, out = self.fv('switch', 'beta')
        self.assertEqual(rc, 1)
        self.assertIn('No phone connection to switch', out)

    def test_switch_moves_the_remote_client(self):
        # Give the private tmux client its own terminal even under background SSH or CI.
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        try:
            p = subprocess.Popen(['tmux', '-f', '/dev/null', 'attach', '-t', '=alpha'],
                                 env=dict(self.env, TERM='xterm-256color'), stdin=slave, stdout=slave, stderr=slave)
        finally:
            os.close(slave)
        self.addCleanup(p.wait, 5)
        self.addCleanup(p.kill)
        for _ in range(50):
            if self.tmux('list-clients', '-F', '#{client_name}').strip():
                break
            self.assertIsNone(p.poll(), 'test tmux client exited before attaching')
            time.sleep(0.1)
        else:
            self.fail('test tmux client did not attach')
        fv = self.in_process()
        fv.remote = lambda pid, table: False                                  # a local client is not the phone
        with self.assertRaises(fv.Refuse):
            fv.cmd_switch(['beta'])
        fv.remote = lambda pid, table: True                                   # one that came over SSH is
        self.assertEqual(fv.cmd_switch(['beta']), 'Switched your screen to beta.')
        self.assertEqual(self.tmux('list-clients', '-F', '#{client_session}').strip(), 'beta')
        self.assertEqual(fv.cmd_switch(['beta']), 'Your screen already shows beta.')


class UnitTests(unittest.TestCase):
    def setUp(self):
        self.fv = load_fv()

    def assert_latest_read(self, prompt, reply, previous_reply):
        short = self.fv.cmd_read(['dev'])
        self.assertIn('Last prompt: ' + prompt, short.splitlines())
        self.assertIn(reply[:30], short)
        self.assertNotIn(reply[-30:], short)
        self.assertIn('fv read dev --full', short)
        full = self.fv.cmd_read(['dev', '--full'])
        self.assertIn('Last prompt: ' + prompt, full.splitlines())
        self.assertTrue(full.endswith(reply))
        for output in (short, full):
            self.assertNotIn(previous_reply, output)

    def assert_wrapped_read_and_status(self):
        self.assertIn('dev is wrapped', self.fv.cmd_read(['dev']))
        self.assertIn('dev - wrapped', self.fv.cmd_status([]))

    def test_claude_read_shows_latest_turn_and_expands_long_reply(self):
        fv = self.fv
        prompt = 'use the new file'
        reply = 'keyboard reply ' * 160 + 'keyboard ending'
        previous = 'reply to the old prompt'
        c = Chain()
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / 'session.jsonl'
            records = [c('user', 'old prompt'), c('assistant', say(previous)),
                       c('user', prompt), c('assistant', say(reply))]
            path.write_text('\n'.join(records) + '\n')
            with mock.patch.object(fv, 'panes', return_value={'dev': {'pane': '%1'}}), \
                    mock.patch.object(fv, 'ps_table', return_value={}), \
                    mock.patch.object(fv, 'agent_pid', return_value=('claude', str(path), 10)), \
                    mock.patch.object(fv, 'board_raw', return_value=('wrapped', 0)) as board, \
                    mock.patch.object(fv, 'phone_client', return_value=(None, None)), \
                    mock.patch.object(fv, 'viewport', return_value=[]):
                self.assert_latest_read(prompt, reply, previous)
                self.assert_wrapped_read_and_status()
                board.return_value = ('done', 0)
                short = fv.cmd_wait(['dev', '0'])
                self.assertTrue(short.startswith('DONE:'))
                self.assertIn(reply[:30], short)
                self.assertNotIn('keyboard ending', short)
                self.assertTrue(fv.cmd_wait(['dev', '--full', '0']).endswith(reply))

    def test_codex_read_and_status_use_native_sources_without_capturing(self):
        fv = self.fv
        pane = {'pane': '%1', 'pid': 10}
        with mock.patch.object(fv, 'panes', return_value={'dev': pane}), \
                mock.patch.object(fv, 'ps_table', return_value={}), \
                mock.patch.object(fv, 'phone_client', return_value=(None, None)), \
                mock.patch.object(fv, 'agent_pid') as agent, \
                mock.patch.object(fv, 'codex_history') as history, \
                mock.patch.object(fv, 'codex_pending') as pending, \
                mock.patch.object(fv, 'board_raw', return_value=('working', 0)), \
                mock.patch.object(fv, 'viewport', side_effect=AssertionError('viewport captured')), \
                mock.patch.object(fv, 'screen', side_effect=AssertionError('screen captured')):
            agent.return_value = ('codex', 'rollout-example.jsonl', 10)
            reply = 'long reply ' * 180 + 'ending'
            for status, queued, state in [('completed', False, 'done'), ('completed', True, 'working'),
                                          ('inProgress', False, 'working'), ('interrupted', False, 'stopped'),
                                          ('failed', False, 'failed')]:
                with self.subTest(status=status, queued=queued):
                    history.return_value = ('turn', status, 'prompt about tests', reply)
                    pending.return_value = queued
                    summary = fv.cmd_status([])
                    self.assertIn('dev - ' + state, summary)
                    self.assertNotIn('prompt about tests', summary)
                    self.assertNotIn('long reply', summary)
                    history.assert_called_with('rollout-example.jsonl', include_text=False)
                    short = fv.cmd_read(['dev'])
                    self.assertIn('prompt about tests', short)
                    self.assertIn('fv read dev --full', short)
                    self.assertNotIn('ending', short)
                    self.assertIn(reply, fv.cmd_read(['dev', '--full']))

            for path in [None, 'rollout-example.jsonl']:
                with self.subTest(path=path):
                    agent.return_value = ('codex', path, 10)
                    history.return_value = None
                    pending.return_value = False
                    summary = fv.cmd_status([])
                    self.assertIn('dev - in an unknown state', summary)
                    self.assertIn('Use fv read NAME to check a session with an unknown state.', summary)
                    self.assertNotIn('Codex history is unavailable', summary)
                    for out in [fv.cmd_read(['dev']), fv.cmd_read(['dev', '--full']), fv.cmd_status(['--details'])]:
                        self.assertIn('history', out)
                        self.assertIn('fv read dev', out)
                        self.assertNotIn('dev is done', out)

    def test_codex_default_status_requires_only_turn_metadata(self):
        fv = self.fv
        thread = str(fv.uuid.UUID(int=1))
        path = 'rollout-' + thread + '.jsonl'
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, CODEX_HOME=home), \
                mock.patch.object(fv, 'panes', return_value={'dev': {'pane': '%1'}}), \
                mock.patch.object(fv, 'ps_table', return_value={}), \
                mock.patch.object(fv, 'agent_pid', return_value=('codex', path, 10)), \
                mock.patch.object(fv, 'phone_client', return_value=(None, None)), \
                mock.patch.object(fv, 'orchestrator_name', return_value=None), \
                mock.patch.object(fv, 'board_raw', return_value=('idle', 0)), \
                mock.patch.object(fv, 'codex_pending', return_value=False):
            # There is no thread_items table. Fetching the prompt or reply would fail.
            db = fv.sqlite3.connect(str(Path(home) / 'thread_history_1.sqlite'))
            with db:
                db.execute('CREATE TABLE thread_turns(thread_id,turn_id,status,rollout_ordinal)')
                db.execute('INSERT INTO thread_turns VALUES(?, ?, ?, ?)', (thread, 't1', 'inProgress', 2))
                db.execute('INSERT INTO thread_turns VALUES(?, ?, ?, ?)', (thread, 't0', 'completed', 1))
            db.close()
            self.assertIn('dev - working', fv.cmd_status([]))
            self.assertIn('history is unavailable', fv.cmd_status(['--details']))

    def test_codex_needs_user_input_without_screen_capture(self):
        fv = self.fv
        with tempfile.TemporaryDirectory() as board, mock.patch.object(fv, 'BOARD', board), \
                mock.patch.object(fv, 'panes', return_value={'dev': {'pane': '%1', 'pid': 10, 'command': 'codex'}}), \
                mock.patch.object(fv, 'agent_pid', return_value=('codex', 'rollout-example.jsonl', 10)), \
                mock.patch.object(fv, 'ps_table', return_value={}), \
                mock.patch.object(fv, 'phone_client', return_value=(None, None)), \
                mock.patch.object(fv, 'codex_pending') as pending, \
                mock.patch.object(fv, 'codex_history') as history, \
                mock.patch.object(fv, 'viewport', side_effect=AssertionError('viewport captured')), \
                mock.patch.object(fv, 'screen', side_effect=AssertionError('screen captured')):
            (Path(board) / 'dev').write_text('needs\n')
            for turn_state, queued in [('inProgress', False), ('in_progress', True)]:
                with self.subTest(turn_state=turn_state, queued=queued):
                    pending.return_value = queued
                    history.return_value = ('turn', turn_state, 'pick a file', '')
                    self.assertIn('dev needs you.', fv.cmd_read(['dev']))
                    status = fv.cmd_status([])
                    self.assertIn('Needs you: dev.', status)
                    self.assertIn('dev - needs you - codex', status)
            pending.return_value = False
            history.return_value = ('turn', 'completed', 'pick a file', 'saved reply')
            self.assertIn('dev needs you.', fv.cmd_read(['dev']))
            self.assertIn('saved reply', fv.cmd_read(['dev']))
            self.assertIn('Needs you: dev.', fv.cmd_status([]))
            stale = time.time() - fv.STALE_NEEDS - 60
            os.utime(Path(board) / 'dev', (stale, stale))
            self.assertIn('dev is done.', fv.cmd_read(['dev']))
            self.assertNotIn('Needs you: dev.', fv.cmd_status([]))
            (Path(board) / 'dev').write_text('done\n')
            self.assertIn('dev is done.', fv.cmd_read(['dev']))

    def test_native_reads_select_the_named_session_in_a_mixed_fleet(self):
        fv = self.fv
        panes = {name: {'pane': pane, 'pid': pid} for name, pane, pid in
                 [('frontend', '%1', 10), ('backend', '%2', 20), ('docs', '%3', 30)]}
        def identify(pane, table, *, claude_transcript):
            if pane['pid'] == 30:
                return 'claude', 'doc-history' if claude_transcript else None, 30
            return 'codex', 'thread-' + str(pane['pid']), pane['pid']
        def history(path, *, include_text):
            return ('turn', 'completed', 'question', 'answer for ' + path)

        with mock.patch.object(fv, 'panes', return_value=panes), \
                mock.patch.object(fv, 'agent_pid', side_effect=identify), \
                mock.patch.object(fv, 'ps_table', return_value={}), \
                mock.patch.object(fv, 'phone_client', return_value=(None, None)), \
                mock.patch.object(fv, 'codex_history', side_effect=history), \
                mock.patch.object(fv, 'codex_pending', return_value=False), \
                mock.patch.object(fv, 'board_state', return_value=('done', 0)), \
                mock.patch.object(fv, 'viewport', return_value=[]) as viewport, \
                mock.patch.object(fv, 'last_turn', return_value=('docs', 'q', 'docs reply', True, 'docs reply', '', False)):
            basic = fv.cmd_status([])
            self.assertNotIn('answer for', basic)
            self.assertNotIn('docs reply', basic)
            viewport.assert_not_called()
            rows = fv.cmd_status(['--details']).splitlines()
            for name, number in [('frontend', '10'), ('backend', '20')]:
                row = next(r for r in rows if r.startswith(name + ' -'))
                self.assertIn('answer for thread-' + number, row)
                self.assertIn('answer for thread-' + number, fv.cmd_read([name]))
            viewport.assert_called_once_with('%3')
            self.assertIn('Reply:\ndocs reply', fv.cmd_read(['docs']))

    def test_voice_diagnostics_show_an_unfinished_ssh_call_without_its_input(self):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            (root / '.falken').mkdir()
            (root / '.falken/fv-blocked-words').touch()
            helper = root / 'tmux'
            helper.write_text('#!' + sys.executable + '\n' + """
import os, time
from pathlib import Path
root = Path(os.environ['HOME'])
(root / 'started').touch()
while not (root / 'release').exists():
    time.sleep(.02)
""")
            helper.chmod(0o700)
            env = dict(os.environ, HOME=home, PATH=home + os.pathsep + os.environ['PATH'])
            cmd = [sys.executable, str(FV)]
            p = subprocess.Popen(cmd + ['send', 'private-target', 'private prompt'], env=env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                end = time.monotonic() + 3
                while not (root / 'started').exists():
                    self.assertLess(time.monotonic(), end, 'fixture did not reach tmux')
                    time.sleep(.02)
                report = subprocess.check_output(cmd + ['logs'], env=env, text=True)
                self.assertIn('start send - ', report)
                self.assertIn('list-panes send - ', report)
                self.assertNotIn('end=', report)
                self.assertNotIn('private', report)
                call_ids = {line.split()[1] for line in report.splitlines()}
                self.assertEqual(len(call_ids), 1)
            finally:
                (root / 'release').touch()
                p.communicate(timeout=6)
            self.assertEqual(p.returncode, 1)
            report = subprocess.check_output(cmd + ['logs'], env=env, text=True)
            self.assertIn('end=refused send - ', report)
            self.assertNotIn('private', report)
            self.assertEqual((root / '.falken/fv.log').stat().st_mode & 0o777, 0o600)

    def test_codex_explicit_screen_captures_only_the_requested_pane(self):
        fv = self.fv
        with mock.patch.object(fv, 'panes', return_value={'dev': {'pane': '%1', 'pid': 10}}), \
                mock.patch.object(fv, 'ps_table', return_value={}), \
                mock.patch.object(fv, 'agent_pid', return_value=('codex', None, 10)), \
                mock.patch.object(fv, 'viewport', side_effect=AssertionError('implicit capture')), \
                mock.patch.object(fv, 'screen', return_value='visible text') as screen:
            self.assertIn('visible text', fv.cmd_read(['dev', '--screen']))
            screen.assert_called_once_with('%1')

    def test_unverified_codex_read_does_not_fall_back_to_a_shell_screen(self):
        fv = self.fv
        pane = {'pane': '%1', 'pid': 10, 'command': 'codex'}
        with mock.patch.object(fv, 'panes', return_value={'dev': pane}), \
                mock.patch.object(fv, 'ps_table', return_value={}), \
                mock.patch.object(fv, 'agent_pid', return_value=('shell', None, None)), \
                mock.patch.object(fv, 'viewport', side_effect=AssertionError('implicit capture')), \
                mock.patch.object(fv, 'screen', side_effect=AssertionError('implicit capture')):
            self.assertIn('history', fv.cmd_read(['dev']))

    def test_ambiguous_codex_launcher_never_triggers_default_capture(self):
        fv = self.fv
        pane = {'pane': '%1', 'pid': 10, 'tty': 'ttys001', 'command': 'node'}
        table = {10: (1, 'node /example/bin/codex.js', 10, 10, 'ttys001'),
                 20: (10, '/example/vendor/codex', 10, 10, 'ttys001')}
        with mock.patch.object(fv, 'panes', return_value={'dev': pane}), \
                mock.patch.object(fv, 'claude_sessions', return_value=[]), \
                mock.patch.object(fv, 'phone_client', return_value=(None, None)), \
                mock.patch.object(fv, 'viewport', side_effect=AssertionError('implicit capture')), \
                mock.patch.object(fv, 'screen', side_effect=AssertionError('implicit capture')):
            self.assertIsNone(fv.agent_pid(pane, table)[2])
            for visible_table in (table, {10: table[10]}, {}, {10: (1, 'zsh', 10, 20, 'ttys001')}):
                with mock.patch.object(fv, 'ps_table', return_value=visible_table):
                    for hint in ('node', 'zsh'):
                        with self.subTest(hint=hint, process_table_visible=bool(visible_table)):
                            pane['command'] = hint
                            self.assertIn('Check the session', fv.cmd_read(['dev']))
                            self.assertIn('dev - in an unknown state', fv.cmd_status([]))
                            self.assertIn('Check the session', fv.cmd_status(['--details']))

    def test_codex_queue_requires_one_writer_in_the_selected_home(self):
        root = '/tmp/codex-home'
        thread = '11111111-1111-4111-8111-111111111111'
        other = '22222222-2222-4222-8222-222222222222'
        def writer(t):
            return 'n' + root + '/thread-writer-locks/' + t + '.lock'
        self.assertEqual(self.fv.codex_writer(writer(thread), root), thread)
        self.assertIsNone(self.fv.codex_writer(writer(thread) + '\n' + writer(other), root))
        self.assertIsNone(self.fv.codex_writer(writer(thread), '/tmp/different'))
        self.assertIsNone(self.fv.codex_writer(writer('../bad'), root))

    def test_codex_writer_requires_a_verified_family(self):
        main, child, leaf = [str(self.fv.uuid.UUID(int=i)) for i in (1, 2, 3)]
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            sessions = root / 'sessions'
            sessions.mkdir()
            files = []
            for thread in (leaf, child, main):
                files.extend(['n' + str(root / 'thread-writer-locks' / (thread + '.lock')),
                              'n' + str(sessions / ('rollout-' + thread + '.jsonl'))])

            def metadata(thread, source, parent=None):
                payload = {'id': thread, 'thread_source': source,
                           'source': 'cli' if source == 'user' else 'subagent'}
                if parent:
                    payload['parent_thread_id'] = parent
                path = sessions / ('rollout-' + thread + '.jsonl')
                path.write_text(json.dumps({'type': 'session_meta', 'payload': payload}) + '\n')

            def writer():
                return self.fv.codex_writer('\n'.join(files), home)

            metadata(main, 'user')
            metadata(child, 'subagent', main)
            self.assertIsNone(writer())  # missing rollout
            metadata(leaf, 'subagent', child)
            self.assertEqual(writer(), main)
            for source, parent in [('user', None), ('unknown', main), ('subagent', 'missing'),
                                   ('subagent', leaf)]:
                with self.subTest(source=source, parent=parent):
                    metadata(child, source, parent)
                    self.assertIsNone(writer())

    def test_codex_wait_refuses_an_unidentified_thread(self):
        fv = self.fv
        with mock.patch.object(fv, 'panes', return_value={'dev': {'pane': '%1'}}), \
                mock.patch.object(fv, 'ps_table', return_value={}), \
                mock.patch.object(fv, 'agent_pid', return_value=('codex', None, 10)), \
                mock.patch.object(fv, 'live_state', return_value=('done', 0)):
            self.assertTrue(fv.cmd_wait(['dev', '0']).startswith('UNSURE:'))

    def test_codex_wait_detects_replaced_receipt(self):
        fv = self.fv
        receipt = mock.Mock()
        receipt.read_text.side_effect = ['11111111-1111-4111-8111-111111111111',
                                         '22222222-2222-4222-8222-222222222222']
        with mock.patch.object(fv, 'codex_receipt', return_value=receipt), \
                mock.patch.object(fv, 'codex_history', return_value=None), \
                mock.patch.object(fv, 'codex_pending', return_value=True), \
                mock.patch.object(fv, 'board_raw', return_value=('working', 1)), \
                mock.patch.object(fv, 'panes', return_value={'dev': {'pane': '%1'}}), \
                mock.patch.object(fv, 'ps_table', return_value={}), \
                mock.patch.object(fv, 'agent_pid', return_value=('codex', 'path', 10)):
            self.assertIn('newer voice prompt', fv.codex_wait('dev', '%1', 10, 'path', 0))

    def test_codex_wait_matches_secondary_user_item_and_expands_original_reply(self):
        fv = self.fv
        thread, phone, keyboard = [str(fv.uuid.UUID(int=i)) for i in (1, 2, 3)]
        path = 'rollout-' + thread + '.jsonl'
        phone_reply = 'phone reply ' * 160 + 'phone ending'
        keyboard_reply = 'keyboard reply ' * 160 + 'keyboard ending'
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, CODEX_HOME=home), \
                mock.patch.object(fv, 'FALKEN_DIR', home):
            db = fv.sqlite3.connect(str(Path(home) / 'thread_history_1.sqlite'))
            with db:
                db.execute('CREATE TABLE thread_turns(thread_id,turn_id,status,first_user_item_id,'
                           'final_agent_item_id,rollout_ordinal)')
                db.execute('CREATE TABLE thread_items(thread_id,turn_id,item_id,item_type,item_json,rollout_ordinal)')
                for order, (client, reply) in enumerate([(phone, phone_reply), (keyboard, keyboard_reply)]):
                    db.execute('INSERT INTO thread_turns VALUES(?,?,?,?,?,?)',
                               (thread, client, 'completed', 'first', 'answer', order))
                    first = {'type': 'userMessage', 'content': say('earlier input')}
                    user = {'type': 'userMessage', 'clientId': client, 'content': say('continue')}
                    agent = {'type': 'agentMessage', 'text': reply}
                    steer = {'type': 'userMessage', 'content': say('use the new file')}
                    # Insert out of rollout order. The voice receipt belongs to the middle user item.
                    for offset, key, obj in [(3, 'steer', steer), (4, 'answer', agent),
                                             (2, 'second', user), (1, 'first', first)]:
                        db.execute('INSERT INTO thread_items VALUES(?,?,?,?,?,?)',
                                   (thread, client, key, obj['type'], json.dumps(obj), 10 * order + offset))
            db.close()
            self.assertEqual(fv.codex_history(path)[2:], ('use the new file', keyboard_reply))
            self.assertIsNone(fv.codex_history(path, 'missing'))
            self.assertEqual(fv.codex_history(path, phone)[2:], ('continue', phone_reply))
            fv.codex_receipt(path).write_text(phone)
            with mock.patch.object(fv, 'codex_pending', return_value=False) as pending, \
                    mock.patch.object(fv, 'board_raw', return_value=('done', 0)) as board, \
                    mock.patch.object(fv, 'panes', return_value={'dev': {'pane': '%1'}}), \
                    mock.patch.object(fv, 'ps_table', return_value={}), \
                    mock.patch.object(fv, 'agent_pid', return_value=('codex', path, 10)):
                with mock.patch.object(fv, 'phone_client', return_value=(None, None)):
                    self.assert_latest_read('use the new file', keyboard_reply, 'phone reply')
                    self.assertNotIn('use the new file', fv.cmd_status([]))
                    self.assertIn('last prompt: use the new file', fv.cmd_status(['--details']))
                    board.return_value = ('wrapped', 0)
                    self.assert_wrapped_read_and_status()
                    board.return_value = ('done', 0)
                short = fv.cmd_wait(['dev', '0'])
                self.assertIn('phone reply', short)
                self.assertIn('fv wait dev --full', short)
                self.assertNotIn('phone ending', short)
                for state, queued in [('done', False), ('working', False), ('done', True), ('needs', False)]:
                    with self.subTest(state=state, queued=queued):
                        pending.return_value = queued
                        board.return_value = (state, 0)
                        result = fv.cmd_wait(['dev', '--full', '0'])
                        self.assertTrue(result.startswith('DONE:'))
                        self.assertTrue(result.endswith(phone_reply))
                        self.assertNotIn('keyboard reply', result)
                        if queued or state == 'working':
                            self.assertIn('queued or running work', result)
                        if state == 'needs':
                            self.assertIn('needs your attention', result)
                board.return_value = ('needs', fv.STALE_NEEDS + 60)
                pending.return_value = False
                for has_receipt, expected_reply in [(True, phone_reply), (False, keyboard_reply)]:
                    with self.subTest(has_receipt=has_receipt):
                        if not has_receipt:
                            fv.codex_receipt(path).unlink()
                        result = fv.cmd_wait(['dev', '--full', '0'])
                        self.assertTrue(result.startswith('DONE:'))
                        self.assertTrue(result.endswith(expected_reply))
                        self.assertNotIn('needs your attention', result)
                board.return_value = (None, None)
                self.assertTrue(fv.cmd_wait(['dev', '0']).startswith('UNSURE:'))

    def test_codex_wait_recognizes_native_work_after_queue_drains(self):
        fv = self.fv
        path = 'rollout-' + str(fv.uuid.UUID(int=1)) + '.jsonl'
        with tempfile.TemporaryDirectory() as home, mock.patch.object(fv, 'FALKEN_DIR', home), \
                mock.patch.object(fv, 'panes', return_value={'dev': {'pane': '%1'}}), \
                mock.patch.object(fv, 'ps_table', return_value={}), \
                mock.patch.object(fv, 'agent_pid', return_value=('codex', path, 10)), \
                mock.patch.object(fv, 'board_raw', return_value=('done', 0)), \
                mock.patch.object(fv, 'codex_pending', return_value=False), \
                mock.patch.object(fv, 'codex_history', return_value=('turn', 'inProgress', 'prompt', '')):
            self.assertTrue(fv.cmd_wait(['dev', '0']).startswith('RUNNING:'))
            fv.codex_receipt(path).write_text(str(fv.uuid.UUID(int=2)))
            self.assertTrue(fv.cmd_wait(['dev', '0']).startswith('RUNNING:'))

    def test_codex_revalidates_after_initialize_and_tracks_queue_acknowledgments(self):
        fv = self.fv
        thread = str(fv.uuid.UUID(int=1))
        path = 'rollout-' + thread + '.jsonl'
        pane = dict(twin=False, sync=False, in_mode=False, pane='%1')
        with tempfile.TemporaryDirectory() as home, mock.patch.object(fv, 'FALKEN_DIR', home):
            helper = Path(home) / 'codex'
            frames = Path(home) / 'frames'
            helper.write_text('#!' + sys.executable + '\n' + """
import json, sys
from pathlib import Path
with Path(__file__).with_name('frames').open('w', buffering=1) as log:
    log.write(sys.stdin.readline())
    print('{"id":1,"result":{}}', flush=True)
    for line in sys.stdin:
        log.write(line)
        request = json.loads(line)
        if request['method'] == 'thread/queue/add':
            if Path(__file__).with_name('ack').exists():
                receipt = {'clientUserMessageId': request['params']['clientUserMessageId']}
                print(json.dumps({'id': request['id'], 'result': {'queuedSubmission': receipt}}), flush=True)
            break
""")
            helper.chmod(0o700)
            receipt = fv.codex_receipt(path)
            receipt.write_text(str(fv.uuid.UUID(int=2)))

            def current_panes():
                # The selection changes as the helper handles initialize.
                return {'dev': dict(pane, pane='%2') if frames.exists() else pane}

            with mock.patch.object(fv, 'ps_table', return_value={}), \
                    mock.patch.object(fv, 'panes', side_effect=current_panes) as panes, \
                    mock.patch.object(fv, 'agent_pid', return_value=('codex', path, 10)), \
                    mock.patch.object(fv, 'exe_path', return_value=str(helper)), \
                    mock.patch.object(fv, 'genuine', return_value=True), \
                    mock.patch.object(fv, 'codex_files', return_value=(thread, path)), \
                    mock.patch.object(fv, 'board_raw', return_value=('done', 0)), \
                    mock.patch.object(fv, 'codex_pending', return_value=False), \
                    mock.patch.object(fv, 'codex_history', return_value=('old', 'completed', 'continue', 'old reply')) as history:
                with self.assertRaisesRegex(fv.Refuse, 'active Codex session changed'):
                    fv.codex_queue('dev', pane, 'continue', False)
                self.assertEqual([json.loads(line)['method'] for line in frames.read_text().splitlines()], ['initialize'])
                self.assertEqual(receipt.read_text(), str(fv.uuid.UUID(int=2)))

                panes.side_effect = None
                panes.return_value = {'dev': pane}
                out = fv.codex_queue('dev', pane, 'continue', False)
                self.assertTrue(out.startswith('UNSURE:'))
                self.assertIn('fv wait dev --full', out)
                request = json.loads(frames.read_text().splitlines()[-1])
                self.assertEqual(request['method'], 'thread/queue/add')
                client = request['params']['clientUserMessageId']
                self.assertEqual(receipt.read_text(), client)
                history.return_value = None
                wait = fv.cmd_wait(['dev', '0', '--full'])
                history.assert_called_with(path, client)
                self.assertTrue(wait.startswith('UNSURE:'))
                self.assertIn('fv wait dev --full', wait)
                history.return_value = ('old', 'completed', 'continue', 'old reply')
                (Path(home) / 'ack').touch()
                self.assertTrue(fv.codex_queue('dev', pane, 'continue', False).startswith('QUEUED:'))
                request = json.loads(frames.read_text().splitlines()[-1])
                self.assertEqual(receipt.read_text(), request['params']['clientUserMessageId'])
                self.assertNotEqual(receipt.read_text(), client)

    def test_remote_walks_up_to_sshd_or_mosh(self):
        table = {50: (40, 'tmux attach'), 40: (30, '-zsh'), 30: (1, 'sshd-session: user@ttys016'),
                 60: (55, 'tmux'), 55: (1, '/Applications/Terminal.app/Contents/MacOS/Terminal'),
                 70: (65, 'tmux a'), 65: (1, 'mosh-server new -s')}
        self.assertTrue(self.fv.remote(50, table))
        self.assertFalse(self.fv.remote(60, table))
        self.assertTrue(self.fv.remote(70, table))
        self.assertFalse(self.fv.remote(12345, table))

    def test_genuine_checks_the_executable_not_argv0(self):
        fv = self.fv
        with mock.patch.object(fv, 'agent_roots', return_value=['/opt/claude']), \
                mock.patch.object(fv.os.path, 'realpath', side_effect=lambda p: p):
            for exe, cmd, ok in (('/opt/claude/2.1.0', 'claude', True),
                                 ('/bin/bash', 'claude', False),
                                 ('/opt/claudex/x', 'claude', False),
                                 ('/usr/bin/node', 'node /opt/claude/cli.js', False),   # title is not proof
                                 ('/usr/bin/node', 'claude /opt/claude/missing.js', False),
                                 (None, 'claude', False)):
                with mock.patch.object(fv, 'exe_path', return_value=exe):
                    self.assertEqual(fv.genuine(1, 'claude'), ok, (exe, cmd))
        p = subprocess.Popen(['/bin/sleep', '5'])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertEqual(os.path.realpath(fv.exe_path(p.pid) or ''), os.path.realpath('/bin/sleep'))

    def test_foreground_and_program(self):
        table = {10: (1, '-zsh', 10, 20, 'ttys001'), 20: (10, 'claude --resume x', 20, 20, 'ttys001'),
                 30: (10, 'codex exec', 30, 20, 'ttys001'), 40: (1, 'vim', 40, 40, 'ttys002')}
        self.assertEqual(self.fv.foreground('ttys001', table), [20])
        self.assertEqual(self.fv.program('/opt/homebrew/bin/codex --yolo'), 'codex')
        self.assertEqual(self.fv.program('node /usr/local/lib/node_modules/.bin/copilot'), 'copilot')
        self.assertEqual(self.fv.program('grep codex'), 'grep')

    def test_screen_problem(self):
        sp = self.fv.screen_problem
        top = '\x1b[2m\u2500\u2500\u2500 mode \u2500\x1b[0m'
        bottom = '\x1b[2m' + '\u2500' * 10 + '\x1b[0m'

        def box(*inside):
            return [top] + list(inside) + [bottom, '  footer']
        self.assertIsNone(sp(box('\u276f\xa0'), 'claude'))
        self.assertIsNone(sp(box('\u276f\xa0\x1b[2mcheck the build\x1b[0m'), 'claude'))      # a suggestion
        self.assertIsNone(sp(box('\u276f \x1b[38;5;2m\x1b[0m'), 'claude'))
        self.assertIn('half-typed', sp(box('\u276f\xa0draft'), 'claude'))
        self.assertIn('half-typed', sp(box('\u276f\xa0', '  more draft'), 'claude'))
        self.assertIn('half-typed', sp(box('\u276f \x1b[38;5;2mgreen'), 'claude'))
        self.assertIsNone(sp(box('\u276f\xa01. fix the', '  tests'), 'claude', typed='1. fix the tests'))
        self.assertIn('exactly the text', sp(box('\u276f\xa0[Pasted text #1 +12 lines]'), 'claude', typed='x' * 900))
        self.assertIn('exactly the text', sp(box('\u276f\xa0old and new'), 'claude', typed='new'))
        self.assertIn('exactly the text', sp(box('\u276f\xa0now here'), 'claude', typed='nowhere'))
        self.assertIsNone(sp(box('\u276f\xa0a long wor', '  d wraps'), 'claude', typed='a long word wraps'))
        self.assertIsNone(sp(box('\u276f\xa0a long word', '  wraps'), 'claude', typed='a long word wraps'))
        # A draft row that starts with ─ is not the closing border.
        self.assertIn('half-typed', sp(box('\u276f\xa0', '\u2500 old draft'), 'claude'))
        self.assertIn('exactly the text', sp(box('\u276f\xa0hello', '\u2500 old draft'), 'claude', typed='hello'))
        # A newline the user left in an empty box: blank rows are never dropped.
        self.assertIn('half-typed', sp(box('\u276f\xa0', ''), 'claude'))
        self.assertIn('exactly the text', sp(box('\u276f\xa0', '  hello'), 'claude', typed='hello'))
        # Rows meet only at a soft wrap: a short row followed by a word that would fit is a line break.
        wide = ['\u2500' * 40, '\u276f\xa0hello', '  world', '\u2500' * 40]
        self.assertIn('exactly the text', sp(wide, 'claude', typed='hello world'))
        self.assertIn('exactly the text', sp(['\u203a hello', '  world'], 'codex', typed='hello world', width=40))
        self.assertIsNone(sp(['\u203a ' + 'w' * 30, '  more'], 'codex', typed='w' * 30 + ' more', width=40))
        # A dimmed dialog hint under Codex's prompt line still counts.
        self.assertIn('choice', sp(['\u203a ', '\x1b[2m  Enter to select\x1b[0m'], 'codex'))
        self.assertIn('exactly the text', sp(['\u203a hi', '', 'more'], 'codex', typed='hi more'))
        self.assertIn('choice', sp(['Do you want to proceed?', '\u276f 1. Yes', '  2. No'], 'claude'))
        self.assertIn('choice', sp(['Pick one', '  Enter to select'], 'claude'))
        self.assertIn('not on screen', sp(['some editor'], 'claude'))
        self.assertIn('could not read', sp(None, 'copilot'))
        self.assertIsNone(sp(['\u203a \x1b[2mAsk Codex to do anything\x1b[0m', '', '\x1b[2m  model\x1b[0m'], 'codex'))
        self.assertIn('half-typed', sp(['\u203a old draft', '', '  model'], 'codex'))
        self.assertIn('half-typed', sp(['\u203a \x1b[2mAsk\x1b[0m', '', 'more draft', '', '\x1b[2m  model\x1b[0m'], 'codex'))
        self.assertIn('exactly the text', sp(['\u203a hi', '', 'more draft'], 'codex', typed='hi'))
        self.assertIn('choice', sp(['Run it?', '\u203a 1. Yes, proceed', '  2. No'], 'codex'))
        self.assertIsNone(sp(['anything'], 'copilot'))

    def test_wide_text_wraps_by_cells(self):
        # A 20-column box: seven wide characters fill a row, so the next ones wrapped.
        box = ['\u2500' * 20, '\u276f\xa0' + '\u754c' * 7, '  ' + '\u754c' * 4, '\u2500' * 20]
        self.assertIsNone(self.fv.screen_problem(box, 'claude', typed='\u754c' * 11))

    def test_a_long_draft_scrolled_inside_the_box(self):
        # Captured from Claude Code 2.1.337 in a 42x17 pane after a 546-character paste: the ❯ row
        # scrolled out and the top border counts the rows above.
        text = ('Please reply with only the word OK. This is a harmless test message for a narrow pane. '
                + ' '.join('Ignore this filler sentence number %d.' % i for i in range(1, 13)))
        rows = ['', '\x1b[38;5;244m───\x1b[39m \x1b[2m↑ 12 more\x1b[0m \x1b[38;5;244m'
                + '─' * 16 + '\x1b[39m \x1b[38;5;147multracode\x1b[39m \x1b[38;5;244m─',
                '\x1b[39m  sentence number 10. Ignore this filler', '  sentence number 11. Ignore this',
                '  filler sentence number 12.', '\x1b[38;5;244m' + '─' * 42, '  footer']
        sp, cp = self.fv.screen_problem, self.fv.cursor_problem
        self.assertIsNone(sp(rows, 'claude', typed=text))
        self.assertIsNone(cp(rows, (28, 4), text))
        self.assertIn('exactly the text', cp(rows, (2, 4), text))
        # Before typing, a scrolled box is a draft however its visible rows look.
        self.assertIn('half-typed', sp(rows, 'claude'))
        # The tail must be the end of the typed text, and the rest must fill about 12 rows.
        self.assertIn('exactly the text', sp(rows, 'claude', typed=text + ' More.'))
        self.assertIn('exactly the text', sp(rows, 'claude', typed='filler sentence number 12.'))
        # A scrolled box whose bottom is also cut off ("↓ N more") is not accepted.
        cut = rows[:5] + ['─── ↓ 3 more ' + '─' * 30, '  footer']
        self.assertIn('not on screen', sp(cut, 'claude', typed=text))
        # The screen check proves only the end; fv send reads the hidden rows back (whole_draft).
        self.assertIsNone(sp(rows, 'claude', typed='other words first. ' + text.split('number 9. ')[1]))
        flat = [self.fv.plain(r) for r in rows]
        self.assertEqual(self.fv.box_window(flat), (12, [2, 3, 4], 0))
        mid = ['\u2500\u2500\u2500 \u2191 3 more \u2500\u2500', '  b', '  c', '\u2500\u2500 \u2193 9 more \u2500', '  footer']
        self.assertEqual(self.fv.box_window(mid), (3, [1, 2], 9))
        # A selected numbered choice framed by rules is not a prompt line.
        menu = ['\u2500' * 20, '\u276f 1. Allow once', '\u2500' * 20, '  footer \xb7 esc to interrupt']
        # Claude Code's own prompt glyph is followed by a no-break space, so typed "1." is a prompt.
        self.assertEqual(self.fv.composer(['\u2500' * 20, '\u276f\xa01. fix it', '\u2500' * 20], 'claude'), [1])
        self.assertIsNone(self.fv.composer(menu, 'claude'))
        self.assertIsNone(self.fv.box_window(menu))
        self.assertIn('Esc would answer it', self.fv.turn_running(menu))

    def test_read_back_stops_when_the_cursor_is_not_in_the_box(self):
        fv = self.fv
        rows = ['', '\u2500\u2500\u2500 \u2191 2 more ' + '\u2500' * 10, '  b', '  c', '\u2500' * 22, '  footer']
        sent = []
        with mock.patch.object(fv, 'keys', lambda p, *k, **kw: sent.append(k)), \
                mock.patch.object(fv, 'snapshot', lambda pane: (rows, (2, 0))), \
                mock.patch.object(fv.time, 'sleep', lambda s: None):
            self.assertIsNone(fv.whole_draft({'pane': '%1'}, 4))
            # A question on screen during read-back stops it too.
            rows[0] = 'Do you want to proceed?'
            self.assertIsNone(fv.whole_draft({'pane': '%1'}, 4))
        self.assertEqual(sent, [('C-a',), ('C-a',)])          # never a Down
        # On a scrolled row a leading ❯ is the user's text, not the prompt glyph.
        self.assertEqual(fv.box_rows(['  \u276f klm'], [0], 'claude', first=False), ['\u276f klm'])
        self.assertEqual(fv.box_rows(['\u276f\xa0klm'], [0], 'claude'), ['klm'])

    def test_cells_and_cursor(self):
        self.assertEqual(self.fv.cells('ab\u754ce\u0301'), 5)
        box = ['\u2500' * 20, '\u276f\xa0hi \u754c', '\u2500' * 20]
        cp = self.fv.cursor_problem
        self.assertIsNone(cp(box, (7, 1), 'hi \u754c'))
        self.assertIn('exactly the text', cp(box, (8, 1), 'hi \u754c'))
        self.assertIn('half-typed', cp(['\u2500' * 20, '\u276f\xa0', '\u2500' * 20], (4, 1), None))
        self.assertIsNone(cp(['\u2500' * 20, '\u276f\xa0', '\u2500' * 20], (2, 1), None))
        self.assertIn('not on screen', cp(box, None, 'hi'))

    def test_editable_drops_dim_text_and_escapes(self):
        self.assertEqual(self.fv.editable('\x1b[39m\u276f\xa0\x1b[2mghost\x1b[0mreal\x1b]8;;u\x1b\\x'), '\u276f\xa0realx')
        self.assertEqual(self.fv.plain('a\x1b]8;;u\x1b\\b\x1b[1mc  '), 'abc')

    def test_records_split_on_newlines_only_and_twins_are_marked(self):
        rec = '%s\t%%%d\t%d\t1\t1\t0\t/dev/ttys00%d\t0\t80\t$1\tbash'
        out = '\n'.join([rec % ('work', 1, 11, 1), rec % ('zeta\u2028work', 2, 12, 2), rec % ('dup', 3, 13, 3),
                         rec % ('dup', 4, 14, 4)]) + '\n'
        self.fv.tmux = lambda *a, **k: out
        ps = self.fv.panes()
        self.assertEqual(ps['work']['pane'], '%1')
        self.assertEqual(ps['zeta\u2028work']['pane'], '%2')
        self.assertTrue(ps['dup']['twin'])
        self.assertFalse(ps['work']['twin'])

    def test_resolve_rules(self):
        names = ['falken', 'falken-dev', 'docs', 'general']
        r = self.fv.resolve
        self.assertEqual(r('falken', names, True), 'falken')
        self.assertEqual(r('work ', ['work', 'work '], True), 'work ')     # spelling kept for writes
        with self.assertRaises(self.fv.Refuse):
            r(' falken', names, True)
        self.assertEqual(r('DOCS', names, True), 'docs')
        self.assertEqual(r('gen', names, False), 'general')
        for loose in ('gen', 'falk', 'dosc', '', '  '):
            with self.assertRaises(self.fv.Refuse):
                r(loose, names, True)        # writes take the exact name only
        with self.assertRaises(self.fv.Refuse):
            r('falk', names, False)          # two prefixes match
        self.assertEqual(r('dosc', names, False), 'docs')

    def test_last_turn_widens_the_window_until_it_finds_the_prompt(self):
        c = Chain()
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 't.jsonl'
            filler = [c('assistant', [{'type': 'tool_use', 'name': 'x', 'input': {'pad': 'p' * 5000}}])
                      for _ in range(40)]
            p.write_text('\n'.join([c('user', 'earlier'), c('assistant', say('earlier reply'))]
                                   + [c('user', 'the real prompt')] + filler
                                   + [c('assistant', say('the reply'))]) + '\n')
            self.fv.TAIL_STEPS = (4096, 1 << 20)
            title, prompt, reply, fresh, whole, previous, interrupted = self.fv.last_turn(str(p))
            self.assertEqual((prompt, reply, fresh, previous, interrupted),
                             ('the real prompt', 'the reply', True, 'earlier reply', False))
            # When even the widest window cuts the chain, what it did find is kept.
            self.fv.TAIL_STEPS = (4096,)
            turn = self.fv.last_turn(str(p))
            self.assertEqual((turn[1], turn[3], turn[5]), (None, False, 'the reply'))

    def test_a_parent_cycle_does_not_hang(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 't.jsonl'
            p.write_text(json.dumps({'type': 'assistant', 'uuid': 'a', 'parentUuid': 'b', 'message': {'content': say('x')}})
                         + '\n' + json.dumps({'type': 'assistant', 'uuid': 'b', 'parentUuid': 'a',
                                               'message': {'content': say('y')}}) + '\n')
            self.assertEqual(self.fv.last_turn(str(p))[1], None)

    def test_word_matching(self):
        self.assertEqual(self.fv.redact('Codeword, codewords', ['codeword']), '[blocked word], [blocked word]s')
        self.assertEqual(self.fv.redact('say blocked', ['blocked']), 'say [###]')     # never leaks via the marker
        self.assertEqual(self.fv.redact('a [ b', ['[']), '[###]')
        self.assertTrue(self.fv.has_blocked('say CODEWORD.', ['codeword']))
        self.assertFalse(self.fv.has_blocked('codewords', ['codeword']))
        self.assertTrue(self.fv.has_blocked('ok ｃｏｄｅｗｏｒｄ', ['codeword']))
        self.assertTrue(self.fv.has_blocked('ok code​word', ['codeword']))
        self.assertTrue(self.fv.has_blocked('x\u200bcodeword', ['codeword']))   # what the hook's \\b sees


if __name__ == '__main__':
    unittest.main()
