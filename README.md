# Falken

**The falcon over your fleet.** A tmux control layer for running *many* Claude Code, Codex and GitHub Copilot CLI sessions at once without losing the thread.

When you're driving a dozen-plus coding-agent sessions across projects, the hard part isn't any single agent — it's knowing, at a glance, **which ones need you, which are working, and which are done.** Falken puts that on your tmux status bar, in a hot switcher, and (optionally) on physical LEDs.

## What it does

- **Live agent-state status bar** — every session reports its state via a provider-specific lifecycle hook. Across the whole fleet the bar shows `✋ needs you` (with wait time, longest-first), `● working`, `✓ done`, `■ wrapped` (parked), a stacked proportion bar, and a session count. A `◉` dot goes red the moment anything needs you.
- **Hot switcher** (`Opt-s`) — an `fzf` popup of every session with live state, urgency-ordered. Jump by typing a name; filter by state (`^F` cycles presets, or type `f:working needs` for a custom multi-select); wrap or kill inline.
- **A real state model** — `needs` (blocked on you: a permission or a question) · `working` · `done` (stopped, your call) · `wrapped` (you parked it) · `idle`. Plus sticky wrap, interrupt detection, and background-work awareness: a Claude session with a live background task (a background shell, an async MCP call, a workflow) keeps showing `working` while it runs, instead of falsely reading `done`. (Codex and Copilot CLI sessions resolve on `Stop`, plus a narrow fallback for each one's known turn ending that fires no hook: a Codex model-capacity error shows `needs`, a Copilot Ctrl+C shows `done` (or `needs` until the verify gate has seen the tree green again). See the FALKEN.md design log.)
- **Quick keys** — jump to the next session that needs you, cycle the done pile, wrap/unwrap, help — all one chord.
- **SP-1 LED integration (optional)** — mirror your Claude Code sessions onto a hardware controller: blink-cadence LEDs (needs = fast blink, working = pulse, done = solid, wrapped = off), Track buttons to jump between sessions, faders for fleet autopilot. See [`FELDD-CC-INTEGRATION.md`](FELDD-CC-INTEGRATION.md).

## Recognizing a session

The switcher pins the designated orchestrator first when it matches the current search and state filter. Other sessions keep their track and urgency order. Read each row from left to right: session name, colored state and icon, time in that state, then the active pane’s harness. The orchestrator keeps its first-row pin and role label. Desktop rows show Claude, Codex, Copilot or Unknown. On a narrow terminal the same indicators are `CC`, `CX`, `GH` and `?`, with `ORCH` marking the orchestrator. A shortened name is repeated in full at the end of its row so you can still search for and select it by its exact name. These labels use live pane and process metadata and carry no permission to send input.

Use `fv orchestrator` to find the coordinator and `fv status` to see its role alongside other sessions. By default a session named exactly `orchestrator` has the role. Use `fv orchestrator set NAME` to designate any exact live session, or `fv orchestrator clear` to leave the role vacant. An explicit designation follows a rename and expires when the session closes. Its replacement needs a new designation. The setting belongs to the running tmux server. Designation and discovery leave wrapped sessions parked.

## How it works

Falken is a handful of small, fast shell scripts plus thin Claude Code, Codex and Copilot CLI hook adapters — no daemon required for the core (the LED integration is a separate, optional driver).

- **Claude Code, Codex and Copilot CLI hooks** (`bin/claude-state-hook`, `bin/codex-state-hook` and `bin/copilot-state-hook`) write the same state contract to `~/.claude/agent-state/<session>`.
- In a tmux pane, launch `claude`, `codex-falken` or `copilot-falken` with your usual permissions. Codex loads Falken’s hooks for that process. Copilot loads its local `copilot-plugin/` for that process. Claude uses the hook entries you add to your existing settings.
- **tmux status scripts** (`bin/tmux-*`) read those files and render the bar, the reactive dot, and the switcher.
- `fv` gives a phone voice agent that can run commands over SSH (for example Rootshell's Voice Agent) clean text instead of screen reading: `fv status` lists session names, harnesses and states, `fv read` returns a Claude Code or Codex session's last prompt and reply from its history (other agents fall back to the screen), `fv send` types a prompt of up to 700 characters into Claude Code (longer typed text turns into a paste placeholder fv cannot check), `fv wait` waits up to 8 s (20 at most) and returns the reply once the session finishes (a voice model on synchronous tool calls cannot speak while fv runs, so fv keeps calls short, starts every result with a status word such as SENT, RUNNING or DONE, and tells the agent to stop and listen after a send instead of polling; each call is logged without its text in `~/.falken/fv.log`), `fv stop` interrupts the running turn (Esc, never Ctrl-C; the session stays open), `fv clear` deletes an unsent draft that would block `send` (Ctrl-E, Ctrl-U and Down only; it reports what the draft said, and Ctrl-Y in the session brings it back) and `fv switch` changes what the phone shows. For Codex, see the voice commands below. Claude Code fires no hook on an Esc interrupt, so the board and ordinary status can keep saying working. A detailed read checks for a recorded interrupt. `send --queue` lines prompts up behind a running turn. `send` takes the exact session name and types only when Claude Code owns the terminal, its prompt box is on screen and empty (the cursor proves it), the process's real executable (not just its name) lies in a Claude Code install directory (`~/.local/share/claude/versions`, or `claude /path` lines in `~/.falken/fv-agent-roots`; node-run installs are not accepted), and no question, menu or approval is open; it re-checks right before pressing Enter (a long draft that scrolled inside the box is read back row by row first, and Enter is held if someone typed in that session meanwhile), never sends text starting with `!`, and sends a `/` command only with `--slash`. It also refuses any word listed in `~/.falken/fv-blocked-words` (one per line, kept outside the repo; `send` needs the file to exist, empty means no words), and every line fv prints has those words redacted. Over a non-interactive SSH command, call it as `~/bin/fv`. These checks stop mistakes (the wrong session, a half-typed draft, an open question, a look-alike program); they are not a wall against someone who can already run commands as you, who could drive tmux directly or point `HOME` elsewhere.
- Every script is a single-pass, fork-light design, so it stays snappy even with dozens of sessions hammering one tmux server.

## Voice commands for Codex

From Rootshell, Dot or ChatGPT with background SSH access, ask for the session by its exact name. The agent can run these commands without attaching a terminal:

```sh
~/bin/fv send coding "Summarize the failing tests."
~/bin/fv wait coding
~/bin/fv wait coding --full
```

Send the first prompt in a newly opened Codex terminal to create its saved conversation. Then use the exact session name from FV. `QUEUED` means Codex accepted the prompt. To add work behind a running turn, use `fv send --queue coding "…"`. FV calls the native Codex queue by thread UUID, so terminal drafts stay intact. Use the terminal for Codex slash commands, interrupts and draft editing. Copilot CLI supports reads only.

Codex support requires a local native CLI with the native queue API, writer locks and local SQLite thread history (tested with 0.174.0), and `lsof`. For a custom install add `codex /absolute/install/directory` to `~/.falken/fv-agent-roots`. FV addresses the main conversation. When Codex has subagents, FV checks that every writer belongs to the same thread family. Its wait receipt stores the unique client message ID under `~/.falken`.

Codex reads and status use saved history and queue state. Only an explicit `fv read NAME --screen` captures the Codex pane. If a voice client stalls, ask it to check `~/bin/fv logs` in a fresh SSH call. Match the time and call ID to see the last host-side step and any recorded result. A missing result leaves submission uncertain. After a possibly submitted Codex prompt, check its receipt with `fv wait NAME --full` before retrying. The bounded local log records timing and resolved session names and omits prompt, reply and screen text.

## Install

```bash
git clone https://github.com/bnjreece/falken ~/falken
~/falken/scripts/install-commands    # make sure ~/bin is on your PATH
~/falken/scripts/install-agent-guide
```

If you installed the earlier combined guide, run `scripts/install-agent-guide` once from the updated checkout and start a fresh harness session. The installer adds the session guide and keeps the voice agent’s existing guide path.

Add the tmux key bindings and status line to `~/.tmux.conf`. For Claude Code, append the Falken hook entries to the existing event lists in your Claude settings and keep every existing entry. For Codex, review the additional Falken hooks through the CLI’s normal hook trust flow. See the [design log](FALKEN.md) for the adapters and tmux bindings.

If you explicitly want shortcuts that bypass provider safeguards, run `~/falken/scripts/install-commands --with-bypass-launchers`. This adds `xsd` for Codex (disables approvals and sandboxing) and `ghsd` for Copilot (enables `--yolo`). Re-running the standard installer preserves previously installed shortcuts.

## Automatic project checks

The board works without running project code. After upgrading, existing projects also need host authorization for automatic checks. To enable them, add the checkout’s physical Git root (use `pwd -P` at its root) to the host user's `~/.falken/trusted-repos.json`. For example:

```json
{
  "/absolute/path/to/project": { "verify": true }
}
```

Keep the file and its parent directory outside the checkout, owned by the host user, and writable only by that user. Each worktree needs its own entry. In an authorized checkout, the `falken` key in `package.json` selects the checks. Use `"tier": "prototype"` for lint or `"tier": "load-bearing"` for lint, typecheck and tests. The optional Claude lint-on-edit hook uses the same verification opt-in. When verification fails, the hook reports the result without forwarding command output to the model. Run the checks in the terminal for details.

If load-bearing checks need 1Password references from `.env.local`, also set `"secrets": true` on that exact checkout. Use a service account scoped to this project’s vault. Scripts in the checkout receive the resolved values. Use ordinary single-line assignments in the env file. Falken declines shell startup and loader settings and withholds the service-account token from check commands. Remove the entry to disable automatic checks. A project can still run tests when a person or coding agent explicitly invokes its own tools.

## Session visibility

The local switcher reads session names, state and process information. It lets the operator switch, wrap or kill sessions. `fv status` returns board metadata without prompt or reply text. Claude’s recorded state may lag its terminal after an interrupt. Use `fv read NAME` to request one conversation, or `fv status --details` to request excerpts across sessions. Use neutral session names when names themselves may disclose project details.

An SSH or voice client receives the output of the commands it runs. Grant access only to devices, accounts and AI services authorized for that work. The installer configures no remote connection. Local FV diagnostics include session names and timing.

### Following a direct Codex resume

A plain `codex resume UUID` can run without Falken lifecycle hooks. To repair its status without restarting the turn, run `tmux-state-sync --follow-resume SESSION PID` while it is working. Use the foreground Codex PID in a single tmux pane launched from its shell. The board checks the pane, terminal, process and original command, then reads only turn identifiers, sequence numbers and status for that UUID from the local Codex history database during normal refresh. No prompt or reply is read by the follower.

A running turn shows `working`. A completed turn returns to `idle` because no Stop hook ran verification. Failure or interruption shows `needs`. A separate state write, including a wrap or permission request, takes priority. The follower cannot detect a permission prompt without a hook or track an in-app thread switch. Use `tmux-state-sync --unfollow-resume SESSION` before switching threads. If the process or local history becomes unavailable, the last state stays visible. Claude Code, Copilot and wrapped sessions keep their existing behavior. Use the normal Falken launcher for future sessions with full hook support.

## First session

Start a fresh Claude Code or Codex session in any project and ask, “Using Falken, how do I check a session without waking it?” Both harnesses discover the same [Falken session guide](skills/falken-sessions/SKILL.md). Ordinary chat and agent work use the provider’s native tools. Use Falken when operating its board or a named Falken session. Dictation into a chat follows the same routing as typing. The installer links the guides for both harnesses and preserves existing custom skills.

For an external voice agent with SSH command access, set its Falken instructions to read `~/.agents/skills/falken-voice/SKILL.md` on the host when asked to operate a session. Then try “Read the latest reply from NAME.” The phone client needs that host connection and instruction. It can run `~/bin/fv help` to check which actions the installed release supports. On a fresh host, configure the private blocked-word list described above before enabling sends.

Contribute rules shared by Falken users to the operating guide first. A project's own repo owns its workflow and release policy. The user's private harness configuration owns personal permissions and credentials.

## Files

| Path | What |
|---|---|
| `bin/` | the scripts — status bar, reactive dot, hot switcher, hooks, splash |
| [`FALKEN.md`](FALKEN.md) | the full design log + backlog: what's built, what's parked, and why |
| [`FELDD-CC-INTEGRATION.md`](FELDD-CC-INTEGRATION.md) | the optional SP-1 hardware LED integration |
| [`SPLASH-CONCEPTS.md`](SPLASH-CONCEPTS.md) | boot-splash design explorations |

## License

MIT. See [`LICENSE`](LICENSE).

---

*[reece.is](https://reece.is) · the falcon over your fleet*
