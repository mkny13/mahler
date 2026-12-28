# Early design history

## What existed at design time, and the gap

This section is the 2026-09-12 starting point, kept as history. The legacy tools in the
table are retired (D2); the system as built is in [ARCHITECTURE.md](../ARCHITECTURE.md).

| Thing | Where | Role today | Fate under Mahler |
|---|---|---|---|
| `thread` | `~/ai-tools/thread.py` | Legacy anomaly scanner (dead sessions, stray branches, WIP) | **Retired with `ai-tools`.** A future Mahler-native sensor may preserve its useful scan behaviour, but the legacy scanner must not watch Mahler refs or worktrees (D2) |
| `dispatch` | `~/ai-tools/dispatch.py`, launchd `com.mike.dispatch` | Legacy anomaly-driven agent launcher; claim/cooldown store, caps | **Retired 2026-09-16.** The owner unloaded its launchd timer; Mahler is the sole autonomous dispatcher |
| ThreadBar | `~/ai-tools/ThreadBar` | Legacy menu-bar view of thread/dispatch | **Retired 2026-09-16.** It will not be repointed at Mahler |
| Cline Kanban | `kanban`, `127.0.0.1:3484` | Per-card worktrees for phish-in-app, groundwork | **Retired.** A second board recreates the lost-threads problem |
| TASKS.md | each repo | Session continuity *and* (accidentally) backlog | **Session continuity only**, as its own header says in phish-in-app |
| ROADMAP.md | some repos | Vision + "suggested build order" | Vision stays; build order becomes issue priority |
| UAT.md + `uat-server.py` | phish-in-app | Manual-verification checklist | **Historical manual-UAT prototype**, superseded by D10 |
| In-app Feedback buttons | phish-in-app (Android, macOS) | Prefilled GitHub-issue URL | Kept; later posts to Mahler with the GitHub URL as fallback |
| `ci-wait.sh`, `cut-beta.sh` | phish-in-app/scripts | CI wait + log tail; beta release | Generalised into the verify/release contract (D11) |
| Claude Remote Control | launchd `com.mike.claude-remote-control` | Phone → Claude sessions on the Mac mini | Kept. It's how phone chats reach Mahler's MCP tools |
| Backblaze | whole Mac + `/Volumes/ExtSSD160` | Continuous offsite backup | Kept; Mahler adds app-data backups on top (D12) |

**The gap** (from [BACKLOG.md](../BACKLOG.md)): thread's flags are designed to leave healthy,
tracked, in-progress work alone. So dispatch can never pick up ordinary planned work. There's no
fast staleness signal, and no ownership model for "a human might start this any second."
Beyond that gap, the backlog is spread across five places and three platforms, and nothing
knows which platform has quota left.

## D2 retirement

On 2026-09-16 the owner unloaded `com.mike.dispatch`; `dispatch.py`, `thread.py`,
ThreadBar, and their `ai-tools` state were retired rather than operated beside Mahler.
Cline Kanban was retired for the same one-queue reason.

## D3 comparison

| Candidate | Verdict | Why |
|---|---|---|
| **Gas City** (v1.x, open-source SDK built from Gas Town) | **Borrow patterns, don't adopt** | Built for hundreds of concurrent agents on API budgets. It needs tmux, Go, Dolt and Beads, and it has many overlapping concepts. Its cost profile is the opposite of quota-rationed free and Pro tiers, and you couldn't debug it. Patterns taken: persistent work / disposable sessions; "work on your hook means you run it"; handoff notes a successor reads; reusable per-role templates ("formulas" → Mahler **recipes**); a watchdog that un-sticks workers. Re-evaluated at the post-POC checkpoint |
| **Beads** (`bd`) | Don't adopt | Agent-first issue graph, but no phone UI or attachments, and v1 wants Dolt. GitHub Issues won on phone access and screenshots (your choice) |
| **Cline Kanban** | Retire | Good worktree-per-card runner, but no quota awareness, no Antigravity, board-local JSON state, not phone-first. Keeping it means two boards |
| vibe-kanban, Conductor, claude-squad | Don't adopt | Same category as Cline Kanban; same objections |
| **claude-code-action** (GitHub Action) | Later option | Runs Claude on issues in GitHub's cloud. It uses the same Pro quota and can't reach the Mac mini's Xcode, emulator or local files. Borrowed idea: commands in issue comments (`/mahler go`, D10) |
| Claude cloud sessions / routines | Later option (Phase 8) | Extra workers for GitHub-hosted repos, but they share Pro quota; picked up by the presence sensor (D6) meanwhile |
| **GitHub** Issues, PRs, Actions, Releases, mobile app | **Adopt** | Item store, CI, artifact hosting, phone surface |
| **Tailscale** (`tailscale serve`) | **Adopt** | Private HTTPS to the Mac mini from the Pixel and the MacBook; nothing exposed to the internet |
| **ntfy** | **Adopt** | Free push to Android with no account (your choice) |
| **Claude Code** hooks, statusline `rate_limits`, Remote Control, headless `-p` | **Adopt** | Lease participation, usage sensing, phone chats, headless runs |
| **agy** (Antigravity CLI), **cline** CLI | **Adopt** | Headless runners for the two free platforms |
| Playwright, git worktrees, Backblaze, `gh` | **Adopt** | Verification, isolation, offsite backup, GitHub plumbing |
