# Falken local board

A local tmux switcher for operators who want a searchable session list with explicit state labels. It derives the name-first layout and orchestrator convention from [Falken at 5bf10a8](https://github.com/bnjreece/falken/tree/5bf10a856c2fbb56e169b30b97473a65753d9237). This standalone source tree has one runtime file, `bin/tmux-switch`, and retains the upstream MIT license.

## Use

Run `./bin/tmux-switch --list` against your existing tmux server. In a tmux client, run `./bin/tmux-switch`, type a session name, then press Enter to switch. Escape cancels. You can bind the picker to a tmux popup yourself if your environment permits it. The program requires Python 3.9+ at `/usr/bin/python3` and tmux with `-N` support. Interactive selection also requires fzf. Use your approved installations. No setup script is required.

Use `./bin/tmux-switch --mark working` in the current pane to mark its session. Outside tmux, supply the ID printed by `--list`, for example `./bin/tmux-switch --mark done --session '$2'`. Other states are `needs`, `idle`, `wrapped` and `unknown`. Filter with `--state needs`. A label records an operator's assessment. It can be stale and does not certify that any checks passed.

The matching orchestrator appears first. A session named exactly `orchestrator` is the initial convention. Use `./bin/tmux-switch --orchestrator` in its pane to designate a different session. To restore the name convention, use `tmux set-option -su @falken-orchestrator`. Both desktop and narrow layouts show the harness when tmux identifies the foreground command as Claude, Codex or Copilot. A shell, generic interpreter or unrecognized command shows Unknown.

## Capabilities for review

| Area | Behavior in this tree |
| --- | --- |
| Navigation | Lists the local tmux server, shows the selected pane's command name and switches the attached client by session ID. Uses a local fzf picker with inherited default bindings/options cleared. |
| State | Reads and writes a fixed session option for status and a server option for the orchestrator ID. Unmarked sessions show unknown. Session marks expire when the session closes. The server option expires with the server. |
| Data | Names and status are visible to the operator and processes with access to the same tmux server. Use neutral session names. The program creates no state files, logs, caches or transcript copies. An independently configured tmux persistence tool may save server options. |
| Agent control | No voice or SSH integration, prompt entry, automatic continuation, repository checks, credential handling or approval-bypass launchers. Operators start their approved agent CLI separately. |
| Provider integration | No Claude, Codex or Copilot hooks, plugin or skill registration, provider settings edits, history database queries or terminal pane capture. Automatic agent status would require a separately reviewed change. |
| Hardware and network | No hardware integration, localhost polling or application network calls. tmux uses its existing local socket. |

## Maintaining a downstream fork

Review this complete tree and its MIT notice before import. The picker has no runtime dependency on upstream Falken. Keep future imports selective: compare to the pinned upstream revision, bring over the desired behavior and tests, then review the new tree. A full merge from upstream would reintroduce excluded files. If automatic status is approved later, consider an adapter that maps an approved lifecycle event to one of the existing state values. Review the provider interface, authorization and retention before installing such an adapter.

Run `npm test` and `npm run lint` explicitly, or run the tests with `python3 -m unittest discover -s tests -v`. No npm dependencies are needed. Integration tests create their own temporary tmux server. This tree is a technical review candidate; workplace or client approval is a separate decision.
