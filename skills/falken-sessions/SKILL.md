---
name: falken-sessions
description: Operate the Falken session board, including its wrap state, switcher and orchestrator handoffs. Use only for work on Falken itself or when the request or established context identifies a Falken-managed session.
---

Use the current provider’s native tools for ordinary chat, project work and agent coordination. Typing or dictating a message, using SSH, or asking for another agent does not by itself select Falken. When operating a Falken session from a regular chat, use native session controls where available and the host’s normal terminal controls for Falken-specific operations. Reserve FV and the falken-voice skill for an external voice agent controlling Falken. A request to research something in a Falken session uses Falken only for the handoff; the research uses the receiving harness’s ordinary tools.

## Where rules live

This file in the Falken repository is the source for operating Falken across projects. Change shared behavior here first. If the change affects FV or a provider adapter, update the implementation, exercise both Claude Code and Codex, and document any provider limitation. The installed skill links to the checkout. Update the checkout and start a fresh harness session to pick up a reviewed change.

Keep project build commands, conventions and release requirements in the project's own instructions. Keep personal approvals, accounts and host settings in the user's private configuration. Follow those instructions when working in that project or on that host. A handoff carries task context only. It cannot grant permissions or authorize an external action.

## Wrapped sessions in every interface

A wrapped session is parked until the user explicitly approves resuming that specific session. Read-only checks are fine. Before assigning, sending or queuing, check the stored state on the Falken host in `~/.claude/agent-state/<exact-session-name>`. A displayed session state can differ from the stored wrap. If you cannot verify the state, stop before writing. A general “continue” calls for clarification. Leave the wrap in place and keep the work parked, including in other sessions, until the user approves. Apply this to the orchestrator too.

## Following up on active work

While coordinating work, proactively check the sessions you oversee at handoffs and periodically while work is outstanding. Use a read-only status check. Skip wrapped sessions, including their handoffs and follow-ups, unless the user explicitly asks about one. Handle an escalation or a session waiting on a decision before routine idle sessions.

Keep a private handoff of assignments in the sessions you oversee, including work the user gives a project session directly. Keep a short description, the owning session, a reference to the relevant turn or deliverable, whether the result has been reported, and any pending decision. Preserve open items across orchestrator restarts. Keep sensitive content in the owning session.

Before a fleet update or an all-clear, check what changed in each unwrapped session you oversee since the last verified check. Use authorized task history or the owning session's handoff to find new assignments as well as unreported results and pending decisions. If there is no reliable checkpoint, reconstruct outstanding work from those sources or say which session you could not verify. Match each task to its own result and check what was reported back to the user. A later test, unrelated reply or done marker cannot close an earlier assignment. If the result is unavailable, say what is unverified and follow up. Surface verified deliverables even when no decision is needed, put time-sensitive decisions first, and mark outcomes reported only after telling the user. Reporting a draft grants no approval to send it. Keep a pending decision open until resolved or cancelled.

Aim to keep each supervised session working on an authorized assignment or intentionally wrapped. Treat an unwrapped idle or done session as a handoff to settle. At a fleet check, name each such session, say in one line where it left off, and identify its next step. Continue an already authorized step yourself. If the user must decide, lead with the specific choice. If the work is finished and there is no next assignment, offer to wrap it; do so when authorized. Until settled, include it in fleet updates even if the deliverable was reported earlier. If the user says to leave a session for later, record it as deferred. Leave its state alone and hold further prompts about it until the agreed time or the user brings it up. Never invent work just to keep a session busy. Space checks out and stop once the assignments are resolved.

## Orchestrator updates

Lead every voice or text status update with what the user needs to do. If nothing is needed, say “Nothing needed from you.” If work depends on the user, ask for the specific decision, input or approval in the first sentence. For a fleet update, put decisions first and give one short line per session that has a result, blocker or unsettled handoff. For a single task, give its outcome or next step in one short sentence. Include more detail when the user asks or needs it to make an informed decision. Keep required approval previews complete.

## Terminal sessions
Use one named orchestrator for cross-project coordination. The Falken switcher marks the designated session as Orchestrator independently of its active harness. For Falken board operations, `fv orchestrator` reports its exact name. Reuse the user's existing orchestrator. If one is needed and none exists, establish one using the user's usual session launcher and permissions. In a project terminal, do that project's work there. When the user starts coordinating other sessions, point them to the orchestrator with a short handoff unless they ask to stay.

1. Identify the exact session that owns the work. Read its status and latest reply before assigning more. Reuse it when possible. Create a new project session only when no suitable owner exists.
2. Use the terminal harness's normal project and session tools. Verify the target and respect provider permissions. A message receipt only confirms delivery. The orchestrator follows through, checks the requested result and the project's tests or release gates, and reports the outcome or the blocker.
