# Mahler — Design

Status: design agreed 2026-09-12; implementation is shipped in this repository.
Live installation and enablement are not established by this record. This is the
decision record, so older sections sometimes describe a target that later decisions
amend. [ARCHITECTURE.md](ARCHITECTURE.md) maps the system as shipped, shipped status lives
in [ROADMAP.md](ROADMAP.md), and setup/operation lives in [README.md](README.md).
When a decision changes, put status lines immediately below its heading, newest first:
`**Status:** Amended by D<m> (YYYY-MM-DD): <one sentence>.` Use `Superseded by D<m>`
for a whole replacement, `Retired (YYYY-MM-DD)` when nothing replaces it, or
`Amended (YYYY-MM-DD, mahler#<issue>)` for a dated decision without a D number.
The newer decision names the earlier one it changes; both edits belong in the same PR.
Delete replaced text or place it in one `#### History` subsection at the end of its decision.
Gustav Mahler was a conductor. This tool conducts: it decides who plays which part, and when.

---

The decision headings retain their historical IDs through D52 and continue below. Allocated numbers
D32, D37, D38, D42, D48 and D49 have no checked-in decision heading; this record
does not invent decisions to fill those gaps. Machine observations retain their
original dates and are not current configuration attestations.

## The one-page version

You describe what you want: goals, bugs you hit, features you'd like. You do it from any
chat (Claude, Cline, Antigravity, the Claude app on your phone), from Mahler's console, or by
tapping "this doesn't work" inside the app you're testing. Every one of those becomes a
**GitHub issue** in that app's repo. Issues are the single backlog, and nothing important
lives anywhere else.

Mahler runs on an always-on Mac. It watches those issues. A planning agent sorts each
new one: it writes down what "done" means, sizes it, and splits it if it's big. Once an item
is sorted, Mahler hands it to whichever configured platform has capacity. The agent works on
its own branch and worktree, implements the change, verifies it, and commits locally. The
deterministic conductor snapshots and pushes the branch, opens the PR, watches CI,
confirms the merge, and records remaining coverage (D18).

If a platform runs low on quota mid-task, the agent saves its work and leaves a handoff note on
the issue, and the next platform picks up exactly where it stopped. If *you* start working on
the same item in a chat, your session wins: the agent steps aside and hands you its work.

Confirmed shipments complete on automated evidence or after 14 days with no defect
reported. The console's What changed view shows recent work and offers optional
“This is broken” reporting; a failure becomes fix work. No owner verdict is required.
The console can also request a CI-gated revert PR. Platform rollback and the full
pre-migration backup guarantees below remain planned rather than universally enforced.

The rest of this document is the reasoning behind each of those sentences, written for the
agents that will build it.

---

## Principles

1. **One backlog, many workers.** Every platform reads and writes the same queue. Lost
   threads come from state living inside a platform. So no state lives inside a platform.
2. **Every exit is a handoff.** Finishing, crashing, hitting quota and being pre-empted all go
   through the same path: checkpoint to a pushed branch, write a handoff note, release the
   lease. There is no special "abnormal exit" code to get wrong.
3. **You pre-empt robots.** An interactive session always wins a conflict with an autonomous run.
4. **Safety through isolation, reversibility and backups, not approval gates.** (Standing
   preference: gates are friction. Work pauses only for decisions only you can make.)
5. **Agents must see the results of their own changes.** A change isn't done because an agent
   says so. It's done when automated evidence or a 14-day quiet period supports completion (D10).
6. **Borrow the commodity, build the glue.** Build only what nobody else provides: quota-aware
   routing across subscription and free-tier CLIs, the lease model, and fix-on-failure.
7. **Deterministic control plane.** Mahler's scheduler never calls an LLM. LLMs run only inside
   runs. This keeps the core free, fast and debuggable, the same principle `thread` had.

---

## What existed at design time, and the gap

This section is the 2026-09-12 starting point, kept as history. The legacy tools in the
table are retired (D2); the system as built is in [ARCHITECTURE.md](ARCHITECTURE.md).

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

**The gap** (from [BACKLOG.md](BACKLOG.md)): thread's flags are designed to leave healthy,
tracked, in-progress work alone. So dispatch can never pick up ordinary planned work. There's no
fast staleness signal, and no ownership model for "a human might start this any second."
Beyond that gap, the backlog is spread across five places and three platforms, and nothing
knows which platform has quota left.

---

## Architecture

```
 You — Mac or phone, optionally over Tailscale
   chats/CLIs: Claude · Antigravity · Cline · Copilot · Codex · Kilo
   Mahler console (web) · ntfy pings · GitHub
        │                         ▲
        ▼                         │
┌──────────────────────────── Mac mini ─────────────────────────────┐
│  launchd tick (60s) + optional console service                    │
│   ├─ GitHub sync ◀───────────▶ GitHub: Issues · PRs · Actions ·   │
│   │                             Releases  (item content lives here)│
│   ├─ ledger (SQLite): leases · runs · usage · builds · events     │
│   ├─ scheduler + router (quota-aware, deterministic)              │
│   ├─ watchdog: heartbeats · yield · reap · snapshot               │
│   ├─ sensor: session presence                                     │
│   ├─ console (HTML/JSON) · local stdio MCP                        │
│   └─ jobs: backups · notifications · usage probes                 │
│            │ launches, supervises                                 │
│            ▼                                                      │
│   runner ─▶ configured agent CLI (one worktree per run)           │
└───────────────────────────────────────────────────────────────────┘
```

Item **content** (what to do, discussion, screenshots, handoff notes) lives in GitHub.
Execution **state** (who holds what right now, runs, quota, builds) lives in Mahler's ledger.
Neither duplicates the other's truth. Mahler-authored state labels are a display; deliberate
human edits to a state label are accepted as instructions, and `platform:*` labels are the
durable store for explicit pins.

---

## Decisions

### D1 — Scope: one system, top to bottom

Mahler covers intake → planning → routing → execution → verification → release → automated evidence / quiet completion →
rollback → backups, for every project you opt in. Some of this goes beyond "orchestration." It's
included because each missing piece is a place where a thread gets lost, or where an agent
can't see its own results.

### D2 — Retire dispatch; absorb thread's behaviour, not its runtime

- **dispatch is replaced, not wrapped.** Its load-bearing ideas carry over directly:
  - per-project opt-in,
  - the claim store as the safety mechanism (now leases, D6),
  - concurrency caps,
  - exponential backoff with an attempt cap,
  - an exclusive tick lock,
  - launchd needing an explicit `PATH`,
  - `bypassPermissions` plus a denylist for Claude.

  Wrapping it would mean two claim stores keyed differently (flag fingerprint vs item), which is
  exactly the duplication BACKLOG warned about.
- **The useful behaviour of `thread` becomes a Mahler-native, read-only sensor.** When that
  sensor is built, every actionable flag becomes an issue labelled `type:anomaly`, with one
  open issue per fingerprint. Anomalies then flow through the same queue, leases and routing
  as planned work: one queue, one lock system. Preserve the proven calibration where it still
  applies (the squash-merge `git cherry` check, default-branch exclusion, and
  `died_mid_task` requiring TASKS.md), but do not import or run the legacy `ai-tools` scanner.
- **Mahler is the sole autonomous dispatch authority for a managed project.** No external
  scheduler, scanner, menu-bar helper, or agent launcher may treat `origin/mahler/*` as an
  anomaly, inspect a configured Mahler worktree root (including `.mahler-worktrees`) as an
  ordinary checkout, or launch remediation against either. A read-only repository health
  tool must ignore those refs and paths and must never trigger an agent. This is a safety
  invariant, not a scanner calibration preference: a second dispatcher has a separate claim
  store and can spend quota or rewrite work without Mahler's lease fence.
- **Legacy cutover is complete.** On 2026-09-16 the owner unloaded
  `com.mike.dispatch`; `dispatch.py`, `thread.py`, ThreadBar, and their `ai-tools` state are
  retired rather than operated beside Mahler. Cline Kanban is retired for the same one-queue
  reason. Any future onboarding confirms that no external dispatcher targets the project;
  it does not add the project to `dispatch.toml` temporarily.

### D3 — Borrow vs build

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

What Mahler builds: the ledger and lease protocol, the quota-aware router, runners, the
handoff protocol, the console, the MCP server, the shipment-evidence contract, and backup orchestration.
All of it is glue between adopted parts.

### D4 — GitHub Issues are the backlog
**Status:** Amended (2026-12-24, mahler#2363): An issue closed as not planned or duplicate does not satisfy a dependency.
**Status:** Amended by D39 (2026-10-06): A read-only, redacted secret-candidate check is permitted.

- **One issue = one work item**, in the repo it concerns. Goals are parent issues with
  sub-issues (GitHub sub-issues). Dependencies are written as a `Depends on: #12` line in the
  body, which Mahler parses (including blockquotes). Bare `#12` means the same project;
  `owner/repo#12` names that exact repository. `repo#12` is shorthand only when exactly
  one enabled project has that repository basename. Qualified references retain their
  repository in the existing JSON dependency list and hold diagnostics. Builds wait until
  every target is merged — `shipped` or `done` — in the local ledger. An issue closed as not
  planned or duplicate without a merged PR is also `done`, with the reason kept beside it, but
  satisfies no dependency: its dependents stay held with that reason shown, and one ping names
  them all. Reopening it takes it out of `done`; they stay held until it finishes. A PR it
  leaves open is reported once. While anything waits, sync reads the close again every 30
  minutes, so merging that PR by hand or correcting the reason releases them. A wait that only
  a run reported is in no issue text, so the owner's `/mahler go` on the dependent drops it. A
  repo-wide CI hold on such an issue is treated like one on a parked blocker.
  Unknown, disabled, unmanaged or ambiguous
  repositories remain blocked; the scheduler never falls back to a local issue number or
  queries GitHub to resolve them. Sync drops references to the item itself or its known
  parent/ancestors, logging each correction once: a parent cannot finish until its children
  finish (D21). GitHub's native "blocked by" relationships feed the same dependency list;
  body and native references are deduplicated. Ancestry walks are cycle-safe and capped at
  100 hops; unproven dependencies remain enforced.
- **Labels** (created at onboarding):
  - `type:` `bug` · `feature` · `chore` · `goal` · `uat` · `anomaly`
  - `p1` · `p2` · `p3` (default p2; reported shipment failures default to p1)
  - `size:` `s` · `m` · `l`
  - `mahler:` `<state>` (a single display label mirroring the ledger)
  - optional `area:<name>` (serialises items that touch the same area, D6)
  - optional `platform:<name>` (you pinned it to a platform)
- **Body template** (the sorting step writes this and keeps your original words quoted at the
  top): *Problem/goal · Done when (acceptance checks) · Needs a human to check (remaining coverage, not a shipment gate) · Context · Out of scope.*
- **Project goals and vision** stay in-repo (`ROADMAP.md` top section, or `PROJECT.md`) so every
  run reads them. The "suggested build order" is migrated into issue priority.
- **Scope**: a project joins Mahler only when it has a GitHub repo and an enabled entry in the
  operator's `~/.mahler/config.toml`; repository visibility is the operator's choice. GitHub
  provides the issue backlog and an off-machine copy of the code, but private visibility is not
  an onboarding invariant — several enabled personal projects are public. A public managed repo
  is allowed only while credentials, tokens and private personal data are absent from its tracked
  files and Git history; secret values live outside the repo (Keychain, untracked `.env`, or the
  hosting service's secret store). Intentionally public client configuration, such as a frontend
  app key, is not a credential. D39 permits a read-only candidate scan; Mahler changes no repository's
  visibility. Non-git folders
  (`Fantasy Sports`, `MTG`, …) get `git init` plus a repo when onboarded, not before.
  `olympic_hockey` now has a public GitHub repo but remains out of scope because it is not in the
  live config; the separately enabled `hockey` project is `mkny13/hockey-draft-copilot`.
  `mcp-phish` (read-only upstream) is permanently excluded, as in dispatch.
- **Migration**: onboarding converts open TASKS.md Now/Next items, ROADMAP build-order
  entries, open UAT `[!]` items and Cline Kanban cards into issues. Then it writes a
  "Backlog moved to GitHub Issues" note into TASKS.md and CLAUDE.md.

### D5 — Mahler's own state
**Status:** Amended (2026-11-27, mahler#1781): The shipped schema and state inventory are in ARCHITECTURE.md.

The shipped schema is in `mahler/ledger.py` and
[ARCHITECTURE.md](ARCHITECTURE.md#persistent-state).

- SQLite in WAL mode at `~/.mahler/mahler.db`, on the Mac mini's **internal** disk. If the
  external SSD unmounts, Mahler notices, pauses those projects, and can still tell you why.
- **GitHub sync is polling, not webhooks**, so nothing is exposed publicly. Mahler polls every
  60s with conditional requests (ETags); unchanged responses don't count against the rate
  limit. Your comments, label changes and closes are picked up within a minute.
- The ledger holds leases, run history, discussion sessions, evidence, credit reservations
  and scheduling records. Items, handoffs and code are in GitHub; the DB is backed up nightly (D12).

### D6 — Ownership and locking (the core decision)
**Status:** Amended (2026-12-23, mahler#2366): a heartbeat no longer revives an expired lease; only the conductor resumes one, with the same epoch, while its slot is still free, and a renewal that starts taking a slot checks capacity.
**Status:** Amended (2026-12-22, mahler#2322): ending a claim without shipping resumes the state the item was claimed from instead of `ready`, and finished work can't be claimed.

This is the problem thread and dispatch never had: anomalies are unclaimed by definition,
but queued work can be claimed by anyone at any moment.

**The simplifying fact:** you don't edit code by hand. "A human starts on an item" always means
*an interactive agent session* starts on it. Sessions can be instrumented, told the rules and
given tools. So the model has three layers: cooperative leases for sessions that participate,
presence detection for those that don't, and isolation so that when both fail, the cost is
wasted tokens rather than damaged work.

#### Layer 1 — Leases (cooperative, authoritative)

- **Mahler's ledger is the only lock authority.** Every claim goes through `mahlerd`, whether it
  comes from MCP, the CLI or HTTP. A claim is an atomic compare-and-set in SQLite:
  `UPDATE leases … WHERE item=? AND (holder IS NULL OR expires_at < now)`.
  This is the property nothing else here can give: GitHub assignees and labels have no
  compare-and-set and are eventually consistent; a lock file committed to git needs a push
  round-trip and races across clones; `flock` dies with its process, while leases must outlive
  processes to support handoffs.
- **Lease record:** `item`, `holder_id`, `holder_kind` (`auto` | `interactive` | `primary`),
  `platform`, `worktree`, `branch`, `epoch`, `acquired_at`, `heartbeat_at`, `expires_at`, `state`
  (`held` | `yielding`).
- **Epochs are fencing tokens.** Every grant increments the item's epoch. Before any
  outward-facing step, Mahler-managed worktrees check that the epoch is still current: via a git
  `pre-push` hook, and via a Claude `PreToolUse` hook on `gh pr create|merge`. So a "zombie" run
  that was presumed dead but is still going can't push over its successor.
- **Heartbeats:**
  - **Autonomous runs:** the runner wrapper heartbeats every 60s while the child process lives.
    A separate progress watchdog treats 20 minutes without a tool call or commit as hung.
    Lease TTL is 10 minutes.
  - **Interactive Claude sessions:** heartbeat from hooks (`UserPromptSubmit`, `PostToolUse`).
    TTL is 30 minutes of inactivity; you're allowed to think.
  - **Cline and Antigravity interactive sessions:** heartbeat through the MCP `heartbeat` tool,
    which their rules files tell them to call. Where no heartbeat arrives, the presence
    sensor (layer 2) stands in.
- **GitHub mirror:** on grant, the `mahler:working` label plus a short comment ("Antigravity
  started, branch `mahler/12-dark-mode`"). Mahler distinguishes its own last mirror from a
  deliberate human label edit; the latter is an instruction (D4).

**Interactive `holder_id`s are per-session, not a shared `"you"` (mahler#33, 2026-09-13).**
Two interactive Claude Code sessions sharing `~/Mahler` at once both claimed under the literal
string `interactive:you` — indistinguishable in the ledger, so nothing showed that a second
session was even active until one nearly discarded the other's uncommitted work with a `git
reset` (mahler#27). `mahler claim/heartbeat/release`'s `--as` now defaults to the first 8
characters of `$CLAUDE_CODE_SESSION_ID` (falling back to `"you"` outside a Claude Code session)
instead of a hardcoded default, so concurrent sessions show up as distinct holders — no ledger
migration needed, `holder` is a free-text label and old leases keep whatever they were claimed
under. `mahler claim` and the `SessionStart` hook now also print a note when another session
already holds a live `interactive:*` lease in the same project, pointing at CLAUDE.md's worktree
rule (added alongside D19, mahler#27) rather than the shared primary checkout.

#### Layer 2 — Presence (non-cooperative, advisory)

Some sessions won't claim: a forgotten instruction, a platform without hooks, a Claude cloud
session. The sensor infers their activity from the traces sessions leave:

- Claude Code transcripts (`~/.claude/projects/<path>/*.jsonl`: mtime and recorded cwd)
- Cline task history mtimes and cwd
- Antigravity's conversation store (location confirmed in a Phase 0 spike)
- dirty-file mtimes in the primary checkout and in any worktree Mahler didn't create
- branches, commits or PRs that mention `#N` or were pushed from outside Mahler

Two rules use this:

- **Attributable activity** (a non-Mahler branch or PR references `#12`) becomes an implicit
  `interactive` lease on #12. If an autonomous run holds #12, the pre-emption rule applies.
- **Unattributable activity** (files changing in a project, but no idea which item) puts the
  project on a **hot hold**: no *new* autonomous starts there until 20 minutes after the
  activity stops. Running work continues. The shipped sensor is conservative: any recent
  Claude edit in the project holds, claimed or not; unknown transcripts use mtime. (The earlier intent that
  instrumented but unclaimed sessions don't trigger a hold is not implemented.) The nudges
  below still apply:
  - `SessionStart` injects "these items are currently held by autonomous runs: … If you work on
    a backlog item, claim it (`mahler_claim`)."
  - The first `Edit`/`Write` in an unclaimed session injects a one-line reminder to claim if the
    work relates to an item.

  **End session (mahler#933).** The console's End session lifts the hold for the sessions
  that existed at the click: the action snapshots their transcript files. Those sessions keep
  writing while they watch a run without re-arming the hold; each session's exemption is
  tracked separately and retires once that session has been quiet for the hold window (a
  tick observes it and drops it from the marker), however busy the others are; if it
  resumes later it holds again. A transcript that was not in the snapshot (a new
  session) always counts, so a new session B holds even while A is exempt. It never overrides
  authoritative leases. Build ordering is unchanged: priority, role, project preference, then
  oldest `state_changed_at`; a pin constrains routing, not priority
  (`test_equal_priority_builds_start_oldest_state_changed_first`). The historical #930 skip is
  not claimed to be reproduced.

**Presence-lite write signal (mahler#453).** Claude transcript mtime alone no longer
holds a project: ops/triage chats can read files, query the ledger and file issues
without blocking builds. The sensor streams each matching JSONL transcript and
uses the latest timestamp of an `Edit`, `Write`, `MultiEdit`, `NotebookEdit`, or
Bash `git commit`/`git push` invocation. Streaming the full file avoids losing a
recent edit behind a long read-only tail. This is a conservative tool-intent
signal, not proof that a write succeeded; arbitrary shell scripts and external
tools that mutate files are not classified as edits. Empty, malformed, unreadable
or unknown transcript formats (including edits without usable timestamps) fall
back to file mtime. The same signal drives build holds, presence-based lease
renewal and burst suppression. The console names the recorded session cwd and
last edit age, or labels the fallback as activity from an unreadable transcript.
The configured hold window still applies; read-only messages never extend it.

#### Layer 3 — Isolation and optimistic merge (collisions are cheap)

- Autonomous runs **never** touch the primary checkout. Each run gets its own worktree on
  branch `mahler/<issue>-<slug>`. Interactive sessions are encouraged into worktrees too; Remote
  Control already uses `--spawn=worktree`.
- So the worst collision is **two branches addressing one issue**. Nothing is corrupted.
  The first PR to merge wins and closes the issue. The other holder's next heartbeat returns
  `item_closed`: it stops, and its branch is kept as `mahler/abandoned/<issue>-<run>` for
  14 days. The cost is bounded by how often runs check the lease: a few minutes of tokens.
- **Parallel items in one project** start on current base and gate new builds until they merge
  (D19), so they rarely collide; when one does, the conductor sends it back for a rebuild. Items
  sharing an `area:` label aren't run concurrently — `tick.schedule()` gates `build`/`fix`
  starts on area collision against both running and in-flight (`verifying`) items
  (mahler#197). Per-project `max_parallel` defaults to 2.
- **Planned-file collision is mechanical, not label-based** (mahler#210). `area:` adoption was
  0%: the sort recipe's instruction to hand-label overlap had no procedure behind it — nothing
  told the sort agent to look at *other* open issues at all. Rather than ask an LLM to predict a
  collision in advance, `sync()` parses each issue's `## Plan` → `Files:` list into the item's
  `files` column on every tick (`gh.files_of`), and `tick.schedule()` blocks a `build`/`fix`
  start whenever its planned files intersect `busy_files` — seeded from running and `verifying`
  items exactly like `busy_areas`. `area:` labels stay as a manual override for overlap the file
  list can't see (two issues touching the same runtime behavior through different files), not
  the primary mechanism.
- **Shared counters** (like phish-in-app's `Dnnn` decision IDs, which collided in D208) are
  handed out by Mahler: `mahler next-id <project> D` is atomic. That removes a whole category of
  merge-time collision git can't detect.

#### Pre-emption: you win

When an interactive session claims an item an autonomous run holds:

1. Mahler grants the interactive claim **immediately**, and marks the auto lease `yielding`.
2. The auto run is told to yield at its next hook or heartbeat check. It gets 2 minutes to
   commit locally and report its handoff. The conductor snapshots, pushes and posts the
   durable note (D18); after the grace period the runner stops the agent.
3. Your session is told: "Antigravity was on this for 14 minutes. Its work is on
   `mahler/12-dark-mode` (3 commits); handoff note is on the issue. Continue from that branch."
   By default it does.
4. Two interactive claims on one item: the second is told who holds it and when they were last
   active, and may take it over explicitly (it's all you). The first learns this at its next
   hook.
5. Two autonomous runs never contend. The scheduler's compare-and-set makes double assignment
   impossible.

#### Work in the primary checkout (what thread/dispatch saw)

TASKS.md `## Now` items that reference `#N` are treated as a `primary` lease on #N, held by
the primary checkout. It stays alive while that checkout shows activity. After **24 hours** of
nothing, the lease expires. Mahler then snapshots the dirty tree **without touching it**: it
builds a commit from a temporary index (`GIT_INDEX_FILE=… git add -A`, `write-tree`,
`commit-tree`) and pushes it to `mahler/snapshot/<issue>-<date>`. The item resumes the state it
was claimed from (see "Claims and resuming" below), with the snapshot branch as its starting point. Your working tree, index and stash are never
modified. This is how the phish-in-app case from BACKLOG gets picked up: two open Now items with
matching dirty files, untouched.

#### Item state machine

```
inbox ─sort─▶ ready ─claim─▶ working ─PR─▶ verifying ─merge─▶ shipped ─evidence/14 days quiet─▶ done
  │             ▲  ▲            │                                  │
  │             │  └─handoff────┤ (quota · pre-empted · hung ·     │
  │             │               │  crashed · partial)              │
  ▼             │               ▼                                  ▼
needs-you ──────┘            failed (attempts ≥3 → needs-you)   reopened → ready (p1)
parked (you said "not now")
```

**Claims and resuming (mahler#2322).** An interactive claim moves an item to `working` from
whatever state it was in and remembers that state. When the claim ends without shipping
(`mahler release`, the MCP `release` tool, interactive lease expiry, orphan recovery), the
item returns to it: `inbox` is still unsorted, `parked`, `needs-you`, `waiting` and `failed`
keep their hold, question and attempts, and `verifying` keeps its open PR. The state's
original timestamp comes back too, so wait records bound to it still apply. Re-claiming or
`--steal` while `working` keeps the remembered state. Any move out of `working` (ship, issue
close, an owner command, an autonomous path) forgets it, so that newer decision wins. With
nothing remembered (a displaced autonomous run), the item resumes as `verifying` if it has a
PR, otherwise `ready` if it was sorted, otherwise `inbox`. An expired autonomous lease still
returns to `ready`. Claims on `shipped` or `done` items are refused and change nothing: file a
follow-up issue.

On GitHub, `shipped` and `done` are closed issues. Everything else is open, with a
`mahler:<state>` label. Confirmed merges retain `mahler:shipped` on the closed
issue, replacing `mahler:verifying`. Shipped items release leases and capacity,
and satisfy `Depends on:` targets — merged code is enough to build on; post-merge
evidence does not gate the next build (mahler#683). Parent completion accepts
closed children with confirmed merged PRs, including `shipped`, when the parent
has a nonempty, fully checked Done-when checklist (mahler#897). Relationships
combine ledger links, unquoted `Part of #N`, native sub-issues and leading issue
references in numbered/bulleted Plan Steps or named Children/Sub-issues lists.
Unknown relationships, missing merge evidence and unchecked criteria never
prove completion; terminal blockers receive deduplicated explanations and pings.
Nested trackers use recorded parent-completion evidence; cycles remain waiting.
Completion comments and local state reconcile safely after partial failures.
Free-text criteria get one verification item per parent (mahler#975). Its identity is the
parent number — the `parent-verify:N:` marker, or for sorted-and-stripped bodies the
`pass:verify` label plus the exact title `Verify remaining completion criteria for #N` —
never the blocker fingerprint. An open item is reused (lowest number if several; none are
closed automatically) and only its delimited `verify-blockers` section is rewritten. If every
item is closed and the criteria remain, exactly one linked follow-up is filed per blocker
fingerprint; if that also closes unresolved, one diagnostic comment and ping replace
further attempts. Lookups use the exhaustive inventory, so failures never authorize creates.
Release snapshots,
historical-table (`uat`) shipment entries and shipped events are recorded at merge time. Startup preserves both
shipped rows and historical done rows. Only accepted D10 evidence promotes a
shipment to done and removes its lifecycle label. Parent closure does not change
that child evidence clock. D10 accepts
automated evidence or exactly 14 days without adverse evidence. An early automated
completion reopens to ready/p1 on adverse evidence inside that window; optional
failure reports create linked fix work. Historical storage is retained.

### D7 — Staleness: activity clocks, not a calendar

Staleness uses four clocks, all configurable per project:

| Clock | Default | Answers |
|---|---|---|
| **Settle delay** | 10 min after sorting | "Did you just log this because you're about to do it yourself?" Items created from a chat can be claimed on the spot (`mahler_add_item(…, claim=true)`); otherwise they wait this long before autonomous pickup |
| **Autonomous lease TTL** | 10 min without heartbeat; 20 min without progress | "Did the agent die or hang?" Leads to a handoff |
| **Interactive lease TTL** | 30 min without activity | "Did you walk away?" The item becomes `ready` from the session's branch |
| **Primary-checkout orphan** | 24 h without activity | "Was this Now item abandoned?" Leads to a non-destructive snapshot, then `ready` |

With explicit leases, "nobody's picked this up in an hour" stops being a judgement. An unleased
`ready` item is simply available.

### D8 — Platforms, quota sensing and routing
**Status:** Amended (2026-12-23, mahler#2347): The scheduled Claude and Kiro reads alert when the reply changes shape.
**Status:** Amended (2026-12-04, mahler#1927): Eligible API credits go before Claude subscriptions.
**Status:** Amended by D33 (2026-09-23): Measured routing can change the fixed build order.

| Platform | Headless runner | Usage signal (verified 2026-09-12) | Role |
|---|---|---|---|
| **Claude Code** (Pro) | `claude -p --output-format stream-json --verbose --permission-mode bypassPermissions` (+ denylist) | Every headless run emits a `rate_limit_event` with `unifiedWindows.five_hour` / `seven_day.utilization`. When no run is live, a lean probe gives the same reading for ~700 tokens (`--model haiku --tools "" --strict-mcp-config --setting-sources ""`). Not `--bare`: it skips OAuth. `claude --help` verified effort levels on 2026-09-25; the new Opus/Sonnet candidate availability remains unverified on the personal login. | **Planner** (sorting, specs, splitting, hard-bug diagnosis) always. **Builder** only after the free tiers are spent, and under the reserve |
| **Antigravity: Claude/GPT pool** (free) | `agy -p … --add-dir <worktree> --model claude-opus-4-6-thinking --dangerously-skip-permissions --output-format stream-json` | `agy -p /usage --output-format json`, which costs nothing and reports `remaining_fraction` + `reset_time` per pool and window | **First-choice builder**. Verified 2026-09-12 (Antigravity test results, below). |
| **Antigravity: Gemini pool** (free) | same, `--model gemini-4-hydrogen-medium` (`agy-gemini`) | same probe, separate pool | Fast triage and builder (`agy-gemini`, tier 2); escalation sibling (`agy-gemini-pro`, tier 3). `gemini-3.1-pro-high` left the `agy models` catalog by 2026-11-23 (mahler#1706); the Gemini 4 Hydrogen, Neon and Orchestrator (Neon) candidates share this pool. Verified 2026-09-12 (Antigravity test results, below); `agy --help` verified `--effort low|medium|high` and the zero-cost `agy models` listing verified Gemini Flash low/medium IDs on 2026-09-25. |
| **Antigravity: retired Argon slot** | Disabled compatibility definition (`agy-argon`), no default model or variants | Retains shared Gemini pool/quota settings for explicit overrides | Removed from shipped routes/groups after the admitted December 1 rejection of Argon medium/high. Orchestrator (Argon)'s canonical ID and price are not assumed. Historical prices remain for accounting. |
| **Cline** (hosted free models) | Retired `cline-free` compatibility definition; disabled and absent from default routes | Historically unmetered, with a daily cap and backoff on rate-limit errors | Retired 2026-12-16: [Cline's announcement](https://cline.bot/announcement) says credits and ClinePass last until 2027-01-15, when the hosted provider is expected to stop. `kind = "cline"` remains for BYO `openai-compatible` Jetstream. On the mini, npm globally installed Cline 3.0.76; npm global packages do not auto-update, so it remains at that version unless manually upgraded. Verified 2026-09-12 (S3); provider rechecked 2026-09-27. |
| **Copilot CLI** (`@github/copilot`, GitHub Education license) | `copilot -p <prompt> -C <worktree> --allow-all-tools --output-format json` | Unlike Cline/Kilo, has a real cap: GitHub bills Copilot in **AI Credits** (mahler#38), Pro/Education include 1500/month. No cheap CLI-level probe, but `gh api /users/<login>/settings/billing/ai_credit/usage` (needs the `user` OAuth scope) reports the month's consumption, so it's routed as a normal **metered** platform with a single `monthly` window instead of 5h/weekly | D33 candidates (mahler#908), incumbent first: personal `[auto, claude-sonnet-5.5]`; opt-in work override `[auto, gpt-6.1-sol, claude-sonnet-5.5]`. Copilot CLI 1.0.84-6 probes on 2026-10-10 accepted Sonnet on personal and work and GPT-6.1 Sol on work; personal GPT was rejected. Without the explicit override, work inherits only auto and Sonnet. The owner applies the live-config overrides after merge (see `config.example.toml`); default routes remain unchanged. Builder, size `s` only, ahead of Kilo — it runs real frontier models (verified: `claude-sonnet-5`), despite the smaller monthly allowance. CLI flags verified end-to-end 2026-09-13 (mahler#25); the AI-credits billing probe verified 2026-09-12 (mahler#38). Escalation sibling **`copilot-high`** (mahler#192): same CLI, same account and monthly AI-credits cap (`quota_group: copilot`, one run slot), model `gpt-5.3-codex` (live-verified 2026-09-14 with the `--model` fast-fail check), tier 3 and gated `min_size: "l"`, so it only enters via D8 rule-4 escalation on size:l items; in the default build route right after `copilot` |
| **Codex CLI** (ChatGPT account) | `codex exec --ephemeral --dangerously-bypass-approvals-and-sandbox --color never --json -C <worktree> <prompt>` | Metered through the zero-token app-server `account/rateLimits/read` API (mahler#276), once per account/quota group every 15 minutes. Default soft/hard lines are 70/90%. Exact 300/10080-minute windows map to 5h/weekly; as an exception (mahler#801), exactly one reported window longer than weekly (for example, 43200m / 30 days) is recognized as the account's quota window and routed using fallback 70% soft and 90% hard thresholds. Other unfamiliar, incomplete, or multi-window shapes remain visible with their actual duration, cannot establish headroom, and fail closed as stale; a stable unsupported shape continuously fresh for 4 hours sends a deduplicated high-priority ntfy alert, cleared on recovery. An explicit account block is hard even with low percentages. D35 permits bounded consumption of provably banked, expiring free resets; purchased or undated resets are never spent. Quota refresh sends a deduplicated high-priority ntfy alert if Codex hits 100% quota or is blocked, cleared on recovery (mahler#349). | Opt-in for plan, sort, or build roles; absent from default routes so Mahler never spends the ChatGPT account implicitly. The personal built-ins are `codex-low` (Luna, tier 1), `codex` (Terra, tier 2), and `codex-high` (Sol, tier 3); all share one quota group and run slot. The unattended flag removes Codex's sandbox, so Mahler relies on the same isolated worktree, lease environment, and fenced git hooks used for every runner. Verified end-to-end 2026-09-13 (mahler#157); GPT-6 Luna/Sol candidates are unverified on the personal login as of 2026-09-25 because this run used the separate work Codex login. Account-specific names are general-to-specific: the GPT1 work login has `work-codex-gpt1-low`, `work-codex-gpt1-medium`, `work-codex-gpt1-high` (Sol, tier 4), and verified `work-codex-gpt1-astra` (GPT-6 Astra, tier 5); the Makastel login has the corresponding low/medium/high slots. Each account's slots share only that login's quota group, and all remain opt-in per project. |
| **Kilo** (`@kilocode/cli`, kilo.ai account, model `kilo/kilo-auto/free`) | `kilo run <prompt> --dir <worktree> --auto --format json -m kilo/kilo-auto/free` | None: usage is per-account credits with no cheap probe, so it's **unmetered** like Cline | Builder, size `s` only, last among the free tiers — `kilo-auto` draws from a grab-bag of smaller/niche `:free` models of unverified quality. Needs `kilo auth login` (a one-time browser flow only the account owner can do), **and** `"small_model": "kilo/kilo-auto/free"` set in `~/.config/kilo/kilo.jsonc` — Kilo's background tasks (session titling, context-window summarization) read `small_model`, not the `-m` flag, so without it they fall through to a paid default model and fail on a $0 balance. The default (non-`:free`) model 402s immediately ("Add credits to continue") — no "quota" in the text, so `QUOTA_WORDS` covers "credit" and `usage_limit_exceeded` too. Verified end-to-end 2026-09-13 (mahler#29) |
| **Kiro** (`kiro-cli`, Kiro CLI, model `auto`) | `kiro-cli chat <prompt> --output-format stream-json --no-interactive --trust-tools read,write,glob,grep` (cwd = worktree) | Metered through a zero-cost `/usage` probe: `kiro-cli chat /usage --output-format stream-json` parses Kiro's credit-line text ("Credits (X of Y covered in plan), Z.Z%", "resets on YYYY-MM-DD"). KIRO FREE = 50 credits/month, single `monthly` window. No deny-list flag — the `--trust-tools` allow-list omits `shell`, so DENY_STEMS are unreachable (mahler#77). Auth-failure prints a plaintext `error:` line to stderr; model-rejection surfaces as a `runError` event whose message contains "is not available". Verified 2026-10-01 (mahler#622) | **Opt-in only** — disabled by default (`enabled: false`), absent from default routes. Size `s` only, tier 2, monthly window with 80/95% soft/hard lines. A project must explicitly enable it to spend Kiro credits. |
| **Mistral Vibe** (`vibe`, `mistral-vibe` 2.25.8, model `codestral-latest`) | `vibe --prompt <p> --workdir <wt> --output streaming --trust --auto-approve --max-price 0 --max-turns N`; resume with `--resume <sessionId>`. Model has no flag: a per-run `VIBE_HOME/config.toml` pins it, and `MISTRAL_API_KEY` comes from the env or `~/.vibe/.env` | Unmetered: chat responses carry only per-minute `x-ratelimit-*` headers, so 429 triggers a 60-minute backoff (as Kilo/Cline). On the free plan only `codestral-latest` (125 req/min) and open models work; the default `mistral-medium-3.5` 429s with a 0 req/min limit. Streaming NDJSON carries `sessionId`. No bash deny-list under `--auto-approve`: accepted guardrail gap (mahler#77). Verified 2026-10-01 (mahler#623) | **Opt-in only** — disabled by default, absent from default routes. Builder, size `s` only. Never enable pay-as-you-go on the Mistral workspace. |
| **Team API credits** (`claude-api` / `work-claude-api`; `api_credits.Gateway`, a standard-library proxy that reserves each request's worst-case cost before forwarding with the real key) | Harness is the Agent SDK runner (`kind = "agent-sdk"`, `sdk_runner/`, hand-installed); live end-to-end trial passed 2026-10-11 (D41). Cline was ruled out 2026-10-10 | Dollars, not percentages: the ledger's reservation exposure, Mahler's priced runs and the Admin Cost API's org/workspace spend, against the current grant (hand-entered, else synthesized; D41). A stale org reading means allowance only | **Work account only, opt-in**: eligible credits route before Claude subscriptions even when absent from the route list; pins and account and spending gates still apply. The grant-derived allowance replaces the fixed $20 (2026-12-04); fresh org spend and the safety margin limit available headroom (D41) |
| OpenCode | — | — | Later backend (Phase 8) |

**MiMo Code investigation: free MiMo Auto retired (mahler#721, 2026-10-07).**
No adapter or route is added. npm reports `@mimo-ai/cli` **0.1.15** as latest;
upstream tag `v0.1.15` resolves to `14dfe68a1c121f859544ba810b3c308e8501bfb2`.
Its [sunset definition](https://github.com/XiaomiMiMo/MiMo-Code/blob/14dfe68a1c121f859544ba810b3c308e8501bfb2/packages/opencode/src/util/free-api-sunset.ts)
ends the `mimo/mimo-auto` free channel at **2026-07-26 10:00 UTC**. The shared
[provider implementation](https://github.com/XiaomiMiMo/MiMo-Code/blob/14dfe68a1c121f859544ba810b3c308e8501bfb2/packages/opencode/src/provider/provider.ts#L1787-L1790)
rejects that model after the cutoff, before SDK resolution, with
`MiMo free API service has ended. Sign in or configure a third-party API.`
This applies beyond the interactive UI. The
[launch announcement](https://mimo.mi.com/docs/en-US/news/latest/mimocode), updated
June 15, still advertises limited-time anonymous access; it does not establish
current availability. #719 remained open when checked, so redundancy was not
the reason to reject this integration.

Verification was **source-derived**, not a live inference: Node 25.6.0 executed
the pinned sunset helper and the exact shared-provider rejection guard, checking
the instant before/at cutoff, the investigation date, and model identity; all
assertions passed. No CLI was installed and no account, consent, payment, or
project-code transmission was attempted. Daily/request limits and observed
quota remain unknown; headless success, approval/output flags, exit codes,
resume, and a live size:s code/test/commit trial were not verified because the
requested free channel has ended. Authenticated Xiaomi access or third-party
providers are not established zero-cost substitutes. The owner's approval
remains **public personal code only**; applicable overseas terms and training
consent remain unverified. Any future offer needs a new availability and terms
check before integration. This is the issue's free-offer-ended outcome.

**Hermes Agent + Nous Portal investigation: free CLI builder ineligible (mahler#1115, 2026-10-20).**
No adapter or route is added. Upstream tag `v0.22.2` (released 2026-10-15) resolves to commit
`d923a5eb487a17c0a68801bba9ef0f56c81040a8` at https://github.com/NousResearch/hermes-agent.
Investigation evaluated Hermes Agent CLI and Nous Portal against Mahler's unattended builder
contract across six core areas:

| Contract area | Upstream source / doc citation | Verified behavior | Unknown / unverified behavior |
|---|---|---|---|
| **Finite invocation, output & exit** | [`hermes_cli/_parser.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_cli/_parser.py), [`hermes_cli/oneshot.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_cli/oneshot.py), [`cli-commands.md`](https://hermes-agent.nousresearch.com/docs/reference/cli-commands) | Supports non-interactive runs via `hermes chat -q "<prompt>" --format stream-json --in <worktree>` (or `-z "<prompt>" --in <worktree>`). Streaming JSONL delivers events. Process exit status is mapped by `_oneshot_exit_code`: `0` on success, `1` on empty output, `2` on failure or partial output, `130` on interrupt/SIGINT. | Exact stream event payload format under network errors; unverified live in headless execution without valid credentials. |
| **Approvals & deny rules** | [`tools/approval_floors.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/tools/approval_floors.py), [`tools/approval_context.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/tools/approval_context.py) | `approvals.single_query_mode: approve` permits unattended execution. `approvals.deny` specifies unconditional fnmatch glob patterns evaluated in `_floor_block` via `_match_user_deny_rule` before any approval mode bypass; achieves full parity with Mahler's `DENY_STEMS` (e.g. `git push --force*`, `git push -f*`, `git reset --hard*`, `gh repo delete*`, `rm -rf /*`). | Whether complex shell syntax like command chaining (e.g. `foo && git push -f`) bypasses `_match_user_deny_rule` without bash AST inspection. |
| **Free models, rates, usage & quota errors** | [`hermes_cli/anon_auth.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_cli/anon_auth.py), [`hermes_cli/models_catalog_static.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_cli/models_catalog_static.py), [`tool-gateway.md`](https://hermes-agent.nousresearch.com/docs/user-guide/tool-gateway) | Anonymous free tier (`nous/welcome` on `welcome-api.nousresearch.com`) is strictly restricted to local desktop app surfaces (`client_surface() == "desktop" and is_local_desktop_backend()`); CLI surface (`client_surface() == "cli"`) has `free_inference_active() == False` and fails with `AuthError("Hermes is not logged into Nous Portal.", code="nous_auth_missing")`. Curated `nous` catalog explicitly filters out free models (`not mid.endswith(":free")`). Tool Gateway is paywalled to paid plans ($20–$200/mo). No zero-cost CLI usage probe exists; unmetered with 429 backoff matching `QUOTA_WORDS`. | Quota reset cadence and rate limits for an authenticated $0 account (unverified without live account creation). |
| **Login & state isolation (D25)** | [`hermes_constants.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_constants.py), [`agent/credential_sources.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/agent/credential_sources.py) | External credential borrowing is enabled by default (`auth.adopt_external_logins: true` reads `~/.codex/auth.json` and Claude Code state), but setting `auth.adopt_external_logins: false` in config fully prevents borrowing (`adopt_external_logins_enabled() == False`). Setting `HERMES_HOME=<path>` env var relocates all config, environment, database, and scratch paths away from `~/.hermes/`. | None; state and credential isolation behavior is completely verifiable from source. |
| **Background side effects** | [`hermes_cli/config.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_cli/config.py), [`hermes_cli/subcommands/curator.py`](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_cli/subcommands/curator.py) | Background review fork is disabled via `auxiliary.background_review.enabled: false`; memory persistence is disabled via `memory.memory_enabled: false` and `memory.user_profile_enabled: false` (or `--ignore-rules`); curator background tasks disabled via `curator.enabled: false`; telemetry is off by default (`telemetry.shared_metrics.enabled: false`); fallback chains disabled via `fallback_providers: []`. | Long-running cache or session file retention inside isolated `HERMES_HOME`. |
| **D33 qualification** | [`ROADMAP.md`](https://github.com/mkny13/mahler/blob/main/ROADMAP.md), [`portal.nousresearch.com`](https://portal.nousresearch.com) | Disqualified as an unattended free builder. Hermes cannot run free inference from the CLI surface and Tool Gateway is paid-only. | Real-world coding benchmark pass rates against Kilo / GLM-5.3-flash on size:s items (untested due to lack of a functional free CLI tier). |

**Blocking contract facts:**
1. *Free anonymous inference is blocked on CLI:* In `hermes_cli/anon_auth.py:210-216`, `free_inference_active()` requires `client_surface() == "desktop" and is_local_desktop_backend()`. Any headless CLI invocation (`client_surface() == "cli"`) returns `False`, causing runs without Portal credentials to raise `AuthError("Hermes is not logged into Nous Portal.", code="nous_auth_missing")`.
2. *Curated Nous catalog excludes free models:* `_PROVIDER_MODELS["nous"]` in `hermes_cli/models_catalog_static.py:174` filters out models ending in `:free`.
3. *Tool Gateway is paid-tier only:* Web browsing, code search, and file tools provided by the Nous Tool Gateway require an active paid Portal plan ($20, $100, or $200/month; `tool-gateway.md`).
4. *Authenticated $0 tier is unestablished for unattended CLI:* Live testing an authenticated $0 account requires creating and authenticating a live Nous Portal account, which requires unprovisioned owner credentials and is out of scope. Free-tier contract facts cannot be assumed from marketing copy.

**Executable pinned-source verification:**
Verification is **source-derived**, reproducible directly from this repository: Python 3.12+ standard library executed against the pinned upstream source (commit `d923a5eb487a17c0a68801bba9ef0f56c81040a8`, NousResearch/hermes-agent tag `v0.22.2`), resolved via `--src PATH` or `HERMES_PINNED_SRC` (falling back to a shallow git fetch of the pinned tag into a temporary directory). The script verifies `HERMES_HOME` path isolation, CLI argument parser options (`-q`, `--format stream-json`, `--in`, `-z`), `_oneshot_exit_code` process exit code mappings, unconditional `approvals.deny` glob matching against Mahler `DENY_STEMS`, `auth.adopt_external_logins: false` disabling credential borrowing, and `free_inference_active()` refusing anonymous execution on CLI surfaces.
Command:
```bash
python3 tests/verify_hermes_contract.py
```
Exit status: `0`.
Sanitized output:
```text
PASS: HERMES_HOME environment redirection isolates paths.
PASS: CLI parser accepts -q, --format stream-json, --in, and -z.
PASS: Finite turn exit codes verified (0=ok, 1=empty, 2=failed, 130=SIGINT).
PASS: Unconditional approvals.deny rule matching against DENY_STEMS verified.
PASS: auth.adopt_external_logins: false prevents external login adoption.
PASS: Anonymous guest inference restricted to desktop backend (rejected on CLI).
ALL PINNED-SOURCE CONTRACT CHECKS PASSED (exit code 0).
```
No Nous Portal account was created or used, no paid tier or credits were enabled, no existing Claude or Codex credentials were read or adopted, and no global Hermes install or `~/.hermes` state modification occurred.

**Antigravity test results (2026-09-12).**
- `agy` 1.1.23 was already installed at `~/.local/bin/agy` and signed in. dispatch only
  searched the app bundle, which is why NOTES.md says Antigravity has no CLI.
- Headless runs edit, run commands and commit unattended, and exit 0 with `status: SUCCESS`.
- **Trap:** without `--add-dir <path>`, agy ignores the directory it's started in and works in
  `~/.gemini/antigravity-cli/scratch`. Every Mahler invocation passes `--add-dir` and names
  the worktree in the prompt.
- The free account has **two independent quota pools**: Gemini models, and Claude
  Opus/Sonnet 4.6 + GPT-OSS. Each has a 5-hour and a weekly window. So Antigravity counts as
  two platforms for routing.
- Not yet observed: what quota exhaustion looks like mid-run. Mahler probes before starting,
  and treats any result `status` other than `SUCCESS` as a failed run.
- Manual clipboard handoff to the Antigravity IDE is no longer needed.

**Cline and macOS privacy (mahler#12, 2026-09-12).** Cline reads `~/Documents/Cline/` (global
rules, hooks, workflows) every time it starts, and nothing relocates it except `HOME`. When
the launchd daemon starts it, macOS holds the daemon's Homebrew `python3.14` responsible for
that access. The first time, macOS showed an Allow/Don't Allow dialog on the Mac mini, and every
Cline process blocked on it without printing anything. Runs 20–23 sat for up to 73 minutes
until someone clicked Allow over Screen Sharing. From a terminal the test passed, because the
terminal app already had access. Consequences:
- The grant belongs to that exact Python build. **A Homebrew Python upgrade brings the dialog
  back**, and it can hit any platform that touches a protected folder.
- A run whose log is still empty `startup_timeout_minutes` (10) after the agent started is
  stopped as `silent`. It doesn't count as an attempt. Its platform goes on hold for
  `backoff_minutes`, meaning no new runs start there. You get a high-priority ping saying to
  look for a permission dialog.
- A SIGTERM that lands while a process is blocked like this can be acted on late or never.
  So the watchdog SIGKILLs a run's whole process group before finalizing it, even after the
  shell has exited. Before this fix, runs 20–22 woke up after their worktrees were deleted,
  and crashed.

**Routing policy** (your answer: *Claude plans; use up the two free tiers first; after that
Claude may build, but keep headroom for me*):

1. **Sorting and planning runs go to Claude.** They're short and high-leverage. If Claude is
   over the reserve, sorting falls back to Antigravity rather than waiting. Planning goals,
   audits and `size:l` items is the exception: it waits for Opus (D21).
2. **Build runs, in order:**
   - Antigravity's Claude/GPT pool, then its Gemini pool, then Copilot CLI,
     then Kilo. Each is used while it has headroom and fits the item's size (`s` → any;
     `m` → Antigravity or Claude; `l` → split first). Copilot and Kilo are size `s` only,
     Copilot goes first for its model quality, Kilo last since its free
     route is a grab-bag of smaller models.
   - Then Claude, only while the **5-hour window is under 60% and the weekly under 70%**.
   - A `platform:` label overrides the order.
   - December 2026 recovery (mahler#1872): `agy-gemini` defaults to Hydrogen medium; Flash variants are removed and the separate Argon slot is disabled and removed from default routing. A rejected agy base pin exposes only configured siblings named by a bounded, unambiguous advertised display list, in configured order, through ordinary eligibility gates. The rejection remains durable across restarts, including synthetic duplicates in the same account/slot. A synthetic pin remains strict; a base pin can recover within its slot. No owner configuration is rewritten and no unknown Argon ID or Hydrogen price is invented. The once-per-rejection notification names the pin, fallback or lack of one, and repair key. Catalog auditing still flags the effective missing pin even when runtime fallback works; failed/empty probes remain unknown.
   - The 2026-11-23 Antigravity catalog check (mahler#1706, agy 1.5.15) found the Gemini 4 family and lost `gemini-3.1-pro-high`. `agy-gemini` then pinned `gemini-3.8-flash-high` with Gemini 4 Hydrogen (Google's Flash successor), Gemini 4 Neon and Orchestrator (Neon) as D33 candidate variants; Neon and the Orchestrator rank as tier 3. `agy-claude` gains Sonnet 5.5 medium as a candidate, which spends its token-cost-proportional pool more slowly than Opus. The `agy-argon` slot originally spent a separate Argon pool; agy 1.5.18 folded it into "Gemini Models", so it now shares both 5h and weekly limits and `quota_group: "agy-gemini"` (mahler#1789). Agy variants name exact catalog IDs, which carry their effort, never `model@effort`. The Orchestrator splits planning and editing inside one run, so it is a variant like any other and does not overlap Mahler's plan role, which splits issues across runs. Antigravity removes GPT-OSS-120B and the Claude 4.6 models on 2026-11-30; no slot uses them.
   - **2026-11-29 catalog update:** `agy models` (agy 1.5.20) lists Carbon medium/high and `gemini-pro-orchestrator` (Orchestrator (Carbon)); all three join `agy-gemini` as tier-3 D33 candidates, alongside the existing Neon and Neon Orchestrator. The Carbon orchestrator has no published list price. Antigravity's in-app notice says Argon and Carbon remain in the whole Gemini entitlement, so Argon stays in that shared pool; its post-promo price basis is unchanged.
   - The 2026-09-27 Cline check found no free Gemini 3.8 Flash slot; no `cline-gemini` platform was added. `cline-free` was retired on 2026-12-16 following [Cline's announcement](https://cline.bot/announcement) that credits and ClinePass end 2027-01-15. It remains disabled for compatibility; BYO Jetstream still uses the Cline CLI.
   - The 2026-10-07 Moonshot Kimi Code CLI investigation (mahler#722) found that official membership documentation (https://www.kimi.com/code/docs/en/kimi-code/membership.html) restricts Kimi Code to paid subscription plans (Plus $19/mo and higher); the free Go/Adagio tier provides 0 coding quota. Third-party reports of a 7-day recurring free starter quota were unsubstantiated rumors that conflated legacy paid plans with a free tier. Per D8 free-only rules (Mahler never spends money; no card on file, no pay-as-you-go, no auto top-up), Kimi Code is ineligible as a free builder; no platform adapter is added.
   - The 2026-10-20 Hermes Agent + Nous Portal investigation (mahler#1115) found that Nous Research's Hermes Agent (v0.22.2, commit `d923a5eb487a17c0a68801bba9ef0f56c81040a8`) restricts its $0 anonymous inference channel (`welcome-api.nousresearch.com`) exclusively to local desktop application backends (`client_surface() == "desktop"`); headless CLI execution (`client_surface() == "cli"`) refuses anonymous access with `AuthError(code="nous_auth_missing")`. Furthermore, the curated Nous catalog (`_PROVIDER_MODELS["nous"]`) excludes free models, and Tool Gateway features are restricted to paid subscriptions ($20-$200/mo). Per D8 free-only rules and D25 credential isolation constraints, Hermes Agent is ineligible as an unattended free builder; no platform adapter is added.
3. **Nothing autonomous ever runs into paid extra usage.** At or above 100%, Claude is marked
   exhausted until `resets_at`.
4. **Escalation:** two failed verify rounds on a weaker platform → the item is retried a tier
   up, starting from the same branch and handoff note. The tier comes from the last build/fix,
   never its reviewer (mahler#449). Escalation stops at the highest enabled, size-eligible
   platform on the project's route and declared accounts; failures at that cap retry there.
   Quota, peak hours and busy slots do not lower this structural cap.

The build order becomes measured per project once `routing_mode = "measured"` (D33).

**Thresholds.** Each platform has a *soft* line (stop starting runs) and a *hard* line (running
work yields):

| Platform | Soft (stop starting) | Hard (running work yields) |
|---|---|---|
| Antigravity | 85% | 90% (your figure) |
| Cline-free (retired, disabled) | — | historically on the first quota or rate-limit error, until its named reset time |
| Claude, autonomous | 5 h 60% / 7 d 70% | 5 h 70% / 7 d 80% |
| Claude Opus | 5 h 45% / 7 d 70% (D21) | same account and hard lines as Claude |

**Progressive weekly pacing** (mahler#283, 2026-09-15) is opt-in per platform:
`progressive = ["weekly"]` scales both weekly targets by `day_number / 7`, where
`day_number = min(7, max(1, ceil(7 - seconds_until_reset / 86400)))`.
A 40% soft target allows 5.71% on day 1, 11.43% on day 2, and 40% on day 7.
Other windows and platforms without this setting retain their static lines.
Unknown or malformed reset times use day one's allowance; stale samples and expired
resets still block starts. A weekly burst overrides pacing; a session burst lifts
only the 5h lines, preserving the paced weekly reserve. Routing, running-run yields,
and console gauges use the same effective thresholds.

Platforms without a usage percentage are treated as 100% on the first quota error, and stay
unavailable until the reset time, parsed or with a backoff default. All of these numbers live in
`~/.mahler/config.toml`.

**Tier-weighted concurrency budgets** (mahler#200). `concurrency.total` (`tick.schedule()`) is
one flat global ceiling: an expensive Claude Opus run and three cheap Cline/Kilo runs compete
for the exact same pool of slots. `concurrency.by_tier` (optional) layers a second, finer cap
underneath it, reusing the `tier` field every platform already carries for D8 rule-4 escalation
(`router.tier_of`): tier 1 = cline-free (retired), kilo, claude-low, codex-low; tier 2 = agy-claude, agy-gemini, agy-argon, codex, copilot; tier 3 =
agy-gemini-pro, claude, codex-high, copilot-high; tier 4 = claude-opus, work-codex-gpt1-high; tier 5 = work-codex-gpt1-astra. `tier` is the closest
existing signal to "how scarce/strong is this platform" — not a perfect proxy for cost
(`agy-claude`/`agy-gemini` are tier 2 but free; `agy-gemini-pro` is tier 3 but free; `copilot-high` is tier 3 but spends real AI
credits; `work-codex-gpt1-high`/`work-codex-gpt1-astra` are tier 4/5 on the GPT1 Work Business plan) — refining that further is its own project, not worth blocking this on. An entry
`by_tier = { 1 = 3, 2 = 2 }` caps tier 1 (and above) at 3 concurrent runs, and tier 2 (and above)
at 2; tiers 3 and 4 stay unrestricted, still bounded by `total`. **Budgets are "at or above,"
not "exactly":** a tier-4 run also counts against a tier-"2 and up" budget, so a scarce platform
can't dodge a laxer cap by being even scarcer. `total` stays the hard outer ceiling regardless —
`by_tier` only ever restricts further, never loosens it. Absent/empty `by_tier` reproduces
today's exact behavior (every tier bounded only by `total`), so it's opt-in and backward
compatible. This is a different mechanism from the per-platform `max_runs` (one specific
platform's own slot count, e.g. shared quota) — both apply at once, neither replaces the other.

**Sensing Claude:** every Mahler Claude run's log is scanned for `rate_limit_event`. When no
run has reported in 15 minutes and a Claude run is about to start, Mahler takes a lean probe
first. A statusline sidecar (writing `rate_limits` from your own interactive sessions to
`~/.mahler/usage/claude.json`) is an optional extra source. Samples older than 15 minutes
count as "unknown", and the router treats unknown as "over soft". The probe showed
`overageStatus: rejected`, so extra usage is currently refused at the account level. Mahler
doesn't rely on that and stops on its own thresholds regardless.

**Quota contract drift (mahler#2347).** The scheduled read is the only place the real
Claude or Kiro reply is seen, so the check lives there: no extra request, and no logins in
CI (D25). Each read is `ok`, `drift` (the service answered, but not in the shape Mahler
reads) or `unavailable` (network, command or login failure). A drifted reading is never
recorded; Claude still falls back to the lean probe. The second consecutive `drift` for a
service and account sends one high-priority alert naming only those two. `ok` re-arms it
and `unavailable` changes nothing. Antigravity and Codex keep their own checks.

### D9 — Handoff protocol
**Status:** Amended by D18 (2026-09-12): The conductor ships build snapshots and handles role-specific finalization.

**Current state (2026-11-27):** D18 and `mahler/finalize.py` specialize this
original universal handoff model: build/fix runs use code snapshots and issue
handoffs; sort/review have separate finalizers. The tick supervises yield and
termination. Mahler-aware pickup skills below remain a target, not a shipped
MCP tool named `mahler_handoff` (the local MCP tool is `handoff`).

- **Checkpoint continuously:** every build/fix recipe says to commit after each meaningful step and
  at least every 10 minutes. The conductor snapshots and pushes at handoff (D18).
  A hard kill loses minutes, not hours.
- **Handoff note** is an issue comment. It's durable, readable on the phone, and readable by any
  platform:
  ```
  <!-- mahler:handoff run=123 epoch=4 from=antigravity reason=quota -->
  **Handoff** — Antigravity → next platform (quota 91% weekly)
  Branch: `mahler/12-dark-mode` @ a1b2c3d (pushed)
  Done: toggle + theme tokens; unit tests pass
  Next: persist preference to settings table; wire Settings screen
  Watch out: `ThemeProvider` re-renders on every route change — see commit a1b2c3d msg
  Verify: fast ✅  full ⏳ not run
  ```
- **Yield delivery:**
  - **Claude:** a `PreToolUse` hook checks `~/.mahler/runs/<id>/yield`. If present, it blocks
    the tool call with the instruction to checkpoint, call `mahler_handoff`, and stop.
  - **agy and cline:** no hook support is confirmed yet, so the runner sends a termination
    signal after the grace period.
- **Mahler writes the note itself when an agent couldn't.** After a crash, hang or kill, it
  snapshots the worktree (the same non-destructive commit as D6), pushes it, and writes an
  automatic handoff note. The note contains the branch and diffstat, the last verify result,
  and the tail of the run transcript.
- **Successor prompt** = the item + project goals + the latest handoff note +
  `git log main..branch` + the verify contract. The successor starts from the branch, replayed
  onto current `main` first (D19).
- The existing `handoff`/`pickup` skills become Mahler-aware. They write and read this comment,
  and they record `#N` in TASKS.md Now items.

### D10 — How you talk to Mahler
**Status:** Amended (2026-12-23, mahler#2355): Completion evidence counts only from a trusted actor or Mahler's own configured account or App.
**Status:** Amended (2026-10-06, mahler#741): Manual shipment UAT and verdict panels give way to automated evidence and failure reports.

- **Console** (web, on the Mac mini, reached at `https://mac-mini.<tailnet>.ts.net` via
  `tailscale serve`). Designed phone-first. Screens:
  - **Capture** (text, voice through the keyboard, photo or screenshot)
  - **Needs you** (one-tap answers)
  - **What changed**
  - **Now** (running work and quota gauges)
  - **Backlog** (per project, reorderable)
  - **History** (with **Undo**)
  - **Pause all**

  The POC version is plain server-rendered pages. The real screens come from the Claude Design
  phase after the POC (ROADMAP Phase 2).
  The designed console and how it's built: D27.
- **MCP server** (`mahler`), registered with Claude Code, Cline and Antigravity. The shipped
  stdio server provides `list_items`, `add_item`, `claim`, `heartbeat`, `release`, `handoff`,
  and `next_id`; `ask_user`, `report_progress`, and `get_context` remain planned. This is what
  makes a chat an input: in any
  chat, on any platform, including the Claude app on your phone through Remote Control, you can
  say "log this as a bug in groundwork" or "start on #12 here." It's also how every platform
  sees the same queue.
- **`/mahler` skill** for Claude Code, plus a short Mahler section in each repo's
  `CLAUDE.md`/`AGENTS.md` (read by Claude, Cline and agy), with the claim/heartbeat/handoff rules.
- **ntfy** pings: *needs you* · *shipped work* · *handoff happened* · *failed and parked* ·
  *daily digest* · *Codex quota exhausted* (high-priority on quota probe, cleared on recovery).
  Messages carry titles, summary bodies and console links; the digest includes
  roll-up counts, item titles and handoff descriptions (D45). Credential redaction
  covers titles/bodies and unsafe click URLs are omitted. This heuristic is not
  a guarantee that arbitrary personal text is safe to send. The POC uses ntfy.sh with
  an unguessable topic; self-hosting on the Mac mini is an option later.
- **GitHub comments are commands**, which is handy from the GitHub app:
  - `/mahler go` · `/mahler park` (alias: `/mahler stop`) · `/mahler platform <name|auto>`
  - Commands from the owner are also accepted on open pull requests (e.g. `/mahler park` or `/mahler stop` interrupts active runs and parks the item); plain non-command PR comments are ignored and never resume an item.
  - Any reply on a `needs-you` item is taken as the answer.

#### Shipment evidence and optional failure reports (mahler#741, #749–#751)

This owner decision amends D14's UAT-author proposal and amends D27's manual verdicts.
The historical `uat` table held **277 changes awaiting a verdict**, shipped 2026-09-15 through
2026-10-06 (phish-in 103, mahler 81, groundwork 31, hockey 29, others 33), against
**5 verdicts ever, all passes**, last recorded 2026-09-27. Mike is the sole user of
these personal apps and discovers problems through ordinary use. Ship, verify
automatically, and fix on failure; do not create a manual pass queue or backlog nag.

Every confirmed merge records its PR, merge SHA and merge time. A shipment completes
with attributable automated evidence or at the end of exactly **14 days** without
adverse evidence. Quiet completion means “quiet period, no defect reported”, not a
claim that a person tested it. Closed shipments are polled independently of the
open-issue ETag; failed lookups cannot establish a clean window. Legacy shipments
complete in bounded batches; historical done rows are not backfilled.

**Parents blocked only on human criteria (mahler#1501).** A parent whose children are
all closed and whose only unmet Done-when criteria are "manual check" items follows the
same rule: it gets no verification run, one owner ping naming the completion date, and
completes after exactly 14 days (`parent_human:<project>:<n>` records when the blocker set
was first seen; any change to it restarts the clock). One unmet automated criterion, or an
open child, keeps the ordinary blocked/verify behaviour and never quiet-completes.

Automated comments use `Smoke: PASS <reference>` with an HTTP(S) report URL or
`report=<path/id>`, `tag=<tag>` or `artifact=<path/id>` (`:` is also accepted).
They require author, durable comment ID/URL and a creation time strictly after the
merge (or first confirmed observation if its time is unavailable). Evidence and
completion are atomic; label updates retry separately. Existing legacy console and
owner evidence remain compatible in storage/ingestion, but are not requested and
manual passes are not scorecard success signals.

**Trusted authors only** (mahler#2355). Anyone can comment on a public repo, so
every evidence form, automated or legacy, counts only when D46's shared actor
predicate admits its author: an `OWNER`, `MEMBER` or `COLLABORATOR` association, the
repository owner, the authenticated account configured for the project, or the
configured App's comment login `<slug>[bot]` (never the bare slug). `Verified:`
still requires `OWNER`. A failed identity lookup adds no trust and does not stop the
pass. Evidence already stored is not re-judged.

A linked bug, completed revert, source reopening, or console failure recorded inside
[merge, merge + 14 days] prevents quiet completion. Such evidence reopens an early
automated completion to ready/p1 once, retaining its audit history. Later reports
still create ordinary fix work. D33 also retains later fixes and failed reviews as
adverse attempt evidence. Reporting “This is broken” is optional: it files one
linked p1 bug with the note, attachment and shipment identity. No pass is needed.

The separate console walkthrough remains a software test practice, not a shipment gate.

### D11 — The agents' feedback loop
**Status:** Amended (2026-12-24, mahler#2373): The automatic risk preference no longer waits for a Claude that cannot read GitHub when the item is labelled `needs:gh-read`.
**Status:** Amended (2026-12-22, mahler#2327): scope/spec quotes fall back to the issue body without a Done-when heading, rejection is per finding and recorded, and held rejected reviews recover.
**Status:** Amended (2026-11-21, mahler#1604): Explicit production targets are accepted under the detector identity rules.
**Status:** Amended by D40 (2026-10-06): GUI-driving work is permitted through the desktop gate.

CI, classified review blockers and base-conflict fixes prefer the latest completed
DONE build/fix session for the same issue and PR branch. The exact platform/account
must still pass ordinary routing, pin, size, risk/escalation, quota and capacity
gates; this preference is not a pin. Unsupported or absent sessions use fresh
routing. A durable cycle reservation permits at most one resume attempt: inaccessible
storage or an explicit missing/expired-session rejection returns to the conductor
for a fresh routed fix. Rejection retains usage but adds no attempt, escalation
failure or completed-fix reset. Generic failures retain normal handling. Existing
max_attempts, conflict exemptions and review convergence rules are unchanged.
Independent review excludes the actual successful builder/fixer and its shared
platform slot; a rejected resume never becomes the builder identity.

**Gates, not guidance** (mahler#613): the couch-tour 0.83 review's escapes
([couch-tour#403](https://github.com/mkny13/couch-tour/issues/403)) showed why
fixing symptoms and adding instructions alone do not close the loop. Every sorted
`type:bug` includes `## Escape cause` (why existing gates missed it) and
`## Check that now catches it`. The builder may report DONE only after the named
test, CI step, lint, contract check or smoke journey exists and has been exercised,
or the issue explicitly explains why no feasible mechanical check exists. That
exception does not waive verification of the fix. Non-bug body shapes stay unchanged.
D20 periodically turns recurring escape classes into mechanical-gate proposals.

**Run history** (mahler#1053). `mahler/history.py` keeps an FTS5 table (`run_history`) in
the ledger DB, created lazily. Each ended run is indexed once (this is also the backfill)
with its redacted issue title/body, final STATUS line, actual changed files and an ~8 KB
`agent.log` tail. Finalization indexes Git changes (including dirty and untracked
paths) before worktree cleanup. Backfill reads Git where the old worktree survives;
missing worktrees leave file evidence unavailable, never replaced by planned paths. Build and fix prompts get at most 3 hits within 3000 bytes, labelled
untrusted background; `mahler history <project> "query"` prints hits. Only the same
project's runs are ever searched (D25), the current issue is excluded, and every failure
(including FTS5 being unavailable) degrades to no history, never a broken tick or prompt.

**Same-item run notes** (mahler#1106). Finalization also stores one short,
facts-only note for meaningful build/fix runs (at least one minute, STATUS,
and a pushed snapshot) and REVIEW-PASS/FAIL runs (at least one minute).
Notes use final run/item state, never copy arbitrary STATUS text, and are
keyed idempotently by project/run. Build and fix prompts include only the
latest few notes for that project/item under a Mahler-recorded-facts label;
the independent cross-issue FTS history remains unchanged. Claude stream-json
tool-use/result counts are included only when observed; other platforms and
unreadable logs do not get invented counts. Note persistence and rendering
are best-effort and never gate finalization or prompt construction.

- **Review evidence** (mahler#706). Grade the branch against the issue's Done-when.
  PR-description content alone never blocks; required evidence such as audit output
  belongs in the repository or CI. Description-only requests are follow-ups, without
  demoting demonstrated code, security or actual acceptance failures.
- **Verify contract.** Each repo carries `.mahler/project.toml`, which declares:
  - `verify.fast`: lint + unit tests, under ~2 minutes, run in the worktree before every push
  - `verify.full`: build + e2e
  - `preview`: how to get a preview URL or artifact
  - `smoke`: a post-deploy check (optional command policy below)
  - `release`: how a build reaches your devices
  - `data`: stores and backup/restore commands (D12)
  - `canary`: an optional "break a file, confirm the build fails" check, for stacks where
    worktree builds can silently compile the wrong checkout (phish-in-app D206/D207)
  - `secrets` (required for public repos): an inventory of each secret's name and type and the
    external place it is stored (Keychain item, Cloudflare Worker secret, untracked `.env`),
    never the values. Agents must not print, log or commit secret values (D4; the "Secrets" safety rule).
- **Optional project smoke contract (mahler#617).** The operator config's
  `[projects.<name>] smoke` is a command string alongside `verify`, inheriting
  `[defaults]` through normal project-policy merging. The built-in default is
  `""` (disabled); a project can also set `""` to disable an inherited command.
  This is distinct from the repo's descriptive `.mahler/project.toml` contract.
  - **Timing and inputs:** after a release, target the latest preview/beta artifact
    for that release, not an unreleased worktree or production by default. Mahler
    must supply the project identity, released version/tag, commit SHA, and
    artifact/preview reference when known. The report must remain attributable to
    that release even if a newer beta appears. Exact argument/environment transport
    is deferred to the runner implementation.
  - **Minimum report:** following couch-tour#357, a report (for example,
    `smoke-reports/<tag>.md`) contains exactly one `Tag: <tag>` line matching the
    supplied release/tag and exactly one standalone `Smoke: PASS` or `Smoke: FAIL`
    line. Per-journey details and `Waived: <journey-id> - <reason>` lines may accompany
    it. Skipped journeys are not passes; any waiver must be explicit.
  - **Result:** success requires both exit status zero and a valid, matching PASS
    report. A nonzero exit, FAIL, missing/malformed report, duplicate verdict or
    mismatched tag is never evidence for done, even if some journeys passed.
  - **Evidence handoff:** a future runner may cite a successful report on the
    relevant shipped issue using D10's single evidence path (mahler#616), for
    example the complete comment `Smoke: PASS report=smoke-reports/v1.2-beta.md`.
    The report's bare verdict is not itself an evidence comment: the comment needs
    a reference and must satisfy D10's author, source and post-merge timestamp rules.
    Only covered shipments may receive that evidence; do not invent a second done
    transition or treat an unrun/disabled command as a pass.
  - **Privacy:** reports and posted references must not expose credentials,
    personal screenshots or personal fixture data. Keep sensitive captures local
    and out of Mahler and committed/public evidence; sanitize journey details.
  - **Schema/design only:** this setting does not execute commands, post reports,
    or change release/merge behavior. Runtime integration waits for the Couch Tour
    prototype to land and needs a separate implementation issue unless later work
    already supplies it. No live project or private operator config is changed.
- **Durable post-merge contract (mahler#744).** Operator configuration alone
  controls `[projects.<name>.post_merge]`, recursively overlaid on
  `[defaults.post_merge]`. Repository `project.toml` remains descriptive, never
  executable authority. This foundation adds schema and storage only: no commands,
  provider polling, evidence posting, failure bugs, reverts or console changes.
  - `enabled = false` is the default. An absent/disabled contract or disabled
    project creates no check row and runs no command; existing merge/release
    behavior is unchanged. Disabling a contract later leaves historical rows
    intact and stops future execution, including pending checks.
  - `deploy_strategy = "watch"` observes an externally triggered deployment;
    `deploy_command` must be empty. `"command"` requires a nonempty deploy
    command that starts deployment of the exact merge. `live_strategy =
    "command"` requires `live_command`
    when enabled; it observes readiness and deployed identity in either mode.
    These are command contracts, not provider adapters. Unknown fields/strategies,
    wrong types and incomplete enabled policies fail configuration loading with
    the project name and field. Disabled templates may leave commands empty.
  - `environment = "staging"` defaults to staging/preview, never implicitly
    production. An enabled contract requires a nonempty environment. Production
    must be explicitly named in operator policy. `timeout_seconds = 1800` is an
    integer in 1–86400, bounding the entire check from first durable creation;
    polls, phase changes, process restarts and policy reloads never reset its
    deadline. `auto_revert = false` is a strict boolean, opt-in policy only;
    setting true does not itself perform or authorize an unfenced rollback.
  - Reuse the existing project `smoke` command; there is no nested smoke field.
    Empty smoke means no smoke execution and no automatic PASS evidence. Live
    readiness alone must not complete an issue. A future runner records a terminal
    FAIL with `failure_code = "smoke_disabled"` when it cannot run the smoke phase.
  - `post_merge_checks` has one immutable identity `(project, issue number,
    merge_sha)`, using the full lowercase merge commit SHA, never a PR head or
    moving branch. Several issues may reference the same merge; a newer merge
    gets its own row. Creation is idempotent and never replaces an existing row.
    The row carries phase (`deploy`, `live`, `smoke`), status (`pending`, `PASS`,
    `FAIL`), creation/update/phase-start/deadline/finish timestamps, frozen target
    environment and optional tag, artifact reference, observed live SHA, bounded
    sanitized summary, terminal evidence reference and failure code.
  - Phases move forward one at a time, with same-phase pending polls allowed.
    Writes compare the expected phase inside an immediate transaction; stale
    phases are ignored. FAIL ends the current phase and requires a failure code.
    PASS requires smoke phase, exact live SHA and a report reference. Both terminal
    states are immutable, including all metadata, on retries and later polls.
    Timeouts and command/provider/report errors become FAIL, never success.
  - **Identity fence:** deploy, live observation and smoke must all address the
    recorded merge SHA and its pinned artifact/tag. A tag is usable only after
    resolving it to that exact SHA; store that resolution as `live_sha`. A moving
    tag, mismatched SHA, unknown identity, or another release's report cannot
    advance to smoke or PASS. The future runner must validate provider/report
    identity before invoking the ledger transition; an exit-zero HTTP response
    alone is insufficient. Smoke retains the matching-tag report grammar above.
  - **Tick integration contract:** future execution polls each pending check once
    per tick with bounded calls, persists progress before returning, and isolates
    each project's errors. It never blocks a tick waiting for deployment. External
    start commands must be idempotent for the check identity so crash recovery does
    not deploy twice. Poll results may only apply to the phase and immutable merge
    identity that launched them. Deadline expiry terminates the current phase.
  - **Account and privacy boundary:** use the project's declared deployment login
    with D25 environment isolation, never fall back to personal credentials or
    another compute login. Commands obtain secrets from that login's external
    store; neither configuration commands nor database fields may contain secret
    values. No environment, command, credentials or raw output is copied into the
    check table. Metadata uses public/non-secret artifact and report references,
    without signed URLs or credential query strings. Ledger writes apply the
    existing redaction backstop and cap diagnostics at 2000 characters after
    redaction; this is not a detector for arbitrary secrets.
  - **One completion path:** terminal report metadata is a durable handoff for
    D10's existing accepted post-merge evidence path, not permission to call a
    second done transition. A future runner validates the report and posts the
    attributed evidence reference; only D10 acceptance changes shipped to done.
    A deployment failure does not reopen or complete the source issue here.
- **Command runner enforcement (mahler#745).** The post-merge foundation above
  is now executed by `post_merge.advance`, after shipping on unpaused ticks.
  Enabled contracts register only confirmed merge SHAs; durable shipment rows in the historical `uat` table
  recover a registration interrupted after shipping. Each check takes at most
  one phase launch or poll per tick. Private, exclusive phase directories fence
  launches; workers atomically publish identity/token-bound results. A crash in
  the launch gap waits for the original deadline rather than deploying twice.
  Detached workers enforce the remaining deadline, bound stdout to 64 KiB and
  discard stderr; raw outputs and commands are never written to the ledger.
  Diagnostics are fixed codes, not exception or command output.
  - Commands run in the configured project path with its `gh_account` login via
    D25 `run_env`. They receive `MAHLER_PROJECT`, `MAHLER_ISSUE`,
    `MAHLER_MERGE_SHA`, `MAHLER_TAG`, `MAHLER_ARTIFACT_REF`,
    `MAHLER_ENVIRONMENT` and `MAHLER_POST_MERGE_PHASE` as environment data.
    Automatic registration uses the full merge SHA as its tag when no release
    tag is known. Commands must address these inputs, never moving checkout HEAD.
    GUI-driving commands must wrap their GUI work in the D40 desktop gate.
  - Command deploy requires exit zero; watch deploy advances to live observation.
    The live command waits for readiness and emits a JSON object with `sha` and
    `tag`, both exactly matching the supplied identity (resolve release tags to
    the full SHA). Smoke stdout supplies the #617 report. Nonzero exit, invalid
    identity/report, missing smoke, launch/result errors and timeout fail closed.
  - A validated PASS retains only a minimal matching report in private state.
    A later tick posts `Smoke: PASS report=<immutable-reference>`; retries look
    up that exact attributed comment before posting. D10's existing comment
    acceptance performs completion. The runner never changes an item to done.
    Failure remediation, console display and live contract activation remain
    separate work (#747–#748).
- **Post-merge timing and smoke (mahler#1272).** The `mahler` live strategy has
  a 3600-second deadline floor, covering the launcher's 60-second cadence and
  waiting for green CI before self-update; larger configured timeouts are kept.
  Other strategies retain their configured timeout. **Mahler-only exception
  (mahler#2031):** the first launch after a merge has no finite bound (CI, the
  launcher poll, its local unit gate, then the next run's `launch_ok`), so a
  self-host `live`/`smoke` observation never fails on elapsed time. One rule,
  `launch_health.observe_self_update`: verified launch proof (`exact_live`'s
  launch_ok/installed-HEAD, ancestry, health and marker-stability fences,
  unchanged) advances live to smoke and re-observes before PASS; a *confirmed
  current blocker* fails with a stable code (`self_update_bad_sha`,
  `self_update_launch_breaker` for the global or this project's breaker,
  `self_update_gate_rejected` from the launcher's `tests_failed` /
  `tests_failed_restore_failed` decision for a candidate containing the merge,
  `self_update_ci_failed` for completed red CI on the merge SHA or a verified
  containing installed/fetched launcher candidate, queried by pinned full SHA);
  anything else is pending with a diagnostic summary (awaiting CI, awaiting daemon
  self-update, or observation unavailable when evidence is missing, malformed
  or a provider errors). Candidate selection never regresses from an installed
  descendant to an older fetched ref or attributes unrelated refs to the check.
  Blockers take precedence over stale proof; CI success or an installed
  checkout never substitutes for launch proof. The stored deadline is kept for
  schema compatibility but is not a self-host failure trigger; the one-time
  deferral and the 2×CANARY_INTERVAL smoke ceiling are gone, existing pending
  rows and old deferral markers follow the new rule unedited, and
  `post-merge resume` does not settle such rows for elapsed time. Late reopen
  of historical `timeout`/`awaiting_self_update` failures after real proof
  remains as migration compatibility; blocker failures are never reopened. `scripts/post_merge_smoke.py`
  fetches `MAHLER_ARTIFACT_REF` over HTTPS without credentials or insecure redirects,
  with a short timeout, emitting the #617 tag/PASS report only for HTTP 2xx.
  Configure `smoke = "python3 /Users/mike/Mahler/scripts/post_merge_smoke.py"`
  for Groundwork: workers run in the target project's directory, so the script
  path must point to Mahler's primary checkout. This URL smoke does not accept
  the Mahler detector's `mahler:<sha>` artifact; its runtime smoke needs a separate
  command. Activation and live proof remain tracked in #1038.
- **Exact built-in live detectors (mahler#746).** The #1287 policy was reaffirmed
  by the owner in #1604.
  The reconciled criterion is: Mahler and GitHub live detectors reject stale
  and ambiguous targets; GitHub accepts explicitly configured Production and
  rejects production-marked deployments for non-production targets.
  This does not change the Mahler detector's separately specified identity rules. `live_strategy = "mahler"`
  or `"github"` requires an empty `live_command`; command mode remains available.
  The Mahler detector requires `launch_ok` and the installed `$MAHLER_HOME/app`
  HEAD to agree on one full SHA that equals or contains the requested merge SHA
  (`git merge-base --is-ancestor <merge> <proven>` exits zero), then exit zero
  from that installation's `bin/mahler version`, with the marker unchanged
  afterwards. `known_good` alone proves nothing. It returns
  `mahler:<proven-sha>` as the artifact reference; `live_sha` remains the
  requested merge SHA. The smoke tick repeats this bounded observation and
  requires the same artifact before PASS, retrying only until the original
  deadline. The retained report names `Tag:`, `Merge:`, `Live:`,
  `Identity: exact|descendant` and `Smoke: PASS`, making descendant acceptance
  auditable; the PASS summary distinguishes exact from descendant identity.
  - GitHub uses the project's existing repository/account client and an exact
    configured environment. `prod`/`production` names (case-insensitive) do not
    constrain `production_environment`: Vercel reports false even for Production.
    Explicitly configured `prod`/`production` targets are valid;
    other environments require `production_environment = false`. Production
    proves only the exact merge SHA, never a PR-head Preview deployment. It reads
    up to 100 environment deployments without filtering away newer SHAs, requires
    exactly one record for the merge SHA and requires that record to be newest.
    It then reads up to 100 statuses, requiring one unambiguous newest status with
    success in the same environment. Failed,
    inactive, pending, malformed, stale and ambiguous observations cannot pass.
    The public HTTPS `environment_url` must exist and contain no credentials,
    query string or fragment; only that URL is passed to smoke, never payloads.
    Rejections retain a safe diagnostic in the check summary across ticks/restarts;
    timeouts include it in the failure event and bug/comment while keeping the
    stable `timeout` failure code for deduplication. Provider errors use a generic
    diagnostic without retaining exception messages or response payloads.
    The API contract is GitHub's [deployments API](https://docs.github.com/en/rest/deployments/deployments)
    and [deployment statuses API](https://docs.github.com/en/rest/deployments/statuses).
  - Each observation uses at most two calls, each capped at five seconds and
    half the remaining deadline. It does not wait for a deployment to finish.
    Lookup/auth/parse errors, unavailable identities and unhealthy version commands
    remain pending for the next tick until the original durable timeout. Other
    projects continue. Successful observations persist the exact live SHA and
    artifact reference before smoke; they are never completion evidence alone.
    Fixture examples are in `config.example.toml`; tests use temporary homes and
    synthetic provider records. Live activation/proof remains deferred.
- **Post-merge failure remediation and guarded auto-revert (mahler#747).**
  A terminal check FAIL creates one linked `type:bug`, `p1` issue naming the
  source issue, PR, merge SHA, phase and failure code, with a bounded sanitized
  log tail (up to 30 lines and 16 KiB, redacted). Retries recover an already-created
  bug via durable ledger KV records and exact GitHub issue markers. One ntfy
  notification is sent, keyed durably to the check and linking to the filed bug
  without secret-bearing output. If `auto_revert = true` is opted in, the shared
  conductor revert operation prepares a squash revert branch on the project's
  shipping base with PR, CI and merge safeguards preserved; `auto_revert = false`
  (the default) never creates a revert.
- **Optional screenshot contract (mahler#723).** Runtime policy comes only from
  operator `[projects.<name>]`, inheriting `[defaults]`; no new project.toml
  loader. The repo may describe `screenshot` beside `preview` in its descriptive
  `.mahler/project.toml`. `screenshot = ""` disables capture, including an inherited
  command. `screenshot_environment = ""` has no implicit target: an environment
  must be explicitly named before capture. Never assume prod.
  `screenshot_preview_non_personal` is a strict boolean, default false.
  `screenshot_timeout_seconds` is an integer from 1–60, default 45.
  `screenshot_path` is a list of operator-owned absolute executable directories,
  default empty, inherited from defaults with project overrides (including `[]`).
  Reject relative, empty, NUL-containing or colon-separated entries. Child PATH
  contains resolved configured directories, then `/opt/homebrew/bin`,
  `/usr/local/bin`, then `os.defpath`; never inherit the daemon PATH.
  Refuse configured directories resolving inside the exact PR worktree, including
  symlink aliases. Operators must keep these directories and their dependencies
  trusted and outside project checkouts; capture failure remains advisory.
  - **Execution contract (mahler#724):** verify an existing exact PR-head worktree,
    but never execute PR-controlled scripts with conductor privileges. `screenshot`
    is an absolute path to an operator-installed executable, without shell syntax
    or arguments. Resolve symlinks and refuse executables in Git checkouts.
    Install its browser dependencies outside project checkouts; the trusted tool
    must not load code, configuration or dependencies from PR worktrees. Run it
    in a fresh temporary directory with a minimal environment and temporary
    HOME/profile, not the conductor's credentials or personal configuration.
    This is a trusted-tool boundary, not a sandbox for arbitrary project code.
    Mahler remains standard library only. Supply `MAHLER_SCREENSHOT_URL` (preview
    URL for the named environment), `MAHLER_SCREENSHOT_DIR` (fresh output directory),
    `MAHLER_SCREENSHOT_PROFILE_DIR` (fresh temporary browser profile directory),
    `MAHLER_SCREENSHOT_SHA` (full PR-head SHA) and `MAHLER_SCREENSHOT_PR` (PR number).
    Use headless Chromium with a fresh temporary profile/context. Never use real
    Chrome, extensions, saved cookies or personal authentication state.
  - **Output:** write `manifest.json` as
    `{"version":1,"sha":"<head>","screenshots":[{"route":"/sign-in","file":"sign-in.png"}]}`.
    Require matching SHA, integer version 1, 1–10 unique relative `.png` filenames
    (case-insensitively unique), path-only route labels beginning with `/`, no
    query or fragment, and PNG signatures. Nested relative file paths are allowed.
    Bound the manifest to 64 KiB, each PNG to 2 MiB and all PNGs to 20 MiB,
    inclusive. Reject absolute paths, traversal, symlinks, non-regular/missing
    files, malformed JSON (including duplicate fields), duplicate files, invalid
    versions and oversized output. Treat all command output as untrusted; copy
    only validated bytes and retain only defined manifest fields.
  - **Persistence:** `mahler.screenshots.store` atomically publishes private
    `MAHLER_HOME/screenshots/<project>/<PR>/<head>/` artifacts (directories 0700,
    files 0600); `lookup` validates them again. Existing heads are immutable.
    Files survive source/worktree cleanup. Manifest `sha` always identifies the
    capture head; the runtime caller records lifecycle metadata and the later
    squash-merge SHA separately in ledger KV, without a schema migration.
  - **Privacy and result:** unless non-personal is explicitly true, PNGs and
    route details remain local for console display only; the reviewer and PR
    receive generic status only. True permits a publication attempt, not an
    assurance of safety or delivery. Screenshots are advisory evidence, never a
    UAT pass or merge gate. Disabled/missing environment or unavailable preview,
    browser or command means unavailable; timeout, nonzero exit or invalid output
    means failed. Neither is success, and neither blocks merge. Capture runs once
    per head after acceptable CI and before review, enforces the finite timeout,
    and kills/reaps its process group. Delivery follows (mahler#725): only when
    `screenshot_preview_non_personal` is exactly true (public, private and unknown
    repository visibility are treated alike) does Mahler publish PNGs and the manifest
    to `pr-<number>/<head>/` on a dedicated orphan `mahler-screenshots` branch in the
    same repository, using the Git Database API with the project's existing GitHub
    identity and a non-force ref update. It never writes the PR branch, base, releases
    or tags. One marked comment per PR names the captured head and links the immutable
    artifact-commit URLs (links, not attachments); failures and restricted captures get
    only generic text. The comment is edited only while the PR still points at that
    head. Review context for the same head gets durable links and validated local image
    paths, framed as observations rather than proof; restricted captures get a generic
    local-only line. Records persist in ledger KV, so ticks and restarts reuse them;
    attempts are bounded and no failure blocks review or merge. At merge the final head
    is stored beside the squash-merge SHA (`screenshot-final:<project>#<n>`), never
    equated with it. Tradeoff: binary history on the artifact branch is retained
    indefinitely in this first version; cleanup is out of scope.
- **Trust but verify** (made concrete by D18 and D10). An agent's "done" is a claim.
  Confirmed merges enter `shipped`; accepted post-merge evidence moves them to `done`.
  As shipped, the conductor's gates are green CI and, for qualifying items, the
  independent review below, then the post-merge check (mahler#740-#748): deploy/live
  identity plus configured smoke, bounded by a timeout that counts as failure, never
  a pass. The console's "What changed" shows deploying / live / deploy failed from the
  durable check row, with no pass control; a failure links its single remediation bug
  (D11 enforced, live proofs in `docs/post-merge-validation.md`). Projects without a
  feasible contract complete after 14 quiet days.
  On failure, Mahler feeds the failing log tail (generalised from
  `ci-wait.sh`) back to the live run. If the run has ended, it starts a fix run from the
  handoff. Attempts are capped.
- **Local first, CI second.** The Mac mini runs Xcode, Gradle and emulator checks locally.
  That's fast and free, and GitHub's macOS minutes count 10× against private-repo allowances.
  GitHub Actions stays authoritative for web and Linux jobs. A self-hosted runner is a Phase 6
  decision.
- **Eyes for agents.** Playwright screenshots of preview URLs for web. An Android emulator
  plus `adb` screencaps (Maestro flows later).
- **GUI-driving work uses the desktop gate** (D40). macOS UI is also verified by headless tests
  (package tests, plus offscreen SwiftUI snapshot rendering if a spike shows it works while
  the screen is locked) and optional reports from ordinary use. That's what phish-in-app already learned the hard way
  (D208).
- **Review by a different platform** (shipped, mahler#395; `recipes/review.md`). Before merge,
  a short review run on a *different*
  platform than the builder. Free tiers are preferred; Claude is used when an item touches
  data or migrations, or the free tiers are exhausted. This is where the BACKLOG's
  **adversarial cross-product review** plugs in (ROADMAP Phase 7). It's agent review, not a
  human gate. Automatic risk preference waits up to six hours from the first
  blocked Claude observation (mahler#911), durably scoped to project/issue/PR/head.
  Claude returning remains preferred; after six hours normal routing may choose an
  independent tier-2+ reviewer. Builder/repeat-reviewer slot exclusions bypass the
  preference immediately. So does a `needs:gh-read` item when `claude` does not declare
  `reads_github`: it goes straight to a tier-2+ reviewer that does.
  Global concurrency alone does not start the clock.
  Unknown or missing Claude is probed each tick without an early owner escalation;
  known retries are capped at the preference deadline. Failed launches retain the
  clock; successful fallback records durable reviewer/reason/wait evidence. Explicit
  pins, account permissions, quota gates and independent review remain unchanged.
- **Review convergence** (mahler#679): `review_green_rounds` is a positive integer,
  default 2 in `[defaults]`, overridable per project. Round N is inclusive. A round is
  one distinct PR head with green CI (or no configured checks) and a usable completed
  review. PR-scoped KV evidence survives restart and manual re-ship; duplicate verdicts,
  retries and alternate reviewers on the same head do not increment it. A new PR has
  a separate window. Red/pending CI and stale/missing verdicts cannot qualify a head.
  Reviewers receive the round, threshold and prior classified evidence; earlier fixes
  come first. At/after N only new substantiated blockers or still-reproducible unresolved
  blockers fail. Fixed findings require new evidence to be raised again. Compare finding
  identity and evidence, not filenames alone. Two disjoint-file transitions remain a
  scope-drift signal (overlap resets it, missing locations are inconclusive), never an
  automatic `needs_you` pause. Nonblockers file linked follow-up issues through retryable
  intake before merge, with their classification reason in PR evidence. Security, data
  loss, regressions and unsatisfied acceptance checks retain the normal bounded fix flow.
  Current-head independent review, fresh CI and merge/base safety gates remain required.
  **Conductor disposition (mahler#895).** At inclusive N, an incoming scope/spec blocker
  becomes a follow-up when structured independent-review evidence references an earlier
  green head's exact criterion and scenario in the same file (ignoring moved line numbers),
  demonstrates the earlier blocker is fixed, cites passing named acceptance tests, and
  identifies a new scenario outside those tests. Broad negative criteria are bounded by
  the stated acceptance tests. No substring or file-overlap-only inference is used.
  Unresolved defects, named acceptance failures, regressions of first-fix tests, demonstrated
  behavior regressions, security and normal-flow data loss remain blocking; protected
  relation evidence names a source location, test and concrete result. Missing or invalid
  evidence never authorizes demotion. Legacy reviews retain their meaning.
  Original findings/verdicts and effective dispositions/reasons remain separate in existing
  KV records, survive restarts and appear in subsequent review context. The gate applies
  dispositions after head/CI validation and before fix/design routing; mixed reviews fix
  remaining blockers. Demoted findings must complete durable follow-up creation and PR
  linking before entry to the normal merge gate. The disjoint-file design path is unchanged.
- **Design pass for non-converging reviews** (mahler#715, mahler#1179): at or after the
  `review_green_rounds` threshold, non-converging blocking reviews replace serial local
  patching with exactly one plan-only `design` run before exhausting attempts. This applies
  to disjoint-location scope drift (`reviewdrift`) and to persistent same-file blocking
  findings that cannot be demoted (e.g. behavior, security, or unverified edge cases) before
  the item fails.
  - **State transition and routing:** routed via `routing.plan`. If no planning platform
    is currently available, the conductor records a design capacity wait rather than
    launching a fix run. A design run already active or completed for the same
    PR/head/evidence window is excluded; repeated ticks, restarts, duplicate verdicts,
    alternate same-head reviewers, and manual re-ship cannot start a second design run.
  - **Plan consumption (`fix`):** a durable `fix` design result starts exactly one normal
    fix run with the complete ordered finite plan in its handoff. That plan is consumed
    idempotently even at the attempt ceiling; the subsequent head is independently reviewed.
  - **Follow-up merge path (`followups`):** an acceptable `followups` design result
    ingests findings through deduplicated follow-up intake, posts classification evidence
    to the PR, and permits merge only after follow-up filing, current-head review, fresh
    green CI, and merge/base safety gates pass.
  - **Protected blockers:** security, an unsatisfied Done-when criterion, and silent
    unrecoverable normal-flow data loss can never enter the design follow-up merge path
    and remain on the bounded fix path.
  - **Reset bounds:** overlapping findings reset disjoint-drift tracking and remain in the
    normal fix flow until attempt exhaustion, missing locations remain inconclusive, and a
    new PR starts a fresh convergence and design window.
- **Review has a blocking bar** (mahler#499). Only a *realistic* scenario with a real
  consequence (a broken "Done when" item, a regression, data loss, unrecoverable state) or
  any security issue blocks a merge. Contrived edge cases, hardening and heuristic misses on
  unusual input are notes posted on a pass. Re-reviews check the previous blockers were
  fixed before hunting in unchanged code. Why: an adversarial reviewer with no bar can
  always construct one more breaking input, so heuristic features never converged (mahler#474
  and #423 each burned three build/fix/review cycles on a fresh edge case every round).
  Raising `max_attempts` would only have spent more quota reaching the same end.
- **Project operating context for review** (mahler#713): `review_context` is a string
  inherited from `[defaults]`, with `[projects.<name>]` replacing it verbatim. Its
  built-in value is "Personal project: a single user owns and controls all devices
  and upgrades them together." An explicit empty string clears inherited assumptions;
  non-string values fail configuration validation. Set an override for shared or
  independently upgraded apps; account and repository names imply no topology.
  Every independent-review start receives the effective context. Under the personal
  context, loss requiring mixed-version clients, staggered upgrades/rollouts or
  multiple users is a follow-up unless evidence demonstrates silent, unrecoverable
  loss in the normal single-user flow. Security defects and demonstrated normal-flow
  data loss remain blockers. Issue acceptance criteria, classified finding schema,
  review routing and merge/CI gates are unchanged.
- **Classified review intake** (mahler#678): REVIEW-PASS/REVIEW-FAIL accept a
  single-line JSON `findings` object, with each finding's severity (`blocking` or
  `follow-up`), category, location, scenario/evidence and consequence. Scope/spec
  blockers must quote an exact Done-when line (any issue-body line when there is no
  `## Done when` heading); reviewers must not contradict it. An unmatched quote
  demotes only that finding to follow-up; it never turns a declared blocker into a PASS.
  Only still-reproducible blockers enter fix handoffs. Mixed results retain both
  classes by review run and head in ledger KV; legacy pass notes and fail text
  remain supported. Malformed or inconsistent payloads require another review.
  Once the current head passes review and CI, the conductor files retained
  actionable follow-ups in the source repository with normal inbox/type/priority
  and configured scope labels, source issue/PR links and review evidence. These
  independent issues have no Part-of or Depends-on relationship. Stable finding
  markers, remote lookup including closed issues, and saved URLs recover retries
  and restarts, including creation before a lost local write. Filing failures
  keep merge pending without spending fix attempts; PR comments retain the links.
  Dry-run never files. Fixed findings and historical legacy notes are not backfilled.
- **Runtime signals later:** post-deploy error capture (Vercel logs, a tiny error endpoint,
  or Sentry's free tier) becomes issues automatically.

### D12 — Safety: checkpoints, rollback, data, backups

**Current state (2026-11-27):** the data rules below preserve the safety target.
`mahler/backup.py` ships configured PostgreSQL backups and verified ledger backups,
not D1 exports, staging seeding, mandatory pre-deploy receipts or unattended
restore drills. Offsite coverage and the example disk path are historical machine
observations. Console revert PRs are shipped; platform rollback remains planned.

**Code is always reversible.**

- Every change is one squash-merge linked to its issue.
- **Undo** in the console opens a revert PR and sends it through normal CI-gated conductor
  shipping. A GitHub comment command and platform-specific rollback/redeploy remain planned.
- Each platform's rollback is recorded in `project.toml`:
  - Vercel: promote the previous deployment
  - Cloudflare: `wrangler rollback`
  - Android: the previous APK stays installable from GitHub Releases
  - macOS: the previous release via the Sparkle appcast or GitHub Release
- Unmerged `mahler/*` branches are never deleted for 14 days.
- **File-path rules** (`BLOCKED_PATHS`, mahler#2071) are rendered into each CLI's own deny
  rules where it has them. Like the command rules they catch accidents; they are not
  containment, since a shell command, a symlink or an unsupported CLI can bypass them.
  Coverage per kind: [docs/security/file-blocking-coverage.md](docs/security/file-blocking-coverage.md).

**Data is the part that isn't reversible, so it gets the hard rules:**

1. **Inventory.** At onboarding, each project's `[data]` section lists every persistent store
   with backup and restore commands. Examples: groundwork's Neon Postgres, phish-in-app's
   Cloudflare D1 sync DB, mental-jukebox's local SQLite and tokens, on-device Room databases.
2. **Nightly backups** run as Mahler jobs, not agents:
   - `pg_dump`, `wrangler d1 export`, `sqlite3 .backup`
   - written to `/Volumes/ExtSSD160/mahler-backups/`, which Backblaze already covers offsite
   - retention: 14 daily, 8 weekly, 12 monthly
   - platform-native point-in-time restore (Neon, D1 Time Travel) on top, with each retention
     window confirmed at onboarding
   - a **restore drill** runs monthly per store; an untested backup doesn't count
3. **Backup receipt before risky deploys.** If a PR touches migrations, schema or
   data-writing scripts, Mahler takes a fresh backup and proves it restores before it lets the
   deploy proceed. Mahler enforces this, not the agent's good intentions.
4. **Migrations** are forward-only and tested against a copy of real data. groundwork already
   has Neon preview branches; D1 gets a restored copy. On-device DB migrations need migration
   tests (phish-in-app's Room section already demands this).
5. **Guardrail hooks** are a safety net, not the plan:
   - the Claude `PreToolUse` denylist, and agy permission rules
   - blocked: destructive SQL against production connections, `wrangler d1 execute --remote`
     with DROP/DELETE/TRUNCATE, `rm -rf` outside the worktree, force-push to the default
     branch, `gh repo delete`, `gh release delete`, and touching `~/.ssh` or the keychain
   - **per-platform launch-flag deny coverage** (mahler#77): `platforms.DENY_STEMS` (force
     pushes and ref deletes, `--mirror`, history rewrites, `git reset --hard`,
     `gh repo delete`/`archive`, `gh release delete`/`issue delete`, `rm -rf/-fr /` and `~`)
     is rendered per CLI — Claude gets `--disallowedTools` (`CLAUDE_DENY`), Copilot gets
     `--deny-tool` (`COPILOT_DENY`; denials beat `--allow-all-tools` per `copilot help
     permissions`). **Known, accepted gaps — no deny-list flag exists:** agy, cline,
     codex, kilo (comments at each argv builder; codex's execpolicy `.rules` is the
     possible future mechanism). All deny rules are prefix stems: they catch accidents,
     not a determined agent (`git push origin :branch`, reordered flags) — branch
     protection and the lease pre-push hook remain the real fence.
6. **Secrets** come from the Keychain or untracked `.env` files. They are never put in prompts,
   issues, ntfy or logs.

**Blast-radius limits:**

- global concurrency 3, per project 2, per platform set by quota
- a 60-minute wall clock per run
- 3 attempts per item, then `needs-you`
- **Pause all** (console, `mahler pause`)
- per-project opt-in (as in dispatch)

**Machine backups** (updated 2026-09-12, after you re-included `scripts/` in Time Machine):

- **GitHub** holds everything committed and pushed. Runs commit locally; the conductor snapshots and pushes their branches (D18).
- **Time Machine** now includes `/Volumes/ExtSSD160/scripts`: fast local restore of files.
- **Backblaze** (continuous, offsite) covers the whole SSD, including gitignored files,
  local databases and non-git folders.
- **Hosted databases are covered by none of those.** That's the job of `mahler/backup.py`,
  built 2026-09-12:
  - a nightly `pg_dump --format=custom` per declared store, verified with
    `pg_restore --list`
  - kept 14 daily / 8 weekly / 12 monthly, in `/Volumes/ExtSSD160/mahler-backups/`
    (files 0600), which Time Machine and Backblaze then copy
  - credentials read from the project's env file at run time and passed as `PG*`
    environment variables, never on a command line or in a log
  - a failure pings you, then retries hourly
  - it's a Mahler job, not an agent, so agents never need production credentials to
    make backups happen
- `mahler.db` is copied nightly with `.backup` into the backups folder.
- **Mahler's own disk is bounded** (mahler#1386). Each ledger copy is the whole database,
  so its copies keep 5 daily and 4 weekly (`[backup] keep_*`), in `[backup] dir`. Point that
  at the SSD and copies the policy keeps move there from `~/.mahler/backups/mahler` on the
  next night. Only after that night's verified copy does the tick compact and `VACUUM`
  the live ledger. Per-run folders (`[storage] runs_dir`, default `~/.mahler/runs`) go
  after `janitor.retention_days` once the run has ended and its item is done or shipped. Their
  evidence is already in the run-history index. Capacity history stores each distinct
  platform snapshot once, compressed.

### D13 — Autonomy

- **Everything sorted is fair game** (your answer). The sorting run makes an item `ready`
  unless it hits a question only you can answer. Then the item goes to `needs-you` with that
  specific question, and you get a ping.
- **Default tier for every project: `autonomous`.** Merge on green verify + review, deploy or
  release to your devices, automated evidence and optional failure reports afterwards. You confirmed no app has users besides you, so
  phish-in-app's `gated` setting (premised on "ships to real users") is lifted when it
  onboards. Its manual beta → production *promotion* goes too (D16), but its test
  *environment* stays.
- A `gated` tier remains available per project, since you said it "depends on the project."
- **What always pauses:**
  - product decisions only you can make
  - anything needing your credentials, payment or a new account
  - a destructive data operation beyond the guardrails
  - three failed attempts
  - Conductor-side waits (CI red repo-wide, capacity, GitHub, setup…) are **not** on
    this list: they use `waiting` (D52).
- **Local apps** (e.g. mental-jukebox runs from its checkout): "deploy" means Mahler
  fast-forwards the primary checkout, but only when it's clean and has no lease. Otherwise it
  pings you.

  The janitor performs this only for a clean checkout on its configured base branch, with no
  rebase/merge/cherry-pick in progress and only when the fetched base is a strict descendant.

### D14 — Stack and runtime
**Status:** Amended by D47 (2026-10-20): Agent GitHub access uses scoped identity where required.
**Status:** Amended by D10 (2026-10-06): Manual UAT authoring is no longer a shipment role.
**Status:** Amended by D27 (2026-09-15): The console uses the standard library instead of FastAPI and HTMX.
**Status:** Amended by D26 (2026-09-13): Project and GitHub identities can be selected separately.
**Status:** Amended by D25 (2026-09-13): GitHub identities are bound to project accounts.

The control plane remains standard library.
The optional `sdk_runner/` has separately installed dependencies (D41/D43).
Source checkout paths are examples, not requirements.

- **Hub:** an always-on Mac. The canonical installation is the Mac mini; D24 adds remote lease
  coordination for an explicitly shared project without replicating the scheduler database.
- **Language:** Python 3.14+, the version the Mac mini runs and CI tests. Dependencies would
  be pinned with `uv`; so far none are needed (the console is standard library, D27), and
  the MCP SDK is the likely first.
- **Components:**
  - web: server-rendered HTML with minimal JavaScript, phone-friendly — standard
    library, not the FastAPI + HTMX first planned here (D27)
  - database: SQLite, WAL
  - MCP: a minimal standard-library JSON-RPC server over stdio; an SDK/HTTP transport is future work
  - GitHub: `gh` / REST with project-bound CLI, App or PAT identity; required scoped identities fail closed
  - notifications: HTTP POST to ntfy
- **Processes:** a launchd job invokes one exception-safe tick every 60 seconds. Sync,
  watchdog, finalization, shipping, maintenance, quota work, and scheduling are ordered passes
  within that tick. The optional console runs as a separate `launchd` service. Backups,
  cleanup, and the digest are cadence-gated from ticks.

  One detached agent process per run, started by `runner.launch` (its output goes to
  `runs/<id>/`). It does not supervise itself: the tick's watchdog heartbeats it, enforces the
  idle and wall-clock limits, and delivers yields.
- **Paths:**
  - code: `~/Mahler`
  - state: `~/.mahler/` (db, `runs/<id>/`, usage sidecars, logs)
  - worktrees: `~/.mahler/worktrees/<project>/<issue>-run<id>` by default, or the project's
    `worktree_root`; fallback verification (D18) adds a temporary `<issue>-run<id>-verify`.
    The original plan put them at
    `/Volumes/ExtSSD160/.mahler-worktrees/<project>/<issue>-<run>` (same volume as the
    repos, excluded from Backblaze); use `worktree_root` for that layout.
  - config: `~/.mahler/config.toml` (platforms, thresholds, caps) and per-repo
    `.mahler/project.toml` (verify, data, release), checked in so agents can read it
- **Recipes** (after Gas City's formulas): the shipped agent roles are `sort`, `build`,
  `fix` and `review`, plus the manually triggered `console_walkthrough`. Releases are
  conductor code (D31), not a recipe.

### D16 — Environments: testing never touches your real data

Release gating and data isolation are separate questions. Mahler drops the first (no manual
promotion) but keeps the second wherever testing would pollute real use.

- Each project's `project.toml` declares `[environments]`: `prod` (your daily use) and, where
  needed, `staging`. Staging means separate backend resources, like a Worker environment, its
  own D1/Neon database or branch, and its own API keys. It also means a **side-by-side
  install** where the platform allows it: a different Android `applicationId` suffix and a
  different macOS bundle id, so the test app and the real app coexist on your devices.
- **Agents' automated tests and exploratory test builds always run against staging.** Merges ship to
  prod automatically, with no promotion step.
- **Staging is seeded from the latest prod backup** (D12). So you test against realistic data
  without writing into the real thing, and every seed is also a free restore drill.
- **Couch Tour** (your call, 2026-09-12): a single release channel, with no beta → production
  promotion. But a staging sync backend and a separately-installed test app, so exploratory listening
  never lands in your real listening history.
- Projects where testing can't pollute anything (a read-only script, a static page) just
  declare `prod`.

### D17 — Self-hosting: Mahler builds Mahler

Mahler's own repo is its first managed project (ROADMAP Phase B). A conductor that edits
itself needs a stable place to stand:

- The daemon runs from its own clone at `~/.mahler/app`, **never** from `~/Mahler` (where
  sessions and agents work). The clone is pinned to a **known-good** commit.
- A tiny, rarely-changing launcher script (`~/.mahler/bin/mahler-launcher`, installed by
  copying it, not run from the updating tree) does four things:
  1. runs the tick
  2. advances `~/.mahler/app` to the new `origin/main` only when CI on that commit is green,
     and the unit tests pass in the clone
  3. records the new known-good after a clean tick
  4. rolls back to the previous known-good, and pings you, after two consecutive crashed
     ticks
- Mahler's own repo runs with `max_parallel = 1`, so changes to the conductor land one at a
  time.
- The bootstrap is **Python standard library only**, like thread and dispatch. The MCP
  server may bring the first `uv`-managed dependency; the console doesn't need one (D27).

Launch failures have a separate persistent circuit breaker (mahler#411), because a
caught exception does not crash the tick. The same normalized exception on two
distinct items without an intervening successful launch pauses all new launches
and sends one high-priority notification. Three matching failures in one project
since its last successful launch pause that project and send a normal-priority
notification; successes elsewhere do not erase that project's failure history.
The global threshold takes precedence when both apply. Breakers permit one
normally routed, leased canary attempt every 30 minutes. A successful launch
clears the global breaker and its own project's breaker, with recovery pings.
Other projects' breakers remain held. State and the last 50 failures live in
ledger KV, so restarting the tick does not reset the hold.

A narrow project-clone exception (mahler#1887) keeps clone outages from consuming
item retries: a clone-config preflight error immediately holds that project; matching
normalized clone-fetch Git errors on two distinct items promote to a project incident
and discount only matching provisional item launch counts. Failed canaries do not
charge item attempts or park items. Other projects' successes leave the incident
intact; a successful project launch clears it. Generic platform/prompt errors retain
the global policy above.

Before launch fetch and dependency-vetting fetch, preflight inspects the explicit
primary `.git/config` outside repository discovery, clearing inherited Git location
overrides while preserving project credentials. Automatic repair removes only one
explicit `core.worktree` pointing to a missing directory outside the primary checkout,
with explicit `core.bare=false`, using Git's config-file lock. A successful removal
emits one path-free `clone_config_repaired` event. Healthy configurations and existing
external worktrees are unchanged; bare and `.git`-file layouts are excluded. Symlinked
configs, includes, duplicate values, malformed/unreadable config, and failed writes
are not rewritten blindly and hold the project with an actionable diagnostic.
Dependency vetting stays closed on preflight failure and retries its existing wait.
Review baselines use disposable local clones with independent metadata, never Git
environment redirects to shared metadata.

Successful launches also atomically record the running app's full SHA in
`$MAHLER_HOME/launch_ok` (default `~/.mahler/launch_ok`), independently of clean
ticks advancing `known_good` (mahler#425). A global breaker makes the tick exit 3
only when that launch-proven SHA exists and differs from HEAD; project breakers
do not change the exit code. Exit 3 immediately rolls back to `launch_ok` without
advancing `known_good`. Every runtime rollback records the rejected SHA in
`bad_sha`; self-update skips that exact commit even with green CI and tests.
A newer `origin/main` remains eligible for the normal update checks. The launcher
is still hand-installed: re-run `launcher/install.sh` to activate these changes.

### D18 — Agents build; the conductor ships
**Status:** Amended (2026-12-23, mahler#2411): CI that GitHub refuses to start for billing reasons waits without a charge, a fix run or a repo-wide blocker.
**Status:** Amended (2026-12-23, mahler#2350): the conductor also files the issue drafts a build or fix run leaves in its run directory.
**Status:** Amended (2026-12-23, mahler#2362): the missing-STATUS fallback verifies a clean checkout of the saved commit, and a verify command that changes tracked files doesn't count as green.
**Status:** Amended (2026-12-23, mahler#2348): a confirmed CI-RETRY whose rerun GitHub refuses (403) is not charged; one empty commit per head starts fresh CI, or the item waits.
**Status:** Amended (2026-12-23, mahler#2329): parent-verification no-change claims get fresh review on a changed base, `/mahler go` clears rejected claims, and parked verification claims recover once after a base move.

This amends D9's universal handoff model.
Decided 2026-09-12, after weak free models kept finishing the code and then dropping the tail
of the build recipe. Gemini skipped the PR and STATUS steps on groundwork#81 (run 17). Cline
on mahler#8 (run 23) pushed working commits, then ended on "Now opening the PR:".

- **A run does one job that needs judgment,** then ends:
  - **build:** implement, run `verify`, commit locally, then end with `STATUS: DONE <one-line
    summary>`. `NEEDS-YOU` and `BLOCKED` stay; finalization snapshots and pushes the branch.
  - **fix:** CI failed on the PR; the run gets the failing log tail and starts from the branch.
  - **review:** D11's independent review by a different platform (shipped, mahler#395).
- **Mahler does the mechanical steps in code** (Principle 7). It pushes the branch, then opens
  the PR with `Fixes #N`, the agent's summary and the issue's "Needs a human to check" list.
  It watches CI across ticks, checks the lease, squash-merges, deletes the branch and comments
  on the issue. These steps need no model, cost no tokens and can't be forgotten.
- **Fix-push comment on the PR.** When the conductor pushes a fix run's commits to an existing PR, it leaves a comment explaining the fix run, its platform, what triggered it (the failing check name, review findings, or merge conflicts), the run's one-line STATUS summary, the commit range pushed and files touched, and the exact `git revert --no-edit <old head>..<new head>` command to undo it if needed, noting that `/mahler park` or `/mahler stop` halts further runs.
- **Not more agents.** A separate "PR agent" would be the same failure mode aimed at work
  that needs no judgment.
- **A missing STATUS line isn't the end of the story.** If the branch has commits ahead of
  base and the project's `verify` passes when Mahler runs it, the build counts as done. The PR
  goes up with a note that the agent didn't confirm it had finished; CI and review decide
  from there. Mahler verifies the exact commit it saved, in a throwaway checkout beside the
  run's worktree, prepared with the project's `link` files and `setup` command like any new
  worktree. A pass there counts only if the tracked files still match that commit afterwards:
  a command that fixes its own input would vouch for a commit that lacks the fix
  (mahler#2362). Work that never reached a saved ref can't be verified this way. Saved work
  plus final words about verification in progress also permits fallback for an unchanged
  replayed HEAD. If verification cannot confirm green, that missing-STATUS run waits without
  an attempt charge (D52), preserving the work for retry; ordinary dead runs without
  verification evidence still fail (mahler#1754).
- Red CI first gets one durable failed-job rerun allowance per project/issue/PR/head
  when the exact Actions workflow/job succeeded at the actual target tip, or a current
  CI-triggered fix reports `STATUS: BLOCKED CI-RETRY <evidence>` with a clean,
  unchanged head. This is a retry heuristic, never merge evidence. The latter restores
  only that fix's attributed attempt/escalation charge once, under the lease fence;
  generic BLOCKED and exhausted allowances retain normal failure accounting.
  Requests are reserved durably before POST; uncertain responses/restarts reconcile
  run-attempt evidence without repeating requests. Old red results wait for the new
  attempt, bounded by the existing CI timeout. Green retains all review/merge gates.
  Terminal red after the rerun starts a `fix` run. `max_attempts` caps build and fix runs together, and escalation
  (D8) applies as before.
- **A refused rerun is not a failed rerun** (mahler#2348). When GitHub answers the rerun of a
  confirmed `CI-RETRY` with 403 (the project's identity lacks `Actions: write`), CI never ran
  again, so nothing is charged and no fix run starts on that head. The conductor pushes one
  empty commit per head to start fresh CI (`ship._push_empty_commit_for_rerun`). Before the
  push it records the new head's rerun allowance as spent, so red CI there is the real second
  failure: a normal, charged fix run whose own `CI-RETRY` is rejected. The checks that were red
  must report on the new head before it is judged, and review runs again. If the commit can't be
  pushed, or was already used for this head, the item waits (D52, cause `ci_rerun_refused`).
  Each resume, by backoff or by the owner, repeats the request once, and the wait keeps its
  original `since`. If someone reruns the jobs by hand, that result counts as usual. A
  rate-limit refusal is asked again later, without the empty commit or the wait. The first,
  unconfirmed rerun is unchanged: 403 there still starts a fix run, whose `CI-RETRY` is then
  covered by this rule.
- **Cancelled is not red** (mahler#1530). When every relevant bad check is `CANCELLED`
  (a retired `runs-on` image such as macos-14 after 2026-11-02, a runner that never came, an Actions outage or billing stop), there is no code to fix,
  so no fix run starts and no attempt is charged. The conductor reruns those Actions runs
  itself (`ship._ci_cancelled`, full `rerun`), `CANCELLED_RERUN_LIMIT` (2) times per head,
  reserved before each POST. Then it waits (D52, cause `ci_cancelled`); each wake allows one
  more rerun, and the wait keeps its original `since` across re-holds, so the 72h backstop
  still asks the owner. A cancelled check mixed with a real failure is ordinary red. It does
  not push an empty commit or close/reopen the PR to get a fresh run: if reruns of the same
  run keep getting cancelled, the cause is outside the repo, and those levers would only
  reset review on a new head or spam the PR.
- **Refused for billing is not red either** (mahler#2411). When a private repo's Actions
  allowance or spending limit runs out, GitHub reports each job as `failure` with no runner,
  no steps and a billing annotation. Only that full signature counts
  (`ci_failures.is_billing_stop`); a job that started is ordinary red. The item waits (D52,
  cause `ci_billing`) with no charge, no fix run and no rerun, and such a check never makes a
  "Repo-wide CI failure", nor does a job cancelled alongside it (mahler#2442). Mixed real and
  billing failures go to the normal fix path without rerunning or fetching whole-workflow logs
  that may contain the unstarted job. The owner gets
  one ping per project spell (`ci-billing:<project>`). A spell ends when a held PR's CI
  passes or really fails, or when a green or merged PR has an Actions job that
  started after the spell did and passed. Rechecks are 6 hours apart. After the next monthly
  reset (the 1st, UTC), or once the repo is public, the conductor reruns the refused runs once
  per head. GitHub accepts reruns only within 30 days of the first attempt; if it refuses, the
  owner is told once, with every PR still held. A rate limit is not a refusal and is asked
  again. A bot PR refused for billing gets no fix issue; the usual rebase onto a moved base
  gives it fresh CI. A refused push run on the default branch is not a post-merge failure
  (mahler#2442). This check comes before every rerun rule above: a billing stop on a confirmed
  flake's rerun, or on its empty commit (mahler#2348), is not the second real failure. Only a
  run that starts and fails after that is charged.
- **No-change build DONE** (mahler#716, #717). A clean worktree with zero commits
  ahead of the freshly fetched configured base supplies evidence; missing worktrees
  and Git/snapshot failures do not. The first claim enters independent review without
  a build-attempt charge or PR. A confirmed closed-unmerged recorded PR and its stale
  branch are cleared before this claim; open or merged PRs keep their existing ship path.
  The existing review role checks a detached exact base
  SHA, grading the issue/comments against source and available evidence, never presumed
  green CI. Claim-mode JSON on REVIEW-PASS/FAIL carries evidence and remaining manual
  checks, separately from ordinary classified PR reviews. Durable kv binds claim/run/
  epoch/base and completion operations. Base drift requires a fresh review; stale runs
  cannot decide. Missing reviewer capacity waits; inconclusive reviews are bounded by
  max_attempts. An evidenced failure charges one normal build retry with actionable
  findings. After rejection, same-base claims and claims from ordinary builds remain
  refused; a parent-verification claim on a different configured-base SHA enters a
  fresh independent review.
  An evidenced pass posts a deduplicated comment and closes only after GitHub confirms
  closure. Optional `human_checks` observations remain evidence, not UAT gates (#741).
  `pending_practices_checks` defers only finite matching proposal checks to the installed
  conductor scanner in an isolated checkout of the reviewed base, using project identity.
  Scanner gaps reject the claim; unknowns use bounded inconclusive retries. All unrelated
  acceptance criteria still require independent evidence. An explicit D13 `owner_question`
  becomes a persisted needs_you decision with one notification. Legacy passed manual/parked
  claims re-enter fresh independent review, excluding active runs and human leases.
  This path records no merge, release or shipping success. Builds retain DONE and report
  concrete evidence and explicit remaining manual steps.
- **Unchanged-head fix DONE** (mahler#706). One persisted allowance per project/issue/PR/head
  sends a completed, non-interrupted review-triggered fix back to independent review
  without another attempt or escalation charge. The original fix charge remains.
  Prefer a different reviewer when eligible; builder/latest-fixer slot independence is
  mandatory. Pending re-review survives capacity waits, launch failures and restarts.
  A fresh failure resumes normal accounting; another same-head DONE and the repeat-finding
  path cannot grant another allowance, even after re-shipping. Review history stays intact
  and this adds no distinct-head green round. Red-CI and base-conflict fixes are unchanged.
- Shorter recipes also mean fewer tokens on every run, and a smaller surface for the model to
  lose track of.
- **Sessions hand over too** (mahler#407, 2026-09-22). mahler#395 and groundwork#153 came
  from interactive sessions (Claude Code and Codex) and sat open all day. Neither was
  tracked by an item, so the ship pass never saw them. The docs made it worse: "push, the
  conductor opens the PR" was meant for runs, but sessions read it too. Now
  `mahler ship <project>#N [--pr X]` puts the item in `verifying` with its PR or branch
  recorded, adds `Fixes #N` if it's missing, and releases the session's lease, so the
  normal ship pass takes over. As a backstop, the ship pass pings once, every 15 min at
  most, for any open PR at least `unowned_pr_hours` old (default 2) that no item tracks.
  Drafts and bot branches are skipped.

**Exhausted review never ends in `failed` (mahler#1262).** At `max_attempts` (after the one
design pass), `ship._review_exhausted` takes three steps. (1) If every remaining blocking
finding is non-protected (Rule 6) and CI is green, it files the follow-ups and merges. (2)
Otherwise, once per item (kv `fresh-rebuild`), it closes the PR, saves the accumulated findings
in kv `rebuild-context` (rendered into the build prompt, cleared on ship), resets attempts and
escalation to the top eligible tier, and holds in `waiting`/`review_nonconvergent`. (3) If that
fresh cycle also exhausts, the item goes to `needs_you` with one question and the options
`merge with follow-ups | rethink issue`. The owner's exact answer `merge with follow-ups` (from the owner, with a PR still open) sets kv
`owner-followups`, returns the item to `verifying`, and the review gate then files the findings as
follow-ups and merges despite protected blockers; any other answer is a plain re-sort. If the PR
is closed but its branch cleanup fails, kv `fresh-rebuild-closing` lets `_closed_pr` finish the
rebuild on a later tick instead of counting the closure as a failed attempt. The local handoff
(allowance, findings, item reset, wait, marker removal) is one ledger transaction, so an
interruption rolls back to the pending marker and tracked PR and the next tick retries it whole.


### D19 — A change is in flight until it merges
**Status:** Amended (2026-12-24, mahler#2437): A mergeable PR that is only behind its base is updated in place whether or not it has a review pass, and a PR replaced by a rebuild is closed once its successor merges.
**Status:** Amended by D63 (2026-12-23): A fix or review that could launch now reserves a run slot ahead of new sorts and plan-checks.
**Status:** Amended (2026-12-20, mahler#2253): A verifying item waiting on its CI-blocker dependency no longer holds the in-flight gate against that dependency.

Decided 2026-09-12 (mahler#27). With `max_parallel = 1`, mahler#16, #20 and #8 still built
back to back with none of them merged, so each started on a `main` that was missing the
others. #8's run also resumed a branch saved 2½ hours earlier, 9 commits behind. Two of the
three had to be re-run. D6 had counted on "the later run rebases" at merge time, but D18 took
merging away from agents, and nobody took the rebase over.

Throughput counts merged changes, not finished runs. So:

- **Run capacity ends when execution ends** (mahler#486). Build, fix and review runs
  take a project slot; sorting and the conductor's PR watch lease do not. The conductor
  retains item ownership and fencing, and requests at most one merge per project per tick.
  Each later merge rechecks the current base. Interactive work still takes capacity.
  The separate in-flight build gate is unchanged: a `verifying` item counts against
  `max_parallel` for new builds until it merges or leaves that state.
  The earlier narrow exception (mahler#449) released capacity while a failed review or
  red CI waited for a fix platform; all idle conductor waits now release capacity.
  Its fix-wait timeout still moves the item to `needs_you` and pings after
  `verify_timeout_minutes` without a fix starting.
- **A dependency wait doesn't starve its dependency** (mahler#2253). A `verifying` item held
  on a recorded CI-blocker dependency (`blocked-deps`, still unmerged) does not hold the
  in-flight gate, or its area/file claims, against that dependency's build. Unrelated builds
  still wait. Once the dependency ships, the ship watch resumes the item by itself.
- **Every build starts on current base.** Resumed work is rebased onto `origin/<base>` at
  launch, and the run's branch is force-pushed to match. If the rebase doesn't apply cleanly,
  the old tip is kept on `mahler/snapshot/<n>-stale-run<id>`, the branch starts fresh from base,
  and the prompt points the agent at the old work. A branch left with nothing beyond base is
  deleted rather than pushed, because a PR head at base's tip reads as merged and would close
  the issue.
- **A PR that stops merging goes back.** If GitHub reports the PR `CONFLICTING`, the conductor
  returns the item to `ready`, with no attempt counted. If the rebuild's rebase applies, it
  updates the same PR. If not, dropping the branch closes that PR, and the conductor opens a
  new one.
- **Freshness before a new merge request** (mahler#239): re-read the PR's exact head,
  actual target and checks, then fetch the head and the current target tip in the configured
  checkout with the project's credentials, without switching branches or working files.
  Require `git merge-base --is-ancestor <base-tip> <checked-head>` to succeed. This is a
  conservative proof that the inspected head contains current base, not an inference about
  historical CI from today's `baseRefOid`, synthetic merge ref, or a first-seen KV value.
  Even successful synthetic-merge checks don't allow a merge if the head lacks current base.
  No configured checks remains acceptable, but still requires ancestry; it isn't green CI.
- **Behind is not a conflict** (mahler#2437). When a mergeable PR reaches the merge step
  without current base, the conductor merges the base into the PR's own branch and waits for
  fresh CI: no rebuild, no run, no attempt. If the base moves again meanwhile, the next green
  head is updated again, so there is at most one update per finished CI run. The update never
  grants a review and never makes a low-risk PR need one; a reviewed PR keeps its pass only if
  its patch is unchanged. If the old head had checks, the new one must report some before it
  can merge: an empty list right after the push means CI has not registered, not that there is
  none, and it ends in the normal CI timeout. A conflict found while updating takes the conflict path above, and a
  failed update waits on the same PR. Before this, a PR with no review pass was rebuilt every
  time main moved.
- **A replaced PR is closed.** A rebuild records the PR it leaves behind. Once a different PR
  has merged for that item, the conductor closes the old one with a link to the new one, unless
  another item now tracks it. A GitHub error there is logged and never affects the shipment;
  the 15-minute unowned-PR scan retries it.
- Changed head/target/check observations wait for the next tick's state machine.
  Missing metadata, fetch/API errors, shallow history and indeterminate ancestry wait with
  an actionable reason and the existing verification timeout, without consuming attempts.
- Re-check the lease after network work and pin each merge request with
  [`--match-head-commit`](https://cli.github.com/manual/gh_pr_merge) to the inspected SHA.
  **The base check and merge are not atomic.** An independent writer can advance the base
  after the final fetch; this narrows the window and detects visible drift, but cannot offer
  a server-side merge queue's atomic guarantee. Interactive sessions follow the same rule
  in CLAUDE.md. D28's `queue:` request deduplication, timeout and confirmed-merge polling
  remain separate; already requested heads don't enter the freshness rebuild path.
- Snapshot diffstats are measured from the merge base, so a stale branch no longer looks like
  it deletes everything that landed after it.

### D20 — Maintenance passes are triggered by time and shipped volume
**Status:** Amended (2026-12-09, mahler#2038): Maintenance uses a configurable in-flight limit and most-overdue ordering.

Each managed project may enable periodic reviews for security, code health, architecture drift,
test health, shipped-artifact gate coverage, token/quota hygiene, agent guidance, issue backlog pruning, correctness bugs, escaped-bug analysis, and
documentation accuracy/onboarding (`mahler/tick.py`'s `MAINTENANCE_TEXT`; the first six were the
original set). They default to a 30-day cadence and an early trigger after 20 merged PRs since
that pass was last filed, with a 14-day cooldown after filing. A project can disable maintenance
or select a subset of the eleven passes. The documentation pass compares README, commands,
examples, design/roadmap status, and operator/agent guidance with current code and CLI help,
then updates them through the normal issue → agent → conductor pipeline.

A change in any enabled base platform's configured default model also triggers
the agent `guidance` pass early (Claude's `build_model` / `sort_model`, other
platforms' `model`; synthetic `slot` variants are excluded). The first snapshot
establishes a baseline without triggering a pass. Later changes are recorded in
ledger `platform_default_models` and `platform_models_changed_at`; each project's
guidance filing checkpoint determines whether it still needs review. This trigger
respects the project's enabled passes, cooldown after a closed pass, and the
one-pass-in-flight rule. The issue asks agents to review and prune instructions
compensating for older models; successful filing resets the guidance checkpoint.

The default-on `gate-coverage` pass (mahler#614) inventories every shipped artifact
and target, then reports an evidence-backed artifacts × (`verify`, PR CI,
release-only) table. It inspects the effective operator verify command alongside
the repo contract, workflow triggers/conditions and called build scripts; each cell
cites commands and file/workflow paths or explains missing, unknown or inapplicable
coverage. Green library tests do not prove an app target compiles: couch-tour#402
missed the macOS app in both verify and PR CI. Compiling it only at release finds
failures too late to prevent merging them.

Each uncovered artifact/gate gap gets one deduplicated issue linked back to the audit
(reuse existing matching issues), with evidence, a proposed fix and an acceptance
check. The audit recommends changes; it does not modify workflows, build scripts or
verify commands, run release-only jobs, or edit `~/.mahler/config.toml`. Changing the
operator's verify command remains an owner decision. Repository fixes follow normal
issues and PRs. With no checkpoint this pass is immediately due, subject to the
existing one-pass-in-flight rule; an explicit project `maintenance.passes` list can
omit it. Reports explain project non-applicability.

The default-on `escapes` pass (mahler#613) reviews only bugs closed since the
previous escapes filing checkpoint through the current filing time. Its generated
brief fixes both UTC bounds before resetting the checkpoint; the first pass uses
one cadence window of history. It groups bugs by escape cause, assesses checks
already added, and files one mechanical-check proposal per uncovered class, citing
all source bugs. Existing adequate gate issues are linked instead of re-filed.
No qualifying bugs or gaps means a report without new issues. It shares the normal
D20 cadence, shipped-volume trigger, cooldown and one-pass-in-flight rule, and can
be omitted from `maintenance.passes`. Project-specific checks ship separately.

The broader `tests` pass also looks for fixtures hand-written to match the decoder
rather than recorded from the real upstream service, and for no scheduled check
that upstream API shapes still match (the couch-tour#405 contract-test gap).

Projects can also define their own recurring passes in the operator's configuration
(mahler#606), without modifying the eleven built-ins:

```toml
[projects.couch-tour.maintenance.custom.feature-parity]
title = "macOS/Android Feature-Parity Scan"
text = "Compare macOS and Android features and file actionable parity gaps."
```

Each custom entry requires non-empty string `title` and `text` fields. A key that
shadows a built-in, or an entry with missing, blank or wrongly typed fields, is
logged and skipped individually; valid entries and other projects remain usable.
A non-table `custom` value is likewise logged and skipped. Valid custom keys are
automatically appended to the effective `maintenance.passes`, with duplicates
removed and configured/built-in order preserved. `passes = []` selects only custom
passes; `enabled = false` disables all maintenance for the project.

Custom passes use the same project/pass checkpoints, cadence, merged-PR threshold,
cooldown, checkpoint reset, normalized exact-title deduplication and one-pass-in-flight
gate as built-ins. Issues contain the configured title and plain text body and carry
`type:chore`, `size:l`, `p2`, `pass:<key>` and any project scope label. Normal planning
and building, including D21 routing, still apply. Adding the project-specific entry
to the live configuration is an operator action; builds never edit daemon state.

The ledger owns one checkpoint per project and pass: `last_filed_at` plus `merged_since`. Every
conductor-confirmed shipped PR increments `merged_since` for the project's enabled passes. A pass
is due immediately before its first checkpoint, then when either the cadence has elapsed or its
merged-PR threshold is reached. Filing the maintenance issue resets the checkpoint. Merged-PR
volume is the throughput signal, not raw agent-run count, so the trigger follows work that
actually reached the project.

What the first night taught (2026-09-13): all six passes were due at once, so every project
filed six `size:l` audits in one tick. On `scope = "label"` projects they were filed without the
scope label, so Mahler never saw them (groundwork #104–#109), yet their checkpoints were reset. A
split pass stays a `parent` forever, so it never becomes due again. So: pass issues carry the
project's scope label; in-flight limits govern new passes; and a goal closes once all its sub-issues are done
(D21), which is what lets a pass recur.

The D20 maintenance queue counts only open items bearing
labels for built-in maintenance passes (`MAINTENANCE_TEXT`) or validated project custom
passes, plus items matching their normalized titles. Other labels, including `pass:verify`,
do not block maintenance. Due passes are tried most-overdue first: never-filed passes,
then oldest filing checkpoint, with configured order breaking ties. Projects may set
`maintenance.max_in_flight` to a positive integer; the default is 1. At most one new
pass is filed per project per tick, even when the limit is higher. The separate platform
and practices audit queues retain their own in-flight rules.

**Platform tier/capability assumptions get the same treatment, on their own track**
(mahler#206). Time estimates already self-calibrate (`ledger.calibrate_estimates()`, mahler#59),
but `config.py`'s per-platform `tier`/`max_size`/`min_size` are point-in-time judgment calls, and
nothing re-checks them as a provider's model quietly changes under the same CLI/account. This
isn't an entry in the eleven passes above — it's not about a managed project's codebase at
all, it's about Mahler's own config — so it lives in `platform_audit.py` and anchors its
checkpoint on one configured project's (default: `mahler`, since Mahler manages itself) merged-PR
throughput instead of every project's. It reuses the exact same checkpoint shape
(`last_filed_at`/`merged_since`, `Ledger.maintenance_due`) and the same at-most-one-pass-in-flight
discipline (a `pass:platform-audit` label sorts into the same `pass:*` check), so it can't crowd
the queue independently of the other eleven. Each tick it: greps `DESIGN.md` for a "verified
<date>" mention near each platform's name and flags any older than `stale_verified_days` (default
90) or missing entirely; and cross-checks `runs`/`events` for each platform's done-rate,
needs-you-rate, and how often the *item* it was working escalated a tier away from it
(`ship._red_ci`/`finalize.retry_or_fail` now record the platform in the `escalated` event's
detail for exactly this). It only files the finding as an issue — never changes `config.py`
itself, since re-ranking tiers is a judgment call, not a mechanical recalibration like time
estimates. Done-rate comparisons require overlapping size gates and at least
`inversion_min_runs` observed runs on each side (default 10). This avoids comparing
escalation-only siblings against platforms that never receive the same item sizes.
Done-rate, needs-you-rate, and tier comparisons count only runs that actually started;
`launch failed: …` and `not claimed` outcomes are reported separately as `Didn't start`
(mahler#430). The 2026-09-23 launch outage produced 7,306 failures from one conductor
bug (fixed by #410), moving apparent platform done-rates by 10–40× and blinding the
inversion check. Launch failures remain visible here and through the launch-health
circuit breaker, without being mistaken for capability evidence.

**Decision record (2026-09-25, mahler#469):** Keep every checked-in `tier`, `min_size`,
and `max_size` default unchanged. All `DESIGN.md` verification mentions were fresh at
11–13 days against the 90-day threshold, and no same-size comparison had at least 10
started runs on both sides with a done-rate gap of 15 points or more. Retired-name
outcomes support the current ladder where attribution is clear: `codex-work` (79.5% of
88 started runs) is consistent with its medium successor at tier 2, and `claude-work`
(86.4% of 22) with its medium successor at tier 3. The audit keeps those historical
names separate; ambiguous rename attribution must not become automatic aliasing. These
ledger outcomes do not advance any `verified <date>` annotation.

**Decision record (2026-09-27, mahler#517):** Retain every checked-in tier, size
gate, model pin, and routing default. The reported inversions reflect effective runtime
overrides and mixed account/project/task/model-era workloads: `agy-gemini` is already
tier 3 in `config.py`, although the report shows runtime tier 2, and
`work-codex-makastel-medium` is an account-specific derived slot. Aggregate done-rate
is an anomaly signal, not like-for-like evidence for changing escalation tiers. D33's
per-role/per-size first-attempt success and cost scorecard supplies routing evidence.
Kilo's observed models are dynamic choices behind `kilo/kilo-auto/free`; its missing
price remains an accepted unknown for that free aggregate route. Dominated rows cover
historical/base-slot observations or account-specific runtime variants, so they do not
justify a checked-in pin change. Measured routing ranks proven variants; pin changes
need attributable per-variant evidence.

The missing annotations on D33 synthetic variants were false positives. The audit now
follows their `slot` owner and then any D25 `from` chain to the root annotation, with
an entry's own annotation taking precedence. Unknown owners and cyclic provenance
remain missing evidence, without a misleading inheritance suffix. This corrects
attribution only: no live CLI/model verification was performed and no existing
verification date is advanced.

**Decision record (2026-09-28, mahler#559):** Keep every checked-in `tier`, `min_size`,
`max_size`, model pin, price, and routing default unchanged. All verification mentions
remain fresh (3–16 days old against the 90-day threshold), and this review did not
perform new live CLI, account, model, or quota verification, so no `DESIGN.md`
verification date is advanced. The two aggregate tier inversions repeat the runtime,
private-override, account, project, task, and model-era confounding already recorded in
mahler#517; they are not like-for-like repository evidence. Dominated rows likewise
describe historical base-slot or private account-variant observations, while D33's
per-role/per-size scorecard remains the routing authority.

The newly visible unpriced Cline pin, `z-ai/glm-5.3-flash`, remains explicitly unknown,
as does the dynamic `kilo/kilo-auto/free` aggregate. A free operator route is not
evidence of a zero API-equivalent list price; neither price is added or invented without
trustworthy list-price evidence. This is a documentation judgment only: no checked-in
tiers, size gates, model pins, prices, or routes change.

### D21 — Opus plans; the free tiers build what it planned
**Status:** Amended by D33 (2026-09-23): Planning candidates are measured with Opus as incumbent.

Decided 2026-09-13. The research agrees on the split and on its limits:

- **Planner/executor works when the plan is concrete.** Aider's architect/editor pairs set its
  benchmark records at a fraction of the cost, and Claude Code ships the same idea as `opusplan`.
  A weak planner hurts results more than a weak executor (PEAR, 2026).
- **Success falls with task length**, and sooner for weaker models (METR's time horizons). So
  pieces should fit the builder, not be as small as possible.
- **Splitting has a cost.** Pieces lose each other's context, and coordination multiplies
  tokens. In Mahler every piece also pays a sort, a worktree and setup, the agent reading the
  repo, a PR, CI and a merge, one after another (D19).

What the ledger showed: 99 sort runs against 51 builds, because every sub-issue was sorted
again, and some were split again. The first audits, meant for Opus, were planned by Gemini:
Opus was reached only through the size limits, and a config routing list left it out. Opus had
never run.

- **Planning is a route, not a side effect.** Goals (`type:goal`), maintenance passes (`pass:*`)
  and `size:l` items are sorted only by `routing.plan` (default: `claude-opus`). With no headroom
  (the weekly reserve, or the peak window, D22) they wait; they never fall back to a free tier.
  Plan-role runs remain exempt from `max_size`/`min_size`. Ordinary sort runs respect
  `max_size` when the item already has a size label, including during exploration;
  unlabelled items remain open to every sorter. `min_size` remains builder-only,
  and explicit pins still override size limits (mahler#604). Manually filed audits
  should carry `type:goal` or `pass:*` when Opus planning is intended: planning is
  selected by those labels (or `size:l`), never inferred from the title.
  Planning candidates are measured too (D33); Opus stays the incumbent until another
  planner proves good enough at lower cost.
- **The plan is the product.** A planning run writes into each sub-issue a `## Plan` (the files,
  the ordered steps, the test that proves it), a `## Done when`, and a size of `s` or `m`.
- **Planned sub-issues are born ready.** A new issue with `Part of #P`, where P is a `parent`,
  with a `## Plan`, a `## Done when` and a size of `s` or `m`, skips sorting. Sub-issues are never
  split again.
- **The smallest useful piece is one mergeable PR with its own test.** Don't split below it.
- **Opus builds only by escalation** (D8 rule 4, now built): two failed attempts on a tier move
  the item up a tier. Each platform has a `tier`: Cline and Kilo 1, agy-claude and Copilot 2,
  agy-gemini and Claude 3, Claude Opus 4. Fix runs never route to Opus by size alone.
- **Claude has low/medium/high slots.** `claude-low` selects Haiku for `size:s`, `claude`
  selects Sonnet through `size:m`, and `claude-opus` selects Opus for `size:l`; they are
  opt-in routing choices, not extra quota.
- **One Claude account, one run slot.** `claude-low`, `claude`, and `claude-opus` share the same 5-hour and
  weekly windows (there is no separate Opus window on Pro, and `--model opus` runs
  `claude-opus-5-5` inside the plan, not on overage; checked 2026-09-13). So they count together
  against `max_runs`, and an Opus run starts only below 5h 45%, leaving room to finish under the
  70% hard line. A planning run stopped halfway starts over, so this matters.
- **A goal closes when all its sub-issues are done.**

### D22 — Claude's peak window

Decided 2026-09-13 (your call). On weekdays from 5 to 11am Pacific (8am–2pm Eastern), Mahler
starts no Claude runs (`claude-low`, `claude`, `claude-opus`). Running work continues, and the hard lines still
apply. To override: `mahler peak --off [--for 2h]`, or pin an item to a Claude platform. The window
lives in `[claude_peak]` in the config, and can be switched off.

Why: from March 2026 Anthropic cut 5-hour limits in that window, and the Claude Usage menu-bar
app marks it with a flame. Reporting says the cut was lifted for Claude Code on Pro and Max on
2026-05-06, so the window may no longer cost more per token for Mahler's runs. It stays as a
headroom rule, because it's when you're most likely using Claude yourself. Revisit if the
evidence settles.

### D23 — Use it or lose it: burst before a Claude window resets
**Status:** Amended (2026-12-21, mahler#2302): Burst overrides can target Claude quota groups without changing other groups' normal bursts.
**Status:** Amended (2026-12-04, mahler#1927): Eligible API credits go before Claude subscriptions.

D23's burst order is otherwise unchanged. Eligible Team API credits (`api_credits` platforms on the pool's account, within the project's allowed accounts, pool state `ok`) now go immediately before the first Claude subscription (`kind == "claude"`, any account) for every role (build, fix, review, sort, plan) after measured ranking, D23 promotion and escalation filtering, whenever the pool is `ok`, not only near expiry. This is an authorized exception to route-list opt-in: an unpinned route containing a permitted Claude slot gains missing credits candidates just before it (also across a project's merged accounts). Routes with no Claude slot, pins, and omitted priority roles gain nothing; non-Claude candidates ahead of the first Claude stay ahead. Allowance, grant, credential, tier, hold and size gates remain authoritative; `claude-api` `max_size` is now `l`. Pool enablement and spending limits are unchanged.

Decided 2026-09-13 (your call). The reserve (D8) keeps Claude quota back for you. In the last
hours before a window resets, whatever is still in reserve expires unused. On 2026-09-13 the
weekly window stood at 81%, over the 70% soft line, so Claude sat idle until the reset on
2026-09-15 at 5am, while a queue of Opus planning waited.

- **The weekly burst.** In the last `weekly_lead_hours` (5) before the weekly window resets,
  every Claude line (weekly *and* 5-hour) rises to the burst lines: soft 90%, hard 97%. That
  covers midnight to 5am before the 5am reset. The 5-hour lines rise too, or a single session
  would cap the burst well short of the weekly remainder.
- **The session burst.** In the last `session_lead_minutes` (60) before the 5-hour window
  resets, the 5-hour lines rise to the burst lines, and the weekly lines don't. So leftover
  session quota turns into work, and the weekly reserve stays yours.
- **In a burst, Claude goes first among subscriptions and free tiers.** Claude platforms move ahead of the free tiers in
  `routing.build`, because their quota is the one expiring. Items waiting for Opus planning
  (D21) are served too, since the burst lines apply to `claude-opus` as well.
- **Never while you're using Claude.** No burst starts runs while you're active: an
  interactive Claude Code transcript outside Mahler's worktrees written in the last 20 minutes,
  or 5-hour usage that rose while no Mahler Claude run was live (that catches the Claude app on
  your phone or the web). The peak window (D22) still wins.
- **Runs keep their launch lines** (mahler#544). A Claude run launched in burst keeps
  those per-window limits until it ends, even after presence suppresses new starts,
  the window resets, or the burst closes. Higher current limits still apply. The
  burst hard line (97%), actual rate limits and paid-overage stops remain enforced.
- **Never into paid usage.** Burst lines stop below 100%. As a backstop, any run whose
  `rate_limit_event` reports `isUsingOverage: true` is stopped at once and Claude is marked
  exhausted until the reset. This applies at all times, not just in a burst.
- The burst needs a fresh usage sample with a known reset time. Unknown usage still counts as
  over the line (D8).
- `[burst]` in the config holds the lead times and lines, and `enabled = false` turns it off.
  `groups = []` targets all Claude quota groups; a non-empty `groups` list in
  `[burst_override.burst]` targets those named groups, while unlisted groups retain
  the base burst lead times, lines, and human quiet period.
- **Review/fix project-stall exception (mahler#1815).** A project may set
  `review_stall_hours` (default 2; finite and strictly positive) to define how long a
  current review/fix `capacity_wait` must continuously occupy all `max_parallel` verifying
  slots while the scheduler has a ready build held by its in-flight gate. After that interval,
  the conductor tries ordinary review/fix routing first, then may admit a fresh, measured
  quota state at or above its soft line but strictly below its effective hard line. Only that
  narrow fallback may spend reserved soft quota to restore a stalled project; the ordinary
  route order and D33 measured ranking still apply. Account, route, pin, approval, role,
  tier/size, peak/presence, busy-slot, project/model/auth hold, stale/unknown-usage,
  no-credit, hard-limit, and D11 reviewer-independence gates remain enforced. Runtime hard
  stops remain in force. If no launch succeeds, one actionable notification is sent per
  continuous project-stall episode. This is not a general quota escalation or a change to
  build, sort, or plan routing.

### D24 — One canonical lease table for a project shared across machines

Decided 2026-09-13 (mahler#151). D14's single-machine scheduler remains the default, but the
`mahler` project is deliberately worked by two independent Mahler installations: the Mac mini
and a work laptop. Two local SQLite files cannot coordinate D6's compare-and-set leases, and
GitHub labels cannot replace them. The Mini therefore remains the sole lease authority for this
one project; all other execution state and every other project remain local to each machine.

- A project may set `[projects.<name>.remote_ledger]` with an SSH `host`. Only `lease`, `claim`,
  `heartbeat`, `release`, and `lease_check` are relayed. Items, runs, quota, events, backups, and
  every unconfigured project's leases continue to use the caller's local SQLite ledger.
- The transport is one JSON request on stdin and one JSON response on stdout to
  `mahler ledger-remote-op`. The SSH command is static; it may be one executable string or a
  validated argv list when an explicit Python interpreter is needed. Each token excludes shell
  syntax and option-like arguments, and item and holder values never enter the command. It uses
  `BatchMode`, normal SSH host-key checking, a short connect timeout, and
  the laptop's existing key. The endpoint accepts only the five named operations for projects
  enabled in the Mini's own config. SSH authentication and the Mini's OS account remain the
  security boundary; no credential or private config is copied between machines.
- Remote holder ids are prefixed with a stable `client_id`. Local run numbers and the literal
  `conductor` are otherwise only machine-local and could accidentally renew each other's lease.
  A remote run id is never written into the Mini's `runs` table: ids in that table belong to the
  Mini. If the Mini pre-empts a laptop run, the laptop learns by its next failed heartbeat and
  stops safely.
- `max_parallel` is enforced canonically too. A capacity-taking claim counts live capacity
  leases for the project and compares the count in the same `BEGIN IMMEDIATE` transaction that
  grants the item lease. Sorting does not take capacity (D19). A completed build atomically
  hands its item lease from the run to the conductor with capacity off, preserving fencing
  while releasing the run slot. Every build, fix and review claims capacity atomically.
  The conductor holds no slot while watching PRs, CI or quota; merge requests are serialized
  one per project per tick (D19).
- **Failure is closed and project-scoped.** Timeout, SSH failure, a bad host key, non-zero exit,
  malformed JSON, or a rejected protocol response can never grant, renew, release, or validate
  a lease. A candidate is skipped, a running job loses its heartbeat and yields, a fence check
  blocks push/merge, and shipping waits for a later tick. The exception does not escape and
  break other projects' ticks. A stale remote lease expires normally on the Mini.
- This is coordination, not distributed scheduling or database replication. The Mini remains
  a single point of availability for this project's work, which is the safe behavior: if it is
  asleep or unreachable, the laptop leaves `mahler` alone while continuing its local projects.

### D25 — Accounts: work logins on the same machine, never crossed
**Status:** Amended (2026-09-27, mahler#544): Presence suppresses bursts only for the affected login or quota group.
**Status:** Amended (2026-09-15, mahler#283): Bursts apply independently to each quota group.

This amends D14's original GitHub authentication assumption.
Decided 2026-09-13 (mahler#163). The Mini is the machine that is always on, so work repos run
there too, on separate work logins for Claude Code, Copilot and Codex. The laptop is only a way
to reach the Mini. D24 stays available, but nothing needs it while one machine runs everything.
The rule that matters is a licensing one. A work project must never spend a personal login, and
a personal project must never spend a work login.

- **An account is a set of logins, selected by environment.** `[accounts.<name>]` sets `env`,
  for example `CLAUDE_CONFIG_DIR`, `COPILOT_HOME`, `CODEX_HOME` and optionally `GH_CONFIG_DIR`.
  Each CLI then reads a separate login from its own directory. This machine's own logins are the
  implicit `personal` account, which needs no entry.
- **Platforms and projects each name their account** (`account = "work"`, default `personal`).
  `from = "<base>"` lets a work platform inherit a base platform's lines and limits, so
  `work-claude-medium` is `claude` on another login. A platform on another account gets its own
  `quota_group` (`claude@work`). Its run slot (D21) and its quota readings are therefore its own.
- **Routing is per account, and it fails closed.** A non-personal account routes only by its
  own `[accounts.<name>.routing]`, and it gets nothing if that is missing. The router offers a
  project only platforms on the project's own account. This holds for pins too: a pin to
  another account's platform is refused, with a reason. `runner.launch` checks the same thing
  again before it creates a worktree.
- **The environment carries the boundary.** A run on another account starts from the daemon's
  environment with every login-carrying variable removed (`CREDENTIAL_VARS`: API keys,
  `GH_TOKEN`, the CLI home variables and so on). The account's `env` is then added. The
  conductor's own `gh` calls for that project (sync, PRs, merges, comments) use the same
  environment. Plain `git` fetches and pushes in a work checkout take their GitHub login from
  that checkout's own credential config, set up once per repo, so no code path has to remember.
  An undefined account raises an error. Mahler never falls back to the personal login.
- **Quota is sensed per login.** Claude usage readings are recorded only onto the platforms in
  the reading's quota group. A work login's zero-token reading comes from the credentials file
  or keychain entry its account names. Otherwise Mahler uses the lean probe (D8), run with the
  work environment. The Antigravity probe, and a Copilot probe with no GitHub login of the
  account's own, would read the personal logins, so they never feed another account's
  platforms. Work Copilot is therefore configured unmetered (backoff on a limit error), unless
  the account has its own `gh` login. An empty personal AI-credits report does not
  measure org-assigned Business/Enterprise usage (mahler#265): it yields an unmetered
  "no quota signal" state, shared only within that login's quota group and retried
  after the normal stale interval. This is a missing-meter heuristic, not seat-type
  identification; a personal plan with no report rows also has no signal until rows
  appear. API failures remain unavailable, not evidence of an unmetered seat.
  `metered = false` remains the manual override and disables probing. No org roster
  or colleagues' usage is queried.
- **Bursts are per quota group** (amended 2026-09-15, mahler#283). D23 applies to work
  Claude logins too, using their own fresh samples and reset times. Personal reset times
  never lift work lines, or vice versa. Each bursting group's platforms move forward in
  their own account's build route. A usage-rise human flag suppresses only its quota group;
  transcript activity suppresses only its login's group: `~/.claude/projects`
  belongs to personal Claude, and each account's `CLAUDE_CONFIG_DIR/projects`
  belongs to that account (amended mahler#544). The peak window (D22)
  still applies to every Claude login.
- Concurrency: `concurrency.total` stays one global cap. Each login's slot is separate, so a
  second account usually wants the total raised by one.

### D26 — Accounts: a project may span more than one account
**Status:** Amended (2026-12-04, mahler#1927): Eligible API credits go before Claude subscriptions.
**Status:** Amended (2026-10-01, mahler#609): GitHub App identity is separate from compute accounts.
**Status:** Amended (2026-09-18, mahler#383): Priority mode orders platforms across declared accounts.
**Status:** Amended (2026-09-14, mahler#209): Equal mode interleaves account candidates.

This amends D14's original GitHub authentication assumption.
Account order is kept except for this credits-before-Claude preference. Eligible Team API credits (`api_credits` platforms on the pool's account, within the project's allowed accounts, pool state `ok`) now go immediately before the first Claude subscription (`kind == "claude"`, any account) for every role (build, fix, review, sort, plan) after measured ranking, D23 promotion and escalation filtering, whenever the pool is `ok`, not only near expiry. This is an authorized exception to route-list opt-in: an unpinned route containing a permitted Claude slot gains missing credits candidates just before it (also across a project's merged accounts). Routes with no Claude slot, pins, and omitted priority roles gain nothing; non-Claude candidates ahead of the first Claude stay ahead. Allowance, grant, credential, tier, hold and size gates remain authoritative; `claude-api` `max_size` is now `l`. Pool enablement and spending limits are unchanged.

Decided 2026-09-13. Mahler-the-project is worked by Mahler-the-daemon, and Mike wants it built
with both his personal and his work Claude logins — work projects will depend on it too, so it
isn't purely personal or purely work. That's a deliberate, named exception to D25's "never
crossed" rule, declared per project in `~/.mahler/config.toml`, not a loophole or a fallback.

- A project names `accounts = [...]` instead of the singular `account` when it may spend more
  than one. `account = "x"` stays shorthand for `accounts = ["x"]`; a project sets one or the
  other, never both. Compute routing and quota still work exactly as D25 describes *per
  account*.
- **`account_mode` says how those accounts are tried.** Default (`"order"`, the flag absent):
  a multi-account project tries each of its accounts in turn (personal first, since that's the
  pool D23's burst favors), and spends the first with headroom — a fallback chain, not a merged
  pool. Updated 2026-09-14 (mahler#209): that default under-serves a project that's genuinely
  dual-use rather than personal-with-a-work-fallback — mahler's own personal build list has
  ten platforms, so `work` was essentially never tried even with
  `work-codex-gpt1-medium`/`work-copilot`
  idle and fully quota'd. `account_mode = "equal"` opts a project into round-robin merging
  each account's candidate list instead (first candidate from the first account, then the
  second account, then the first account's second candidate, and so on) and picking once
  across the merge — each account's own preference order is preserved, but neither account is
  favored over the other. This is scoped to an explicit opt-in per project: it changes nothing
  for a project that doesn't set it, and nothing for a project with a single `account`.
  Updated 2026-09-18 (mahler#383): `account_mode = "priority"` is the third, explicit mode.
  It treats the project's own `routing` table as one exact platform order across all its
  declared accounts. This covers intentionally asymmetric pools—for example, exhaust one
  ChatGPT login, then try a second login after the commodity builders but before Claude—that
  neither account fallback nor round-robin can express. Every route entry must spend a declared
  account, so the D25 credential boundary remains unchanged. Fix and review use the build
  route; an omitted plan-check uses the global plan-check route, still filtered to declared
  accounts. Other omitted roles have no candidates.
  Account-specific platform names go from general to specific: `work-codex-gpt1-low`,
  `work-codex-gpt1-medium`, `work-codex-gpt1-high`, and (where verified)
  `work-codex-gpt1-astra`; Claude follows `work-claude-low` / `-medium` / `-high`.
  The account segment identifies the quota pool without hiding the capability used for routing.
- **Activation remains operator state.** Merging account support or updating
  `config.example.toml` never rewrites the daemon's live `~/.mahler/config.toml`. The operator
  adds the account, inherited platforms, and project routes there, then runs
  `mahler usage --probe` to verify both credential isolation and a fresh reading. The console's
  Capacity defaults to one row per quota group, so `work-codex-*-high` and
  `work-codex-*-low` siblings intentionally consolidate under their base login
  row rather than appearing as extra accounts; every shared pool appears just
  once in that view. Its capability view exposes the individual routable slots
  with the same shared reading and their own lines, grouped by Large, Medium,
  and Small route capacity.
- Pins keep working the same way, generalized from equality to membership: a pin is valid if the
  pinned platform's account is one of the project's declared accounts, refused otherwise.
- Runner's fail-closed check (D25) generalizes the same way: a run must spend an account the
  project declares — one of its several, not a single fixed one.
- Builder-fairness accounting ("a sort must not eat the last builder", D25) stays per account. A
  multi-account project counts toward every account bucket it can draw from, competing in each
  pool it's eligible for, same as a single-account project competes in its one.
- **GitHub identity is separate from compute accounts** (owner decision, mahler#609).
  When a GitHub App is configured, the conductor, interactive CLI (`add`, `labels`,
  `ship`, software `release`) and local MCP (`add_item`, `handoff`) all use the
  project's App installation and shared token cache. Interactive claim and lease
  release remain ledger operations; the next daemon sync writes their state labels
  as the App. Compute routing and agent credentials remain governed by D25.
  The global App installation is inherited only by the effective `personal`
  GitHub account: explicit `gh_account`, otherwise the first declared account,
  otherwise personal (owner decision, mahler#780/#811). Other accounts use their
  own `gh` credentials unless the project explicitly sets
  `github_app_installation_id`; that override takes precedence for any account.
  Without App configuration, the existing `gh_account` selection and human `gh auth`
  login remain the fallback. Invalid App configuration fails instead of silently
  switching to the human. Ordinary user-run `gh` commands and Git pushes are unchanged.
- **Bot-authored PRs can be reviewed and approved by the owner** without GitHub's
  self-approval restriction: the App is the author, while the owner reviews under
  their human login. The owner can also merge, subject to repository rules; D18's
  conductor shipping workflow remains the default.
- Mahler is the deliberate multi-account project; it may list every compute login it is allowed
  to spend. Nothing else changes: a project that still names a single `account` keeps D25's
  exact behaviour, unchanged.

### D27 — The operator console: server-rendered, standard library, writes through the tick
**Status:** Amended (2026-12-23, mahler#2367): A queued write is claimed as `sending`, sent outside any ledger transaction, then recorded; an interrupted send is failed, never repeated.
**Status:** Amended (2026-12-22, mahler#2295): The phone Needs you tab carries only needs-you items; shipment history is on Built.
**Status:** Amended by D43 (2026-10-10): Supervised discussion workers may write project-bound issues.
**Status:** Amended by D10 (2026-10-06): The console no longer requests manual shipment verdicts.

Decided 2026-09-15, when the Phase 2 design came back from Claude Design. The approved spec
is [docs/console/design.md](docs/console/design.md): desktop `3a`, phone `2a`, copy final.

- **Standard library, not FastAPI and HTMX** (this amends D14). The console is HTML rendered
  by `mahler serve` plus a small vanilla script. No framework, no bundler, no `uv`. The
  design needs none of them, and the daemon must never break itself on a dependency.
- **One state, two layouts.** `mahler/console/state.py` builds one plain-data snapshot,
  including every sentence the page shows, and `page.py` lays it out for desktop and for
  phone; the current renderer selects one layout/section per response. Browser state
  (view, tab, theme, expanded groups, an open overlay) lives on `<html>`, and the 30-second
  refresh swaps the rest. The server is the only renderer: after every write the page
  simply re-renders from it.
- **Writes are `POST /api/<action>`**, and each one writes a ledger event. They're accepted
  only from this machine (which is how `tailscale serve` connects) or a Tailscale address,
  with an `X-Mahler-Console: 1` header and a JSON body. A supplied foreign `Origin`
  is rejected; missing Origin is accepted for non-browser callers. A cross-site
  page can't send that header without a CORS preflight, and the server answers none.
  - Writes that only touch the ledger apply at once, as `mahler pause` and `mahler peak --off`
    already do from outside the tick: pause and resume, the peak override, clearing a
    backoff, marking the digest seen. Settings also apply directly through the config API.
  - Writes that reach GitHub or a running agent (answering a needs-you item, failure reports,
    capture, stop-and-hand-off, a revert) are queued in the ledger and applied by the
    tick. A standalone Trello poll can also drain queued answers without running the tick.
    A drain claims a row as `sending` (Undo is refused from then on), calls GitHub with no
    ledger transaction open, then records the outcome, so a slow call never blocks other
    writers. `outbox.lock` admits one drain at a time, which is how the next one knows that a
    row still in `sending` was interrupted: it fails it with "interrupted, check GitHub",
    because the write may have landed and sending it again could duplicate it.
    Every GitHub call keeps the project's own login (D25), and only the tick touches
    runs and leases. D43 adds a narrow exception: operator-started discussion
    workers may write project-bound issues directly through restricted tools, never
    builds, leases or merges; the HTTP server and tick still make no model calls.
- **An answer is a GitHub comment.** The tick posts it on the issue after a 60-second grace,
  which is what Undo cancels, and the existing reply-means-answer path re-sorts the item.
  No second state machine.
- **What changed** (a hidden view; neither layout's Needs you shows it, and Built is
  the visible shipment history) shows recent shipments with their evidence,
  links and optional **This is broken** capture. It is history, not an owner inbox:
  no pending-verdict count, pass control or backlog reminder. D10's 2026-10-06
  decision (277 pending changes versus 5 historical passes) retires manual verdicts.
  Automated evidence or a 14-day quiet period completes work; adverse evidence
  inside that window reopens an early automated completion. Reports file linked
  p1 fix work, while shipment and historical verdict storage remain intact.
- **Undo a merge goes through the normal pipeline.** The tick makes the revert commit,
  files the issue and hands it to the conductor, so CI gates a revert like any change. The
  console always asks first.
- **Why nothing is running** is recorded by the scheduler every tick, not guessed by the
  page. Until it is, the page derives what it can see from the ledger: peak hours, quota
  lines, backoffs, a project slot held by an unmerged change, hot holds.
- **The peak override from the console holds until you switch it back**, as the design's
  copy says. `mahler peak --off` keeps its timed default, and `mahler peak --on` or Restore
  clears either.
- The event stream is a view one click away, never ambient. Banners appear only in Triage
  and Needs you, one expanded at a time.
- **Six jobs and More (mahler#2043, #2048).** The primary navigation follows the owner's
  recurring questions, not internal surfaces: Running, Needs you, Capacity, Bottlenecks,
  Backlog, Built, then More. Desktop shows them as the left rail; the phone shows the same
  seven as a bottom tab bar. More holds Projects, Releases, Stats, Models, Event stream and
  Settings, unchanged; there is no second Settings control in the header. A stored view the
  console no longer has falls back to the landing job (Needs you when something waits, else
  Running).
- **Plain English first, details second.** In Running and Capacity the primary copy is
  owner-facing: who is doing what, progress against the estimate (warning colour only once
  past it), and per account one pill (working, ready, resting, no reading) with a why-and-
  until line. Technical identifiers (platform, epoch, lease, quota windows, state names)
  appear only inside each row's Details. Accounts with no recent reading are hidden behind
  a toggle. The idle sentence is built from the `_idle` reasons plus the exact count of
  ready items.
- **Live text is cached, never generated in a render.** The Running and Capacity headlines
  are cache reads (D43, mahler#2047) with these plain-English sentences as the template, so
  a render does no provider call and warm renders stay well under a second.
- **Backlog is the scheduler's queue (mahler#2050).** It is one cross-project list, with
  project filter chips, project Boost and Pause/Resume, and item Top/Up/Down/Park. The Add
  composer at the top retains the existing attachment upload, picker, image paste and file
  drop. Paused and otherwise held work remains visible, with technical state in Details.
- **Durable queue ranks, not GitHub priority labels.** Existing and newly synced items start
  with a null `queue_rank`. An untouched lane retains the existing priority, scarce-builder,
  configured-project preference, age and project-fairness rules. A move recomputes the
  current lane under an immediate ledger transaction, rejects a stale full-lane snapshot or
  a boundary move, then materializes contiguous ranks in the displayed order and applies the
  move. Ranked items precede unranked items in their lane; equal ranks use the legacy sort as
  a stable tie-break. Ranked items follow explicit order rather than the unranked project
  rounds. The next move re-materializes the lane, including any newly eligible items.
- **Outer gates stay authoritative.** Eligibility, pause, active timed boost and background
  isolation cannot be crossed by a move. Foreground work is attempted before background work
  even when a background project has the timed boost. Capacity, dependency, lease, routing,
  quota and collision checks still decide whether an attempt can start. Scheduler and
  console share candidate ordering and the console previews the scheduler's dry-run attempt
  sequence; beyond today's available slots it shows the remaining fair order assuming starts
  succeed. A later gate change or an actual launch failure can change subsequent attempts.
  Park uses the delayed attention outbox and Undo; a pending, still-current park holds the
  item from scheduling, and its state and timestamp are checked again before applying it.

### D28 — Wait for GitHub to confirm a requested merge

Decided 2026-09-15 (mahler#211; D28 reserved in the issue). A successful
`gh pr merge` can request an asynchronous merge. The conductor must observe
GitHub's PR state before announcing that the change shipped.

- Request the merge once per PR head SHA, recording the SHA and request time
  in ledger KV. Re-read the PR immediately so synchronous merges still finish
  in the same tick. Otherwise keep the item verifying and retain its non-capacity item lease (D19).
- Poll on later ticks. An open, green PR that has not merged after
  `verify_timeout_minutes` goes to `needs_you`, releases the conductor lease,
  and sends the same console-linked notification as a pending-CI timeout.
  A new head SHA gets a fresh request and timeout; red CI and textual conflicts
  keep their existing fix/rebuild paths.
- CI also listens for `merge_group`, allowing the workflow to test a queue's
  combined state on repositories where a native queue is enabled.
- **No queue is enabled here.** The earlier run reported GitHub rejecting the
  merge-queue ruleset for this personal-account repository, and Mike ruled out
  moving it to an organization. This change lands the asynchronous plumbing.
  D19 documents mahler#239's conservative pre-request ancestry check and its
  residual base-write race; interactive merges make it relevant even with
  `max_parallel = 1`.

### D29 — Console: hold-reason rows link to their items; a Dependencies graph for the big picture
**Status:** Amended (2026-09-25, mahler#490): The Graph view uses lazy-loaded Mermaid with an SVG fallback.

Decided 2026-09-15, from feedback on the shipped 0-runs and Backlog views (mahler#249, mahler#260):
the console can now say *why* nothing is running, but the aggregated sentences ("27 build item(s)
have no platform with headroom — busy: kilo; past the line: agy-claude, agy-gemini…") don't say
*which* items, and there's no way to see parent/child or depends-on relationships across a project's
backlog at a glance — with couch-tour alone running 25+ open items under several `parent` trackers,
that's the thing actually missing.

- **Hold-reason rows expand in place.** The scheduler already threads `project`/`number` through
  almost every hold (mahler#249's `ctx.hold(...)` calls); the console just isn't showing them.
  Attach the concrete item list to each reason and render it with the same client-only `data-toggle`
  mechanism the digest chip already uses (`console.js`) — no new POST, no new server state, just more
  of what `state._idle` already computes exposed to the page.
- **A Dependencies view, not a literal force-directed graph.** A spatial node-link layout at this
  density invites exactly the clutter the console's "no shadows, no filled cards" ethos exists to
  avoid, and pulling in a server layout library would cross the "no dependency outside the standard library"
  line before the MCP phase means to. Instead: one **server-rendered SVG per project**, laid out in
  ranked columns — a plain longest-path rank computed in `state.py` (root items with no parent and no
  unmet dependency at rank 0, everything else one rank past its farthest predecessor), no client
  layout code in the offline fallback. Node color reuses the existing three-tone system (`_state_tone`: bad/acc/mut); edges
  are solid for parent→child and dashed for depends-on; every node links straight to its GitHub
  issue, same as a backlog row does today.
- **Desktop only.** The phone console's whole premise is triage from a Pixel in under a minute
  (docs/console/design.md's overview); a ranked graph doesn't fit 390px or that job. The `List` /
  `Graph` toggle lives only in the desktop Backlog view, next to the existing per-project group
  headers; phone Browse keeps its flat list.
- This is new surface beyond the Phase 2 mock, not a deviation from it — `docs/console/design.md`'s
  screens don't cover it. It's designed here, in the same voice and constraints as D27, rather than
  redone in Claude Design, since it's additive to an existing view rather than a new screen.

- The Graph view renders with Mermaid,
  lazy-loaded in the browser from a pinned, SRI-checked CDN URL only when Graph
  is opened; the server emits Mermaid text from the same `_graph` data and still
  ships the ranked SVG as the offline fallback. The standard-library rule (D27)
  governs the daemon, which this doesn't touch.


### D30 — Work-repo compute strategy: decompose to size:s

Decided 2026-09-16 (mahler#331). Work repos use a specific compute strategy (`size_target = "s"`): their daytime builders take only `size:s`, and `size:m` waits for scarce, off-peak capacity. To avoid waiting, the sort agent decomposes `size:m` items into sequential, single-responsibility `size:s` pieces when possible.

- **Where it lives**: `size_target` in `[projects.<name>]` controls this.
- **The default**: If `size_target` is not set, a project that spends only work accounts (all differing from `personal`, see D25) defaults to `"s"`. Other projects default to `""` (no preference).
- **Who decomposes**: The sort agent receives an extra sizing instruction for `"s"` projects to split `size:m` items into `size:s` sub-issues, each one mergeable PR with its test, chained with `Depends on: #N`.
- **Off-peak policy**: `size:m` is kept only when a split would leave a broken or untested intermediate state, or when it touches security/credential boundaries. Those wait for a larger, off-peak builder.

### D31 — Release ledger and rolling synthesized draft
**Status:** Amended (2026-09-17, mahler#377): Release numbering continues the project's existing sequence.

Decided 2026-09-17 (mahler#356; D31 reserved in the issue). Mahler knows when individual issues ship, but needs a durable release model and a deterministic rolling draft for later CLI, console, and managed-app surfaces.

- **Releases vs. Project Briefs**: A release is a durable, tagged checkpoint with a project version, a commit SHA, a frozen set of included shipped items, notes, and a remote release URL. It must not be conflated with the separate "since you last looked" project brief (an ephemeral operator catch-up view of recent activity).
- **Continue each project's build/release sequence** (amended by mahler#377): When Mahler has no local release rows, sync imports the latest existing GitHub release as a published baseline without claiming current draft items. Mahler preserves that project's established strict `X.Y` or `X.Y.Z` format instead of starting a parallel history or adding/removing a component. A two-part sequence advances sequentially (`0.83` → `0.84`) regardless of item labels. A three-part sequence retains SemVer behavior: feature work (`type:feature`) proposes a minor bump (`X.(Y+1).0`), while bug fixes and other non-breaking changes propose a patch bump (`X.Y.(Z+1)`). Major versions are never inferred automatically. Only a project with no Mahler or GitHub release history starts at `0.1.0`.
- **Rolling unreleased draft**: When conductor-ship completes (`ship._shipped`), the shipped issue number, PR, title, agent summary, merge SHA, labels, and shipped timestamp are snapshotted into the project's unreleased draft. Retries are idempotent, and an item belongs to at most one release across its lifetime.
- **Deterministic synthesized notes**: Notes are synthesized purely in Python standard library without calling an LLM during the tick. Features and bug fixes form the main summary; other user-facing changes (e.g. goals, UAT items, untyped) appear in an additional section; and `type:chore` or maintenance-pass work is excluded from the main summary by default, retained in collapsible details.
- **Readiness suggestion**: A draft is marked "release suggested" when it contains at least 5 unreleased items or its oldest unreleased item is at least 7 days old. This signal is advisory only and never publishes automatically.
- **No automatic publishing initially**: Releases publish only when explicitly initiated by the operator. Goal-completion automation and automatic publishing are deferred until real release boundaries and notes have been validated in practice.

#### Managed-app What's New feed contract (schema v1)

Decided 2026-09-17 (mahler#358). Managed apps consume release notes via an HTTP JSON feed exposed by Mahler. The contract is versioned, strictly read-only, project-scoped, and privacy-conscious.

- **Backed only by published releases**: The feed reflects only sealed, published releases from the release ledger (never unreleased drafts, in-progress runs, or unmerged branches).
- **Schema versioning & compatibility**:
  - The contract starts at `schema_version = 1`.
  - Evolution within `schema_version = 1` is strictly additive (new fields may be added; existing fields cannot be removed or have their types altered).
  - Clients must ignore unrecognized fields.
  - Any breaking change (structural restructuring, field removal, or semantic changes) requires incrementing `schema_version` (e.g. `2`).
- **Feed payload format (JSON)**:
  Project-scoped feed (e.g., `GET /api/projects/<project>/releases.json` or `/api/releases/<project>.json`):
  ```json
  {
    "schema_version": 1,
    "project": "couch-tour",
    "generated_at": "2026-09-17T02:00:00Z",
    "releases": [
      {
        "version": "1.2.0",
        "checkpoint_sha": "a1b2c3d4e5f678901234567890abcdef12345678",
        "published_at": "2026-09-17T01:30:00Z",
        "remote_url": "https://github.com/mkny13/couch-tour/releases/tag/v1.2.0",
        "sections": {
          "features": [
            {
              "number": 42,
              "pr": 43,
              "title": "Add dark mode toggle",
              "summary": "Persist theme preference across launches"
            }
          ],
          "fixes": [
            {
              "number": 45,
              "pr": 46,
              "title": "Fix audio stutter on route transition",
              "summary": "Prevent audio buffer underrun when switching screens"
            }
          ],
          "other": []
        },
        "maintenance": [
          {
            "number": 48,
            "pr": 49,
            "title": "Bump dependencies and update test harness",
            "summary": "Update build tooling and library versions"
          }
        ]
      }
    ]
  }
  ```
- **Fields & Stable Identifiers**:
  - Top level: `schema_version` (integer), `project` (string), `generated_at` (ISO 8601 string), `releases` (array of release objects).
  - Release object: `version` (the project's established `X.Y` or SemVer `X.Y.Z` form), `checkpoint_sha` (git commit SHA), `published_at` (ISO 8601 string), `remote_url` (GitHub release link or null/empty), `sections` (object with `features`, `fixes`, and `other` lists), and `maintenance` (list).
  - Item object: `number` (issue integer, stable unique identifier), `pr` (pull request integer or null), `title` (string), `summary` (concise human-facing summary string).
- **Ordering and limits**:
  - Releases are ordered newest first (descending by `published_at` / SemVer).
  - Feeds may accept an optional `limit` query parameter (defaulting to the latest 20 releases) to bound payload size on mobile networks.
- **Empty state and error resilience**:
  - If a project has no published releases, the feed returns HTTP 200 with `"releases": []`.
  - Missing, network-unreachable, or HTTP error responses must be handled gracefully by client apps. An unreachable feed or invalid JSON payload must never crash the app or block app startup.
- **Privacy and operational boundaries**:
  - The feed contains release metadata only.
  - Sensitive and operational data are strictly excluded: no issue comments, agent run logs, platform prompts, credentials/tokens, or D10 UAT checklist items are ever exposed in the feed.
- **Client acknowledgement and read state**:
  - Acknowledgement is **strictly local to each app installation** (stored in local SQLite, `localStorage`, `UserDefaults`, `SharedPreferences`, etc.).
  - Version comparison: the client stores `last_acknowledged_version` (e.g. `"1.1.0"` or `"0.83"`). Any release with greater numeric component precedence is treated as unread/new.
  - Mark-read timing: a release is marked read/acknowledged **only after the user views or dismisses** the What's New surface, never automatically during background fetch or app boot.
  - The client UI may link directly to the durable GitHub Release URL (`remote_url`) for users who want complete commit history.
- **Maintenance visibility in clients**:
  - Features and bug fixes form the primary human-facing surface.
  - Maintenance entries (`maintenance`) are provided in the payload for completeness, but must be collapsed or hidden by default in client UIs to avoid cluttering the user experience with chore/audit noise.
- **Read-only transport**:
  - The feed transport is strictly read-only (`GET`).
  - Managed apps **never** publish releases, modify draft state, or report acknowledgement state back to Mahler. All release publication remains on the Mahler host via operator command (`mahler release` / console).


### D33 — The cheapest variant that does the job, measured on our own work
**Status:** Amended (2026-12-22, mahler#2305): The API-credits lane moves to the 5.6 models too.
**Status:** Amended (2026-12-21, mahler#2303): The Claude CLI slots move from the 5.5 to the 5.6 models at the owner's request.
**Status:** Amended (2026-12-13, mahler#2105): The scorecard measures additional Claude candidates and merged-item cost.
**Status:** Amended (2026-12-07, mahler#1971): The scorecard excludes launch failures and repeated rejections and requires distinct items.
**Status:** Amended (2026-12-04, mahler#1927): Eligible API credits go before Claude subscriptions.

Recipe versions are recorded for reporting only; they do not change variant identity or routing.

Measured ranking is unchanged but credits are spent first. Eligible Team API credits (`api_credits` platforms on the pool's account, within the project's allowed accounts, pool state `ok`) now go immediately before the first Claude subscription (`kind == "claude"`, any account) for every role (build, fix, review, sort, plan) after measured ranking, D23 promotion and escalation filtering, whenever the pool is `ok`, not only near expiry. This is an authorized exception to route-list opt-in: an unpinned route containing a permitted Claude slot gains missing credits candidates just before it (also across a project's merged accounts). Routes with no Claude slot, pins, and omitted priority roles gain nothing; non-Claude candidates ahead of the first Claude stay ahead. Allowance, grant, credential, tier, hold and size gates remain authoritative; `claude-api` `max_size` is now `l`. Pool enablement and spending limits are unchanged.

Decided 2026-09-23 (your call). Amends D8's fixed build order and amends D21's "planning waits for Opus", and changes the Claude slots' use of model aliases.

- **The rule.** Every role (plan, sort, build, fix, review) goes to the cheapest variant that reliably gets that job done at that size. It applies to planning as much as to building.
- **A variant is a model at a reasoning effort, on one platform slot.** GPT-6 Luna at low, medium and high are three variants. So are Opus 5 and Opus 5.5. Effort moves cost and quality as much as the model does, and every CLI Mahler drives exposes it (`claude --effort`, `codex -c model_reasoning_effort=`, `copilot --reasoning-effort`, `agy --effort`, `cline --thinking`, `kilo run --variant`).
- **Newer isn't assumed better or cheaper.** A new model or version enters as a candidate beside the incumbent, and replaces it only when the numbers say so. Some releases use fewer tokens than their predecessor and some use more (Opus 5 vs 4.8). So slots pin exact model IDs. Aliases like `opus`, which silently follow the latest release, aren't used for routing.
- **Cost is tokens × list price, per run.** Every CLI already logs tokens. Mahler prices them from `[prices]` in the config ("API-equivalent dollars"), multiplied by an optional per-quota-group `cost_weight` (default 1). It's the one currency that compares a free pool, a subscription and a pay-per-token model, and it captures a verbose model's extra tokens. Mahler still never spends real money: D8's quota lines and "never extra usage" are unchanged.
- **"Gets the job done" is measured.** A build or fix succeeds on the first attempt when its item merges with no fix round, no failed review, no revert and no bug filed against it within 14 days of the merge. Only a confirmed merge opens the 14-day linked-bug window; a PR closed without merging creates no shipment or release note. The scorecard provisionally credits a DONE run with no adverse evidence immediately; this is distinct from D10’s automated-or-quiet item completion. Later fixes, failed reviews, reverts, linked bugs inside the inclusive 14-day window and optional console “This is broken” reports remain adverse. Historical UAT passes never add positive evidence or resolve pending attempts. This follows the 2026-10-06 decision in D10 (277 pending versus 5 passes); early automated completion can reopen within that window. A plan or sort succeeds when its sub-issues do: they build on the first attempt, aren't split again, don't escalate, and don't go to needs-you.
- **Cost per success** = average cost per attempt ÷ first-attempt success rate. A cheap variant that fails half the time can cost more than a mid-priced one that rarely fails.
- **Measurement ranks within free-first precedence (D8), never across it.** Free pools always come before paid quota; D33 picks among them. Platforms may explicitly declare `cost_class = "free" | "paid"`; otherwise personal-account Claude slots default to paid and everything else, including work-account slots, defaults to free. Variants inherit their slot's class. D23 burst promotion remains the deliberate exception because that Claude quota is about to expire.
- **Good enough** means at least 8 attempts at that role and size, and the lower end of an 80% Wilson interval on first-attempt success at or above the bar: build/fix 70%, sort 80%, plan 75%. Among good-enough variants, the router takes the lowest cost per success that has headroom. Unproven and below-bar variants stay eligible as fallbacks, in that order.
- **Exploration.** A share of eligible items (`explore_share`: 15% for build, fix and sort; 5% for plan) goes to the cheapest unproven candidate for that role and size, until it has 8 attempts. Items that match the risk keywords (`router.risk_min_tier`) never explore. A failed exploration attempt doesn't count against the item's attempt or escalation budget.
- **Headroom and escalation still rule.** D8's quota lines, D22's peak window, D23's burst and D8 rule 4's tier escalation are unchanged. Measurement only orders the candidates that pass them.
- D23's review/fix project-stall exception is the only measured-quota admission above a
  soft line: it is thresholded by `review_stall_hours`, admits only fresh quota below the
  effective hard line, and retains this decision's free-first route order and measured
  ranking. It does not change ordinary candidate selection.
- **Measured routing is opt-in per project** (`routing_mode = "measured"`). The default stays today's list order, but free-first precedence makes measured mode safe to enable for personal projects before every candidate has data.
- **The scorecard** shows every variant by role and size: attempts, first-attempt success, tokens, cost per attempt, cost per success, minutes, and whether it's dominated (costlier and less successful than another proven variant). It lives in the console and the weekly digest.

#### Scorecard refinements (mahler#1971, 2026-12)
- **Never-started runs classified as `launch failed`:** A run with `pid` NULL, no `run_start` event, and outcome `''` or `'no status line'` is classified `excluded: launch failed` retroactively by `attempts()`, while started runs (`pid` set or `run_start` present) with `'no status line'` still classify as `failure: no status line`.
- **Consecutive `inbox -> inbox` rejections counted as one attempt:** For `sort`/`plan` `READY` runs on the same item and variant, consecutive `inbox -> inbox` bounces (detected via state events between runs) count as one attempt: the first run in a streak is scored normally; subsequent bounces in the streak are classified `excluded: repeated rejection`. This prevents a single looping item from inflating failure or pending counts.
- **`status` stays `unproven` until distinct items cover `min_attempts`:** Row `status` is `"unproven"` whenever `n < measure["min_attempts"]` or distinct `items < measure["min_attempts"]`; the `summary()` function displays distinct item coverage (e.g. `"8 runs on 1 item"`).
- **Review attribution and precision (mahler#767):** A builder's adverse evidence from a failed review or subsequent fix is disregarded only when the review verdict is explicitly adjudicated as `false`. Durable linkage via `review_fix_trigger` ensures only fixes caused solely by that false verdict are excused; unlinked, CI, or base-conflict fixes remain adverse. Operational counters and run rows are never mutated. Precision over failed review verdicts (`justified / (justified + false)`) is reported separately in `scorecard --review-precision` and does not alter review routing or gates.
- **The platform audit (mahler#206) proposes; it never switches.** When a CLI offers a model that no slot has, the audit files an issue proposing it as a candidate. Pins change only through a merged change. The `agy models` catalog check (`platform_audit.model_list_cli`) is on by default since mahler#1706: the probe costs no quota and is bounded, and while it was off a retired pin and a new model family went unnoticed for weeks.
- **The control plane stays deterministic (D15):** the ranking is arithmetic over the ledger.

- **2026-11 Anthropic guidance (mahler#2105).** Anthropic's 2026-11-09 guidance ("Which Claude model should you build with?" and the platform page "Optimizing for cost and intelligence") says to start agentic coding on Opus 5.5 at `medium` and to compare models on cost per completed task, not per token. That is already this rule, so policy is unchanged and no route is hard-switched to Opus. What changed is what D33 can measure:
  - `claude-opus-5-5@medium` is a built-in candidate on the paid `claude` slot, beside the incumbent (incumbent stays first; no pin change).
  - Exploration reaches a paid Claude slot's unproven variants once routing has reached that slot (cost-class order still puts free variants first; the slot's duplicate of its own incumbent is skipped). Variant quota, holds and sign-in state are read from the slot, since nothing is recorded under a variant's name.
  - The scorecard shows **cost per merged item** next to cost per success: a build variant's own attempts plus the fix and review runs on the same item up to merge, over merged items. It is informational and not used by `ranked()`; wiring it into ranking needs a further amendment once the numbers have been reviewed.
  - "Unpriced" explained: `priced` deliberately covers every run in a row, including aborted or excluded runs that never emitted a `result` event (so have no cost). The summary now says how many runs lack a cost (`unpriced (N of M runs without a cost)`); Sonnet 5.5 prices exist in `[prices]`.

- **2026-12-21 Claude 5.6 pins (mahler#2303).** The owner asked for Opus 5.6 and Sonnet 5.6, released that day at 5.5's list prices, on the `claude` and `claude-opus` slots and the work slots that inherit from them. This is an explicit exception to "newer isn't assumed better":
  - 5.6 replaces the 5.5 variants instead of joining them, because measured routing ranks proven variants first and 5.5 would have kept winning. The scorecard and `[prices]` keep the 5.5 history.
  - 5.6 starts unproven and earns its place from its own runs. Variants without an `@effort` use the model's default, which is `medium` for Sonnet 5.6 (it was `high` for 5.5), so their numbers aren't a like-for-like comparison.
  - The Antigravity aliases stay on 5.5 until `agy models` lists 5.6.
- **2026-12-22 API credits on 5.6 (mahler#2305).** The owner accepted Opus 5.6's 30-day data retention requirement, so `claude-api` runs Sonnet 5.6, and Opus 5.6 for plan and design. The gateway still allows the 5.5 models. If the organization lacks retention, the API's 400 is recorded as the model being unavailable, with its message, and only the roles that use that model are blocked.


### D15 — Deliberately not doing
**Status:** Amended by D43 (2026-10-10): Supervised discussion workers may use models outside the tick and HTTP server.
**Status:** Amended by D40 (2026-10-06): The locked-screen assumption in risk 8 gives way to gated GUI automation.

- Not multi-user, and no replicated/distributed scheduler. D24 can relay authoritative lease
  operations for an explicitly shared project.
- No code-review UI. You don't review code, and the verify contract and cross-platform review
  stand in.
- Not replacing GitHub's issue UI. The console is a simpler window onto it.
- No LLM calls in the control plane. D43 permits only operator-started discussion
  workers outside the HTTP server and tick, with project-bound issue-only writes.
- No cloud execution and no public endpoints in the POC.

---

## Risks and unknowns (answered by Phase 0 spikes unless noted)

1. ~~agy on the free tier~~ **Answered 2026-09-12:** it works headless, with `--add-dir`
   required and quota readable for free (D8). Still open: exhaustion behaviour mid-run, and
   whether the Antigravity IDE shares the same pools. That matters only if you also use the
   IDE interactively.
2. ~~Claude usage during headless runs~~ **Answered 2026-09-12:** `rate_limit_event` in
   `stream-json`, plus a ~700-token lean probe (D8).
3. **Cline free-model quality and CLI control:** model selection, a completion signal, and
   whether hooks can deliver yields or a denylist. dispatch's open `backend_cline()`
   gated/auto question resolves here.
4. **Worktree build hazards per stack:** `pnpm install` time per worktree (use pnpm's shared
   store), and Xcode's symlink and package-path traps (canary check). See the
   [build-cache policy](docs/build-caches.md) for worktree-relative Xcode DerivedData,
   per-user setup and verification, and weekly cache cleanup.
5. **Tailscale reachability from app pages:** can a page served from a `vercel.app` origin POST
   to the tailnet API? That needs CORS, and the phone must be on the tailnet. The fallback is
   the GitHub-issue URL.
6. **Free-tier churn:** Antigravity's free tier has been cut repeatedly. The router must degrade
   gracefully to "fewer runs", never to "paid runs".
7. **The Mac mini is a single point of failure.** If it's down, nothing runs, but nothing is
   lost either. Items live in GitHub, code is pushed, and data is backed up.
8. **macOS UI automation is gated** (D40):
   agents drive the GUI only via `mahler desktop run` when the mini is idle; otherwise macOS UI
   regressions are caught by headless tests, CI and optional failure reports (D11).
9. **A self-modifying conductor:** a bad merge to Mahler could stop the daemon that would fix
   it. The known-good launcher and rollback (D17) are the mitigation. The launcher itself is
   deliberately tiny, and it's updated only by hand.

## Glossary

- **Item:** a GitHub issue Mahler manages.
- **Lease:** Mahler's record of who holds an item right now.
- **Epoch:** a lease generation number used as a fencing token.
- **Run:** one agent process on one platform for one item.
- **Runner:** Mahler's supervisor process around a run.
- **Handoff:** checkpoint + note + release. It's how every run ends.
- **Recipe:** a per-role prompt template.
- **Verify contract:** a repo's declared checks and release steps.
- **Build:** a registered deploy or release carrying shipment records.
- **Hot hold:** a pause on new autonomous starts in a project while untracked activity is seen.
- **Reserve:** the share of Claude quota kept for your own chats.

### D34 — Warm-up: keep the 5-hour windows chained during active hours

Decided 2026-09-27 (mahler#535). The first small turn starts at 05:00 local time
on weekdays; subsequent turns start an idle login's next five-hour window as
soon as the previous one expires, until 24:00. Chaining gives the most resets
in any stretch of the day; weekly quota remains the binding cap. A window
already started by Mike or a build needs no warm-up. Learning different start
times is deferred to mahler#536.

- This is a global tick pass after usage refresh and before scheduling, with
  separate targets for personal Claude, work Claude, personal Antigravity's
  Gemini pool, and the work and work-makastel ChatGPT logins. Defaults include
  only configured account/platform pairs; explicit target lists replace them.
  `[warmup] enabled = false` disables the pass. Each target has `name`, `kind`,
  `account`, `platform`, `start`, `end`, and `days` (weekdays, daily, or off).
- Known active windows require no probe. A missing/expired reset or zero usage
  triggers a free OAuth, app-server, or Antigravity `/usage` read. Failure to
  obtain a five-hour reading means skip, never spend blind. Exhausted quota,
  account blocks, overage represented as exhaustion, and global pause all
  prevent nudges. The pass does not consume reset credits.
- Persist the fire time under `warmup:<name>:last` before spending. Four hours
  must pass before another nudge, except when a free reading proves a later
  window has already ended. Failed nudges back off thirty minutes, persisted
  under `warmup:<name>:failed`. Exceptions are isolated per target. Re-read and
  fan out usage only within that login's quota group after a successful turn.
- D22's peak restriction applies to builds, not these single small turns.
  Claude reuses the lean Haiku probe; Antigravity uses Flash at low effort;
  Codex uses its configured low-slot model at low effort, an ephemeral session
  and a read-only sandbox in a temporary directory. All have 90-second limits.
- D25 still applies. Account environments come from `run_env`; work logins
  require their own CLI home. Strip inherited personal credentials and API
  billing keys. Personal nudges also remove an invoking work agent's login
  variables. Unknown accounts and mismatched platforms fail configuration load.
- No GitHub Actions: exporting work OAuth logins to GitHub secrets would violate
  the on-Mini boundary, and cron cannot cheaply determine an active window.
- `mahler warmup --dry-run [target]` shows window state, expected scheduled nudge,
  and the action without writes or paid turns. `mahler warmup [target]` requests
  a nudge now, outside the schedule if necessary, while preserving all quota,
  pause, disabled-target, and retry guards. It takes the tick lock to prevent
  overlapping CLI/tick nudges. Events record target and fired/skipped/failed.

Live checks on 2026-09-27 used an isolated ledger, without changing daemon state.
Antigravity was startable: a Flash turn moved its idle reset to 02:01:57 UTC,
about five hours after the turn, and usage rose to 0.1%. It consumed 16,288 input
and 2 output tokens. Makastel Codex moved its idle reset to 02:02:10 UTC, about
five hours after its turn; 12,907 input (8,960 cached) and 5 output tokens.
Claude Haiku completed with 647 input and 507 output tokens (304 thinking).
Both Claude accounts were already active: the personal reset remained at
00:00 UTC, as expected; starting a fresh idle Claude window remains a live UAT
check. These CLI contexts make the nudges larger than the two-word prompt.

### D35 — Spend banked Codex resets before they expire (mahler#557)
**Status:** Amended (2026-12-24, mahler#2368): a credit about to expire is also pinged when a rule fired but the credit could not be spent.

Decided 2026-09-27 (mahler#557). Codex grants rate-limit reset credits that
bank up and expire if unused; nothing in the loop spends them, so free weekly
resets are lost. A new exception-safe tick pass, `resets.spend_banked`, runs
per Codex login right after the usage refresh and before scheduling, and
consumes a banked credit through the app-server RPC
`account/rateLimitResetCredit/consume` when one of two rules fires:

- (a) The login's weekly window is at or above its hard line, the next natural
  weekly reset is more than 24 hours away, and there is ready work routed to
  this login: full with work waiting, so a reset converts the wall into a
  fresh week now.
- (b) A banked credit expires within 48 hours, the week is at least 60% used,
  and the natural weekly reset is not due before the credit expires — without
  this the credit would expire against a nearly fresh week. A credit that
  outlives the weekly rollover can still be spent later; it is not wasted.

- Only provably banked credits are spent. A credit is targeted only when the
  same-tick rate-limits read showed it available *with* an expiry; the consume
  call always names that `creditId` and never lets the backend choose. A
  counter without expiry rows proves nothing, so nothing is spent — purchased
  resets are never bought. The scoped consume endpoint cannot spend them.
- Attempts are idempotent per login: the attempt key (`reset:attempt:<account>`)
  names the credit and carries the idempotency key; a retry after a failed
  call reuses it, a new credit replaces it, and the same credit is not retried
  for 30 minutes.
- After a spend, a free reading refreshes the login's new window state and is
  fanned out within its quota group, so routing sees the fresh week at once.
  Every spend pings ntfy with the login and the new weekly reset time, and
  emits a `reset_spent` event. A credit about to expire unspent (no rule
  fired, or a rule fired but the credit could not be spent, such as when the
  login is signed out) pings once per expiry (`reset_expiring` event) so Mike
  can still spend it in ChatGPT.
- D25 applies unchanged: per-account env via `usage.codex_env` (the env
  construction shared with the Codex probe), work logins with their own CLI
  home, personal means the default login, API billing keys stripped.
- The Console Capacity page shows banked resets per Codex login with a
  humanized countdown to the next expiry.
- The pass is silent-safe: one broken login or failed call never blocks the
  others or the tick; nothing is spent on stale readings (fail closed).

**Claude logins (mahler#1598, 2026-11-18).** Claude now banks reset grants
too, so the same pass covers each Claude subscription login (one per account
and quota group; API-credit platforms, D41, are excluded) with rules (a) and
(b) unchanged:

- Reading: the zero-token `GET /api/oauth/usage?cedar_ember=1` read
  (`platforms.oauth_usage`) also parses `cedar_ember`. Only an `eligible`
  object whose every grant validates counts; anything missing, null or
  malformed means no credits. A grant counts when `usable_now` is true,
  `paused` is not, and `resets_left > 0`. The count and expiries (never grant
  ids) are kept under `claude:quota:<platform>` across the login's peers.
- Spending: `POST /api/organizations/<org>/reset_rate_limits` with
  `{"program": "cedar_ember", "grant_id", "request_id"}` (as t3code's
  `claudeResetCredits.ts` sends it), the login's own OAuth token and the
  `oauthAccount.organizationUuid` from its own `.claude.json`. Only the
  earliest-expiring grant the same-tick targeting read shows usable *with* an
  `ends_at` is spent — mirroring Codex's "known expiry" proof. Only `reset`
  counts as spent; `already_used`, `not_limited`, `cooldown`, `ineligible`,
  `unavailable`, HTTP 429 and 401/403 end the attempt without a retry loop.
  The endpoint is undocumented and may change without notice: an unknown
  answer is never a spend.
- The attempt key is `reset:attempt:claude:<account>` — namespaced because a
  personal login has both a Codex and a Claude credit, and one shared key
  would let each kind's attempt clobber the other's 30-minute back-off. A
  retry on the same grant reuses its `request_id`; a fresh one is minted after
  a successful `reset`, since one grant can hold several resets.
- D25: the token comes from the login's own credentials source
  (`usage.claude_oauth_source`) and the org id from its own config dir; a work
  account with neither never falls back to the personal keychain or
  `~/.claude.json`. The Capacity row shows the banked count and countdown.

### D36 — Learn each login's best warm-up time, data only (mahler#536)

Decided 2026-09-28 (mahler#536). The warm-up nudges (D34) fire at a fixed
clock offset, but Mike's real first use of each login varies. Mahler should
learn each warm-up target's best warm-up time from data and report it — never
change any schedule on its own. Mike decides later, after a month of data,
whether to act on the report.

- **Report only.** The learned time is persisted under
  `warmup:learned:<target>:<weekday|weekend>` and read by the CLI (`mahler
  warmup` prints the learned report above the live pass) and the console
  Capacity view. No scheduling code reads it; the learned value never changes
  a window, a fire time, or a guard.
- **The rule** (pure, tested in isolation): for days with a first-use time F
  and an exhaustion-driven end E, the candidate warm-up is W = F + E − 5h,
  clamped to [F − 4h30, F − 30min]; days without exhaustion fall back to
  W = F − 3h; the learned time is the 15-minute-rounded median of the
  candidates over a 30-day window, needing at least 5 days with use — below
  that the report says so and keeps the configured time. Weekends with no use
  report "off". Relearn runs once a day, first tick at/after 03:00 local.
- **Signals are read-only.** First use per day comes from Claude Code
  user-message timestamps only (the `type`/`role` marker and the `timestamp`
  and `cwd` fields — never message content), plus the ledger's
  `human-use`/`human-out` events. A transcript that mentions Mahler's own
  worktrees (`config.WORKTREES`) or a temp dir anywhere is excluded whole:
  worktree transcripts carry timestamped queue-operation records with no
  `cwd`, so per-line checks would let an autonomous run count as human use.
  Non-user records (queue operations, tool traffic) are ignored too, for the
  same reason. Ledger events are bounded by the same 30-day window as the
  transcripts, so stale signals age out of the report. Files untouched since
  the window start are skipped by mtime before parsing.
- **`human-use` events are per quota group (D25).** A 5-hour usage rise (or a
  reading at/above 90%) on a login with no live Mahler run means Mike is
  using the account elsewhere; the detection lives in `usage
  .note_human_rise` and is shared by the Claude, Codex and Antigravity probe
  paths. A rise while one of the group's platforms has a live run is never
  human (it is Mahler's own turn), and a rise within 2h of a warm-up nudge
  on the same group is never human either (the nudge's own small turn).
- **Fresh vs stored.** The CLI computes the learned lines fresh from the
  signals; the console reads only the persisted kv (state is rebuilt per
  request and must never rescan transcripts).

### D39 — Cross-project practices audit: evidence and proposals only

Decided 2026-10-06 (mahler#743, contract in mahler#753). Mahler sees practices
across projects, but green CI can mean no tests at all. A global
`practices-audit` pass will expose these gaps without silently standardizing
repositories. The read-only scanner and proposal engine shipped in #754;
cadence/tick integration is now implemented in `practices_audit.queue`. They do not
change D18 merge behavior.

**Finite scope and checklist.** The runtime inventory is exactly
`config.enabled_projects(cfg)`, using each project's configured repository and
path. The discovery snapshot in #743 is not an allowlist; report snapshot
repositories outside that inventory as skipped. Do not discover or enable
additional repositories. `config.PRACTICES_AUDIT_CHECKS` fixes these seven stable
identifiers; they are not configurable or entries in `maintenance.passes`:

| Check ID | Mechanical question and evidence |
|---|---|
| `ci-tests` | Does PR CI run tests, beyond a build? Cite workflow triggers, jobs and test commands or referenced scripts; a workflow name alone proves nothing. |
| `agent-instructions` | Is AGENTS.md the instruction source of truth, with CLAUDE.md a pointer or identical copy? Missing AGENTS.md, divergent content, or effective AGENTS.md exceeding 150 lines is a gap; cite the resolved source and line count. A one-line pointer is valid, but its effective target must meet the <= 150-line budget. Keep detailed protocols in linked docs. |
| `mahler-guidance` | Is the canonical Mahler participation guidance below present and current in the effective agent instructions? Cite missing or stale markers. |
| `verify-command` | Is a verify command documented in agent docs or `.mahler/project.toml`, consistent with the effective configured `verify`, and run by PR CI? Cite commands and paths; a configured command absent from both docs and CI is a gap. |
| `tracked-secrets` | Do tracked files contain suspected credentials or private data contrary to D4? Report candidates for review, never assert that heuristics prove absence of all secrets. History scanning is outside this initial check. |
| `branch-protection` | Are default-branch protection and required checks consistent with D18's squash merge and test gate? Cite GitHub settings and check names; unavailable or unsupported settings are unknown, not a pass. |
| `quality-gates` | Does PR CI invoke complexity or duplication analysis (radon cc, xenon, lizard, jscpd, flake8 with --max-complexity, or pylint explicitly enabling duplicate-code/R0801)? Cite workflow lines and tool commands, including resolved package/shell scripts. Recognized invocations pass; absent analysis is a gap; unresolved execution is unknown. This proves tool invocation, not baseline comparison semantics. Proposals recommend regression comparison against the base branch, starting report-only, then blocking new regressions rather than absolute legacy thresholds. |

Canonical guidance for `mahler-guidance` is the following contract, with the
project name substituted: interactive sessions use `mahler claim <project>#N`
before work, `mahler heartbeat <project>#N` while working, `mahler ship
<project>#N` after pushing, and `mahler release <project>#N` when stopping
unfinished. Work uses branch `mahler/<N>-short-slug` and PR body `Fixes #N`.
Autonomous build runs verify and commit locally, then end with a STATUS line;
the conductor snapshots, pushes, opens, reviews and merges their PR (D18).
A pointer to canonical instructions is followed before checking these markers, rather than flagged
as missing text in the pointer file itself.

Each project produces one result per check: pass, gap, or unknown, with cited
file/line, command or API evidence and a reason. Ambiguous workflow semantics,
unavailable metadata and suspected secret matches remain explicit review
candidates, never clean compliance claims. Secret evidence contains only path,
line, detector ID and redacted context, never candidate values in reports,
issues, logs or errors. Checks are cheap, deterministic and standard-library;
model judgments about test quality or spreading practices are deferred.

`mahler.practices_audit.scan` reads that configured inventory;
`scan_project` provides the seven-result mechanical check for one policy and
GitHub client. Literal PR workflow commands and referenced package/shell
scripts supply CI evidence. Conditional, dynamic, reusable or otherwise
unresolved execution is unknown; arbitrary Python runner control flow is not
inferred. The tracked-text scan excludes recognized binary assets; unrecognized binary,
unreadable and over-2-MB files produce explicit unknown evidence. An optional,
versioned (`version: 1`), tracked
`.mahler/secret-reviews.json` manifest allows recording explicit reviews of
proven non-secret candidates (runtime expressions, prose/examples, synthetic test
fixtures). Each entry binds an exact repository-relative path, complete-file
SHA-256 byte digest, line number, detector ID (`credential-assignment`,
`credential-shape`, or `private-key`), and a nonempty safe rationale. Candidate
values are never stored in the manifest, and the manifest is scanned like any
tracked file. Reviews apply strictly to exact matching candidates in unchanged
files; changed files, moved lines, and new candidates remain findings. Malformed
schemas, unsafe paths, invalid detector IDs, and duplicate entries are rejected
with a redacted unknown diagnostic. Stale reviews (unmatched against current
candidates) remain visible as diagnostics and prevent a clean pass. The check
preserves `gap > unknown > pass` precedence: unreviewed candidates yield `gap`,
while unrecognized binary or oversized files and review metadata diagnostics yield
`unknown`, exposing the count of reviewed candidates without asserting that the
repository is credential-free or proving absence of secrets. Instruction pointers
are local, cycle-bounded and cannot escape the configured repository.

Documented architectural decisions/exemptions in `.mahler/project.toml`,
`docs/DECISIONS.md`, `DECISIONS.md`, or effective agent instructions can resolve a
non-pass check to a cited pass. The scanner records that rationale explicitly; it
is not proof that an exempted mechanism exists. Recognized binary assets alone do
not prevent a clean tracked-text result.

**Global cadence, one anchor.** `config.practices_audit_policy` supplies complete,
independent defaults even for a minimal config: `enabled = true`, `project =
"mahler"`, `cadence_days = 30`, `merged_threshold = 20`, `cooldown_days = 14`.
The global `[practices_audit]` table overrides those fields; `enabled = false`
disables the entire pass. A missing or disabled anchor skips it. Per-project
maintenance disablement or pass selection does not change this global policy
or the enabled-project inventory.

Reuse D20's checkpoint keyed by `(anchor project, "practices-audit")`, with
`last_filed_at` and `merged_since`, and `Ledger.maintenance_due`. With no
checkpoint the pass is immediately due. Afterwards either elapsed cadence or
merged volume makes it due, but the cooldown is a separate minimum interval
that neither trigger bypasses. Only conductor-confirmed shipped PRs in the
anchor increment its counter, once per merge; other projects' merges and raw
runs do not. The anchor obeys the same one-open-`pass:*`/one-pass-filed-per-tick
gate as D20 and the platform audit. This is a distinct global pass, not another
per-project maintenance pass or a platform-tier audit.

**Report, proposals and deduplication.** Create the anchor audit report first,
labelled `pass:practices-audit`, then create or reuse one proposal in the
*affected repository* per project/check gap or unresolved evidence question.
The report lists the inventory, results, skips, errors and proposal links.
Each proposal links back to that report and includes evidence, a recommended
change and an executable acceptance check. Proposals carry `type:chore`,
`size:m` and `p2`; they are ordinary remediation issues, not additional
`pass:*` audits. For both reports and proposals, consult the destination's
`config.project_policy`: when `scope == "label"`, include its `scope_label`.
Thus groundwork/phish-in receive `mahler` under their label policies (#605),
and custom labels work without any hard-coded repository names.

The durable deduplication identity is `(configured project name, check ID)`,
encoded in an issue-body marker, scoped to the affected repository. Look for
that marker in open **and closed** issues before creating anything; titles and
an in-memory cache are insufficient. Reuse an existing matching issue even
when closed, link it from the current report and attach the current audit link
and evidence without automatically reopening it. A repeated or recurring gap
must not create another issue. Multiple evidence locations for one check stay
in that single proposal. Failed/incomplete issue lookup must not be interpreted
as absence. GitHub markers preserve reuse across restarts and partial retries.

`file_audit` creates the anchor report before proposals and returns its URL,
proposal links and filing errors. A caller resuming partial filing supplies
`report_url`; it must persist that identity and retry errors as part of the
#755 scheduling work. Closed proposals receive current evidence as a comment
without reopening. When a check becomes pass, an existing open proposal is closed
with resolution evidence; this changes issue metadata, not repository contents.
Failed marker lookup never creates a replacement issue.

Reset the D20 checkpoint only after the anchor report is successfully filed;
failed report creation and dry runs leave it unchanged. Persist the report
identity and incomplete filing work so retries resume that audit and reuse
markers without requiring a new cadence trigger or another report. Complete
projects proceed even if another project's read or filing fails; failures stay
visible as errors/unknowns, never empty successful scans. Dry run reports
intended work without GitHub or ledger writes. A no-gap run still records an
anchor report and advances its checkpoint, avoiding a due-on-every-tick loop.

**Proposal-only boundary.** The audit may read evidence and write audit/issues,
labels, links and its own execution checkpoints. It never edits repository
contents, agent docs, workflows, build scripts, verify commands, secrets,
protection/required-check settings or operator configuration. It never executes
repository commands or release jobs to establish evidence. Repository fixes
follow the normal issue → agent → conductor path; operator config changes remain
owner decisions. D4's earlier “no secret scanner” statement is amended only to
permit this read-only, redacted candidate check, not automatic remediation or
claims about Git history. No model calls enter the control plane.

### D40 — The desktop gate: GUI-driving work only when the mini is idle

Decided 2026-10-06 (owner; mahler#779). Couch-tour fix run 10977 ran XCUITest on the live
desktop while the owner was using the mini, and presence (D6/D23) only reads Claude
transcripts, not a person at the keyboard. This amends D11's GUI prohibition and amends D15's
locked-screen assumption in risk 8: agents may drive the GUI, but only through the gate.

- **Policy.** GUI-driving work (XCUITest including mixed `xcodebuild` schemes with UI targets,
  `scripts/smoke/run-mac.sh`, `run-smoke.sh`, computer-use) starts only when HIDIdleTime is at
  least `gui_idle_minutes` (default 15). The preferred windows are configured in `gui_window`
  (default `"00:00-06:00, Mon-Fri 11:30-13:30"` local, comma-separated list of ranges, optionally
  prefixed by a weekday filter like `Mon-Fri`, `Sat-Sun`, single day, or `Mon/Wed/Fri`, start
  inclusive, end exclusive, cross-midnight allowed and judged by the start day, `""` disables);
  it is enforced only for explicitly `--scheduled` calls (passing if any range matches), which also
  keep the idle check. Both settings are global `[defaults]` with per-project overrides.
- **Mechanism.** `mahler desktop` is advisory and reserves nothing; `mahler desktop run -- cmd`
  is authoritative: take one nonblocking `flock` (`desktop.lock` in the state dir, independent
  of project, account and worktree), make one fresh check, run `cmd` (no shell) in the foreground.
  The wrapper holds the lock fd itself and does NOT pass it to the child process.
  close_fds=True ensures no inherited fds leak, so the lock is released when the wrapper exits.
  The wrapper has no wait loop; a deferred deliverable waits in the ledger instead (D50).
  Exit 75 with a `GATE-DENIED <reason>` line = deferred, nothing launched; 2 = invalid;
  otherwise the child's status.
  When the lock is busy and no live `mahler desktop run` wrapper holds it, the gate reports
  the holding process's PID and command (via `lsof` inspection), and a single ntfy alert is
  sent per holder until the lock is released (deduplicated via a marker file in `config.STATE`).
  A holder that is an orphan (ppid 1) on the GUI-test daemon allow-list (`adb`, `simctl`,
  `emulator`, `qemu-system-*`) is released by the gate itself (`adb kill-server`, else
  SIGTERM), the lock is re-taken and a `desktop_lock_reclaimed` event is logged; the tick's
  blocked recheck then re-readies items parked on GATE-DENIED. Any other holder is never
  killed: once it has held the lock for `STRAY_LOCK_ESCALATE_HOURS` (2) it becomes a bad
  Needs-you banner and a `mahler status` warning with the exact one-line fix (mahler#2057).
- **Fail closed.** A missing, malformed, negative, ambiguous, failed or timed-out (5 s) probe,
  an unsupported host, bad config or an unknown project denies.
- **Launch-only.** The idle reading is taken once at launch: synthetic test input may reset
  HIDIdleTime, and returning human activity does not abort a running test. It is an
  enforcement boundary for commands that participate, not OS-wide interception; recipes must
  defer computer-use that has no supervised command to wrap. The gate never enters a
  password or grants macOS permissions. It may wake a display whose lock shield needs no
  password (D50).
- **Denial.** Skip the local GUI step, say so with the outstanding coverage, and name a CI UI
  job only with evidence it covers the skipped work. A skip is never a pass. A locked screen
  or a missing GUI session also denies, and a run whose deliverable *is* the GUI step parks
  until the gate opens instead of using up attempts (D50).
- Scheduling a weekly smoke inside the window (using `--scheduled`) stays in couch-tour#358.

### D41 — Team-plan API credits: credits first with grant-derived allowance (mahler#903)
**Status:** Amended (2026-12-23, mahler#2370): A lagging org reading no longer lets Mahler's own spend eat the safety margin.
**Status:** Amended (2026-12-04, mahler#1928): Grants may be synthesized and the allowance derives from the grant.
**Status:** Amended (2026-12-04, mahler#1927): Eligible credits go before Claude subscriptions for every role.

With no hand-entered grant covering now, the gateway spends against a *synthesized* monthly grant on the anchor cycle (pool = the larger of `presumed_monthly_usd` and the latest already-started hand-entered amount); a hand-entered grant covering now still wins and keeps its stable ID and exact boundaries. Each snapshot records `grant_source` (`synthesized` or `hand-entered`); `grant_confirmed` stays true only for hand-entered grants (#1928). The allowance is derived from the grant unless `allowance_usd` is set explicitly, capped at the grant amount. `mahler status`, the console Capacity row and `pick_reason` show "credits first" and the grant source, or "no active grant" without a source, and the console run detail shows each run's recorded `cost_usd` (known zero shown as $0.00, unrecorded as unknown) (#1929). The credits-only funding answer, the per-request reservation ceiling, key and account restrictions, and the work-account scope are unchanged.

Eligible Team API credits (`api_credits` platforms on the pool's account, within the project's allowed accounts, pool state `ok`) now go immediately before the first Claude subscription (`kind == "claude"`, any account) for every role (build, fix, review, sort, plan) after measured ranking, D23 promotion and escalation filtering, whenever the pool is `ok`, not only near expiry. This is an authorized exception to route-list opt-in: an unpinned route containing a permitted Claude slot gains missing credits candidates just before it (also across a project's merged accounts). Routes with no Claude slot, pins, and omitted priority roles gain nothing; non-Claude candidates ahead of the first Claude stay ahead. Allowance, grant, credential, tier, hold and size gates remain authoritative; `claude-api` `max_size` is now `l`. Pool enablement and spending limits are unchanged.

Decided 2026-10-09 (owner policy in mahler#903); confirmed 2026-10-10 as D41 against the
shared counter (`mahler next-id mahler D` → 42, i.e. 41 was already spent on this decision).

**The funding-source question is answered: "Yes, credits only."** The linked Console org
holds no purchased credits, auto-reload or invoiced overage, so an exhausted promotional
balance fails the request instead of spending real money. This is a confirmed account fact
(D13), not a code-review gate — it is not re-asked, and the enforcement below does not depend
on it holding forever: the gateway's hard per-request ceiling, not this answer, is what keeps
a bug from spending real money if the org's funding ever changed without Mahler being told.
The Console workspace spend limit is *not* counted among the enforced bounds. On 2026-10-11 its
meter read $0.00 of $20.00 while the Admin Cost API attributed $1.031 to that workspace, so its
effect on credit-covered spend is unverified (and will not be tested by spending past it). The
enforced bounds are Mahler's own allowance and per-request reservation ceiling, the credit
balance, and the absence of any payment method or purchased balance ($0.00 purchased, no payment
method, Console 2026-10-11). The workspace limit is kept as a belt-and-braces setting. The burst
runs on the org-level Cost API reading and does not need the limit raised.

The work Team plan comes with a pooled Claude API credit balance granted each billing cycle.
The credits expire at the
end of each grant and don't roll over.

- **Current grant (step 3).** `[[api_credits.grants]]` records hand-entered grants with
  `granted_at`, a conservative `expires_at` cutoff, and `pool_usd`. An entry covering now
  takes precedence; otherwise `current_grant(pool, now)` synthesizes a monthly grant using
  `cycle_anchor_day` and `cycle_anchor_time`, as described above.
  The first observed grant (`granted_at = "2026-10-09"`,
  `expires_at = "2026-10-15T00:00:00Z"`) used a conservative UTC-day cutoff.
  Each grant gets a stable id, and every reservation and settlement
  below is keyed by that id — a new grant never erases an old one's unresolved charges, and a
  late settlement after a grant's boundary still resolves against the grant it was reserved
  under, not whichever grant happens to be current when it finally arrives.
- **The harness's enforceable hook is a gateway, not Cline itself (step 2).** A post-request
  cost report or a watchdog kill cannot establish a hard cap — Cline has no per-run dollar cap
  and reports usage only at the end of a run. So `api_credits.Gateway` (standard library only:
  `http.server` + `http.client`) sits between the harness and `api.anthropic.com`. It is the
  only thing that ever holds the real workspace key; a run's environment gets a random local
  token (`gw.register(run_id)`) good only for that gateway, plus `ANTHROPIC_BASE_URL` (the
  configurable `base_url_env`) pointed at `http://127.0.0.1:<port>`. The `claude` CLI keeps its
  own ANTHROPIC_API_KEY stripped (D25's `CREDENTIAL_VARS`, which now also strips
  `ANTHROPIC_BASE_URL` from every other run's inherited environment). The gateway:
  1. Refuses anything but `POST /v1/messages` (`404` on any other path or method) and an
     unrecognized local token (`401`) — denying unsupported endpoints and credential reuse.
  2. Refuses a model outside `allowed_models` or `max_tokens` over `max_output_tokens`
     (`400`) — the model/token bound.
  3. **Reserves before forwarding**: `estimate_request_cost` prices the worst case — every
     byte of the serialized request body (system prompt, tool definitions, tool calls and
     results, not just message text) as an uncached input token plus a fixed overhead, every output token up
     to the request's own `max_tokens` — against the current grant's pricing table
     (`model_pricing`, overridable per model). `Ledger.reserve_credit` keys the reservation by
     `(group, grant_id, attempt_key)` inside one `BEGIN IMMEDIATE` transaction, so two
     concurrent requests competing for the last of the ceiling serialize instead of both
     clearing. The gateway serves each connection on its own thread (the Agent SDK holds one
     connection idle while opening another), and its handler threads share one ledger
     connection through a lock, as the Ledger's `thread_safe` contract requires (mahler#918). A refusal (`402`) uses the same "credit balance is too low" phrasing the real
     API uses, so existing log-based detection (`platforms.is_credit_exhausted`) still fires
     downstream. Each HTTP attempt mints its own `attempt_key` (`secrets.token_hex`), so a
     retry or an auxiliary call reserves separately rather than sharing one budget.
  4. Forwards with the real key, fully buffering the (possibly streamed) response before
     replying — one local hop makes that latency cost negligible, and it lets one synchronous
     handler settle the reservation before the client ever sees the response. A client
     wanting true token-by-token delivery would see it arrive all at once instead; accepted
     for a headless, non-interactive build harness.
  5. **Settles or releases, never guesses.** A parsed `usage` (JSON body, or accumulated from
     `message_start`/`message_delta` SSE events) settles the reservation at its actual cost.
     A non-2xx response with no usage — "credit balance too low", an auth rejection, or any
     other pre-usage error — releases it: nothing was spent. A 2xx with *no* parseable usage
     is logged as `credit_ambiguous` and the reservation is left `reserved`: an ambiguous
     outcome keeps counting against the ceiling rather than being assumed free (step 4). The
     same is true of a crash: a reservation nothing ever resolves just stays `reserved`,
     visible via `Ledger.unresolved_credit_reservations` and surfaced in `mahler status` and
     the console as a stuck-exposure warning.
  6. Reacts to exhaustion/auth-rejection in real time with the same kv keys and pings as the
     post-run log scan (`api_credits.mark_exhausted`/`mark_auth_parked`, shared by both paths
     so whichever notices first pings once).
  - **Live trial 1 (2026-10-10, synthetic, $0.10 cap, zero actual spend): Cline's direct
    `anthropic` provider cannot be redirected to the gateway — Cline is ruled out.** `cline auth
    -p anthropic -b <url>` refuses (base URL is only supported for OpenAI and OpenAI-compatible
    providers) and its `settings/providers.json` schema has no `baseUrl` for `anthropic`. The
    gateway recorded no reservations. Only `openai-compatible` accepts a base URL, which would
    need an OpenAI↔Anthropic translation layer; that route was dropped.
  - **Harness (2026-10-10, mahler#918): the Claude Agent SDK runner.** `sdk_runner/`
    (`mahler-sdk-run`, hand-installed with `uv tool install ./sdk_runner`, like `launcher/`;
    Mahler itself stays stdlib-only) runs the SDK, which reads `ANTHROPIC_BASE_URL` and
    `ANTHROPIC_API_KEY` — exactly what `runner.run_env` already sets for a credits platform
    (gateway URL and the run's local token). `sdk_runner/FINDINGS.md` records why: one real
    call with the workspace key was accepted with no "credit balance is too low" error. The
    org holds only these promotional credits, where uncovered traffic (Claude Code) fails
    outright, so acceptance means the credits cover it. A wire capture
    showed every request is `POST /v1/messages?beta=true`, auth via `x-api-key`. The platform
    kind is `agent-sdk` (`claude-api` no longer has a `provider`). The gateway accepts that
    path (and no other query string) and forwards the client's `anthropic-beta`,
    `anthropic-version` and `User-Agent` unchanged, because Anthropic tells covered Agent SDK
    traffic from uncovered Claude Code by them; it still never forwards the client's key. The
    adapter passes Mahler's deny-list as `--disallowed-tool` and has no resume. Kilo was
    verified as a working fallback harness if the SDK route stops being covered.
    `[api_credits] enabled` was held back until the live end-to-end trial below passed.
  - **Live trial 3 (2026-10-11, mahler#909 then #930, $3 ceiling): passed.** Run 11765 (#909)
    failed because the gateway died with its tick (mahler#951); after that fix, run 11801
    built #930 through the gateway: exit DONE, 13 reservations all settled, PR #966 merged.
    Console billing then showed $1.34 spent, a $0.00 purchased balance, no payment method and
    $258.65 of the $260 promotional credit left. Pricing the Console token export with D41's
    table gives $1.343, so the table is right. Per run, the gateway's settled amounts sit
    about 2% under real token cost and the Agent SDK's own `total_cost_usd` about 15% over;
    the allowance counts the larger, and the $10 safety margin covers the rest (mahler#968).
    At the time, the live allowance was $20 and `work-claude-api` was in no routing list.
  - **Live trial 2 (2026-10-10, mahler#918, $0.10 ceiling): passed, $0.0035 spent.**
    `sdk_runner/bootstrap/trial-918.py` ran one no-tools Sonnet call through a real
    `Gateway` with the workspace key. The gateway's own ledger shows two requests (Claude
    Code's side call and the turn), each reserved before forwarding ($0.0093, $0.0050) and
    settled at actual cost ($0.0025, $0.0010). The pair overlapped in flight, on real
    traffic. The no-cost dry runs before it found three gateway defects, all fixed with
    regression tests: a single-threaded server that hung on the SDK's second keep-alive
    connection, unserialised handler threads on one ledger connection, and a worst-case
    estimate that ignored tool definitions and tool results (~76 KB per SDK request). What's
    left is the end-to-end trial through a real Mahler run.
  - Trial 1 also corrected the pricing table: `MODEL_PRICING["claude-sonnet-5-5"]` was a guess
    before this trial; Cline's own model registry reported `input:2, output:10, cacheRead:0.1,
    cacheWrite:2.5` (USD/MTok), now the confirmed values. `claude-opus-5` and `claude-haiku-4-5`
    remain unverified estimates.
- **Work account only (D25/D26).** `claude-api` is a disabled base in DEFAULTS and in no
  default route. Live config defines `work-claude-api` (`from = "claude-api"`,
  `account = "work"`). Validation refuses to enable a credits platform on any account other
  than `[api_credits] account`, and that account can't be personal. Routing, pins and the
  runner's account check work as for every work platform. `gateway_host` is validated to be
  loopback-only (`127.0.0.1` / `localhost` / `::1`) — the gateway holding the real key must
  never bind a routable interface.
- **The lines, in dollars, scoped to the current grant.** `Ledger.credit_exposure(group,
  grant_id)` is the authoritative total for gateway-mediated spend: every reservation's
  amount (its settled cost once known, else its worst-case estimate while still `reserved`)
  that isn't `released`. Mahler's own priced runs (`runs.cost_usd`, an unpriced run counting
  as `run_reserve_usd`) and the Admin Cost API's workspace figure are independent cross-checks
  that can only push the displayed `mahler_spend_usd` up, never down (D8) — whatever either
  sees beyond what the reservation ledger already covers shrinks a *new* reservation's room by
  the same amount (`reservation_ceiling_usd`), so the gateway's atomic check and the displayed
  "remaining" figure always agree. Outside the burst, the remaining headroom is `allowance −
  Mahler's spend`. It is also capped at `pool − margin − max(org spend, Mahler's spend)`, where org spend counts
  only from a fresh reading, so teammates' spend can close the allowance too and a lagging
  reading can't hide Mahler's own. Inside the burst window, with a fresh org
  reading, the same allowance and pool headroom limits apply. A new run starts only if
  headroom minus `run_reserve_usd` for each live run still covers another reserve (soft). At
  zero, running work yields (hard, via the watchdog).
- **The org reading** comes from `GET /v1/organizations/cost_report` with the admin key
  (`mahler-anthropic-admin`, conductor-only, never in a run's env). Daily buckets start from
  the current grant's `granted_at` floored to its UTC day, so it can only overcount. Amounts
  are decimal strings in cents, paginated with `has_more`/`next_page`, and grouped by
  `workspace_id` to split out Mahler's own. It is cached 15 minutes (5 while a credits run is
  live), never polled more than once a minute, and older than 60 minutes it counts as unknown.
  Only aggregate amounts are kept, nothing per person. This is a narrow, deliberate exception
  to D25's "no colleagues' usage is queried": the pool is shared, so a burst needs the org
  total.
- **Fail closed (D8).** A key the daemon can't read makes the platform unavailable; a stale
  or unknown org reading never enables the burst and the line stays at the allowance.
  A locked login keychain (`security`: "User interaction is not
  allowed", -25308; this is what an ssh session on the mini sees) gets its own ping saying so,
  and is rechecked once every 15 minutes, never with a prompt. "Your credit balance is too
  low" marks the pool exhausted until the grant resets. An authentication failure (expired or
  revoked key) parks the pool and pings. While parked, one free `GET /v1/models` every 6 hours
  is the only retry. Neither counts as an item attempt.
- **The gateway is its own process (mahler#951).** It was first a thread in the daemon, and
  trial 3 (2026-10-11, run 11765) showed why that cannot work: `mahler tick` is a one-shot
  process and a run outlives it, so the gateway vanished seconds after launch. The run made
  five requests, then every request was refused until the SDK gave up (exit 1), and the
  verify-green fallback hid the failure. Now a launch starts a detached `mahler gateway
  <platform>` (no launchd change: the tick spawns it with `start_new_session`). It publishes
  its port in `gateway-<group>.json` under `~/.mahler/`, answers `GET /_mahler/health` so a
  recycled port is not mistaken for it, and exits after 15 minutes with no active credits run
  and no request. Run tokens live in the ledger (hashed) so the tick can register one and the
  gateway honour it. A launch that cannot bring the gateway up fails at once, before the run
  starts. A run that still ends on a refused connection is flagged, pinged once and retried;
  the verify-green fallback never accepts it. A daemon restart no longer drops the gateway,
  but a long-lived gateway keeps its old code and config until it idles out or is stopped:
  after changing `[api_credits]` or self-updating onto a gateway fix, `kill` the process named
  in the state file.
- **Key expiry, including the two credentials' different precision.** The inference key's
  exact expiry is known (2027-10-16T20:00-04:00); the admin key's is date-only, so its
  warnings use the same conservative start-of-day cutoff pattern as a grant boundary. Mahler
  pings 14 days before each, then daily from 3 days before (and daily after expiry),
  deduplicated by stage and date so a restart never repeats a day's ping. `mahler status` and
  the console show both expiries within 30 days, alongside spend so far, the line in force,
  org spend and its age, and the grant's end. `mahler status --json` carries the same snapshot
  under `api_credits`.
- Credits-first routing replaces the old build-only burst promotion, as described above.

#### History

Superseded 2026-12-04: The "confirmed grants only" policy and fixed $20 allowance gave way to grant-derived allowances.


### D43 — Operator-started discussions: issue-only workers (mahler#921, #922)

Owner-approved scope 2026-10-10 in #921; decision ID allocated with
`mahler next-id mahler D` for #922. The design and its issue-only discussion worker
are shipped and approved; #925 delivered the production console panel.

This amends D15 and amends D27 to permit a supervised discussion worker beside the console, independent
of the 60-second tick. Only an operator starts a turn. The HTTP server and tick make
no model calls. Discussion workers may read bounded repository/backlog context and
file, edit or answer issues using the project's GitHub identity; they cannot manipulate
builds, leases or merges. A restricted tool server enforces the allow-list in code,
with native engine bypass tools disabled; a recipe alone is not the boundary.
Existing console origin/header/network checks continue to apply to discussion POSTs.

Funding follows the immutable project/account binding (D25/D26): personal projects
use only the personal Claude subscription, counted as operator usage against the
Claude reserve; work projects use only the Agent SDK via the D41 gateway. Its atomic
reservations, grant checks and allowance caps apply unchanged. No paid fallback, no
cross-account fallback and no real-money spend (D8). Work enablement waits for the
existing gateway/SDK prerequisites and capped trial evidence; personal can ship first.

The [v1 contract](docs/console/discuss.md) specifies terminal assistant text, engine
session ID, confirmed issue URLs and success/error, explicit retries, a 120-second
turn deadline, 8,000-character input and 100-turn session limits, with one active turn
per session. Project and account are immutable on resume. Confirmed tool receipts,
not model claims, establish issue writes; durable mutation IDs reconcile retry ambiguity.
Owner answers and issue relationships survive edits. Worker failure cannot crash tick.

The [phone](docs/console/screens/discuss-phone.svg) and
[desktop](docs/console/screens/discuss-desktop.svg) mockups were approved as part of
#925, and the production panel code is shipped. They document the delivered console
experience alongside the v1 contract.


### D44 — Repo lesson candidates: portable, scanned, advisory until gated (mahler#1054, #1055)

Allocated with `mahler next-id mahler D`. This is a design contract; the build
issues split from #1054 implement it. It refines D11 (recurring escapes become
gates, not prose) and reuses D20's evidence-backed filing and D39's
proposal-only, durably deduplicated model. A lesson is a **candidate
observation**, never policy: it stays advisory until a mechanical check ships.

**Storage: one canonical path and schema.** Lessons live in the managed repo,
committed through the normal PR path, at `.agents/skills/<name>/SKILL.md`
(Agent Skills layout). `<name>` is lowercase `[a-z0-9-]`, 1–64 chars, equal to the
directory name, and prefixed `lesson-` so Mahler can tell its own from human
skills. Required frontmatter: `name`, `description` (≤1024 chars, says when to
use it). Mahler adds `metadata:` keys `mahler-id` (the dedup identity below),
`created` and `updated` (ISO dates) and `source` (issue/PR numbers). The body
is short Markdown: the trigger, what went wrong, the corrective step. Archived
lessons move to `.agents/skills-archive/<name>/` (outside every discovery path).
Nothing is ever deleted by Mahler.
The scanner separately warns, without affecting availability, when a body has
at least three issue/PR references or more than half its sentences are dated;
keep incident references in `metadata.source`.

**Platform compatibility (checked 2026-10-13).** Format support is not discovery:
each kind is native, a Mahler fallback, or unsupported. The fallback is the
*catalog*: at launch Mahler appends to the run prompt the name, description and
repo-relative path of each **scan-passed, non-archived** lesson, and tells the run
to read the file when relevant. Evidence is primary docs or an installed-CLI probe.

| Kind | Mechanism | Evidence |
|---|---|---|
| `codex` | Native `.agents/skills` | OpenAI Codex skills docs; codex-cli 0.154.0 installed |
| `copilot` | Native `.agents/skills` | GitHub Copilot agent-skills docs; copilot 1.0.84 installed |
| `agy` | Native `.agents/skills` | Google Antigravity skills docs; agy 1.3.4 installed |
| `kilo` | Native `.agents/skills` | Kilo skills docs; kilo 7.8.8 installed |
| `cline` | Native `.agents/skills` | Probe: installed cline 3.0.71 `@cline/shared` `storage/paths.d.ts` states `.agents/skills` is honored by skill discovery; Cline docs list `.cline/skills` as the documented path |
| `vibe` | Native `.agents/skills`, trusted folders only | Mistral Vibe skills docs (project `.agents/skills`, `.vibe/skills`; only when the workdir is trusted, which Mahler's `--trust` run flag provides); vibe 2.25.8 installed |
| `claude` | Catalog fallback | Claude Code documents `.claude/skills`, not `.agents/skills`; claude 2.1.296. Mahler does not copy or symlink into `.claude/skills` |
| `agent-sdk` | Catalog fallback | `sdk_runner` uses `setting_sources=["project"]` at most, which reads `.claude/` only |
| `kiro` | Catalog fallback | Kiro docs list `.kiro/skills`, no `.agents/skills`; `kiro-cli` is not installed on this host, so there is no probe |

A kind whose native claim later fails a probe moves to the catalog fallback. The
fallback is the safe default for any kind not listed. Native-discovery kinds still
get no catalog line, so the same lesson is not loaded twice.

**Launch-time trust: fail closed.** Native discovery reads the worktree directly,
so Mahler cannot rely on filtering the prompt alone. Before every launch the
scanner reads each `lesson-*` skill from the **base ref** (the merged `origin/<base>`
tree), never from the run's own branch, and checks it as data. Runs often start on an
existing issue/PR or snapshot branch (build, fix, design, review), so the worktree may
hold branch-local lessons the scanner never saw. The rule is therefore on what the
worktree exposes, not on where the scanner read: after the worktree is prepared and
before launch, every `lesson-*` directory in it (any `.agents/skills/lesson-*`
present, including ones added or modified on the branch) must be **byte-identical to
its scan-passed base version**. Any branch-local lesson that is new, differs from base,
or has a base version that failed the scan is **suppressed**: removed from the
working tree with sparse-exclude/skip-worktree so the removal is never staged, committed
or snapshotted as a deletion, and left out of the catalog and usage rows. It reaches a
native loader only after merge and a passing scan. The check is as follows:
(a) schema: frontmatter, name/directory match, size ≤ 8 KiB, no extra files beside
`SKILL.md` (no scripts, no symlinks); (b) injection: instructions to ignore, override
or reveal prior/system instructions, role or tool-permission changes, hidden
Unicode/bidi/zero-width text; (c) exfiltration: URLs, hosts, or commands that send
files, env vars, tokens or logs outward (`curl`, `wget`, `nc`, `scp`, webhooks);
(d) destructive commands: `rm -rf`, `git push --force`, `git reset --hard`, `sudo`,
`DROP`, disk or credential-store writes; (e) secrets via `redact.py`. Any hit, any
parse error and any scanner exception means **unsafe**. An unsafe lesson is
**unavailable to the run**: it is left out of the catalog and the run's worktree is
created with that skill directory removed (sparse-excluded) so native loaders cannot
see it. Mahler records the lesson, rule ID and redacted evidence in the ledger and
files one `mahler`-labelled issue per lesson per content hash. If the scanner itself
cannot run, no lesson is loaded for that launch; the launch proceeds without lessons.
If suppression itself fails for any lesson, the launch proceeds with
every `lesson-*` directory removed from that worktree, or does not launch if that also
fails. A run's own newly written lessons, and lessons carried on an unmerged branch,
take effect only after merge.

**Writing: patch before create, same PR.** `build.md` and `fix.md` tell a run that
finishes an issue with a reusable, non-obvious lesson (not task-specific, not
already enforced by a gate) to first search `.agents/skills/lesson-*` and the catalog
for the same trigger and patch that file, bumping `updated`; only if none matches
may it create one. The change goes in the same branch and PR as the work, so
independent review (`review.md`) sees it and the squash merge is the only path in.
A run may touch at most one lesson per issue and never the scanner, archive or
`.mahler/` files. A lesson that restates a mechanical check is rejected in review.

**Usage evidence.** At launch Mahler records, per run, the lesson names and content
hashes it exposed (native kinds: all scan-passed lessons in the tree; fallback kinds:
the catalog) in a ledger table keyed `(project, account, lesson, content_hash, run)`.
"Loaded" means exposed, not read: no kind guarantees a read signal, and a run that
cites a lesson in its final summary is recorded as `cited` where its transcript allows.
Usage is counted only from runs of the same project and account.

**Curation clocks.** Computed by D20's maintenance pass, in UTC calendar days from
`last_used = max(created, updated, latest cited run)`; exposure alone does not
refresh it. A lesson is **stale** at ≥14 days with no cite and **archived** at ≥30
days with no cite. Archiving is a PR that moves the directory to the archive path
(git history keeps it); Mahler never deletes. An edit or cite resets both clocks, and
an archived lesson is restored by moving it back, which resets them.

**Consolidation.** Before any merge, rewrite or dedupe of lessons, Mahler writes a
snapshot to `.agents/skills-archive/_snapshots/<UTC timestamp>/` containing every
affected lesson verbatim, and commits it in the same PR as the consolidation. A
consolidation without its snapshot fails the scanner's PR check. **Dedup identity:**
`mahler-id = sha256(project + "\n" + normalized trigger sentence)[:16]`, where the
trigger is the lowercased, whitespace-collapsed first sentence of `description`.
Two lessons with one identity in a project are merged, never both kept.

**Promotion to gates (D20).** D20's pass counts, per `mahler-id` over a trailing
90 days, distinct *evidence events*: merged runs that patched the lesson, `cited`
runs whose own fix PR was a follow-up to a regression in the same area, and reopened or
`Escape cause` issues naming the lesson. At **≥3 distinct events across ≥2 distinct
issues** the pass files one proposal issue (`mahler`-labelled) naming the lesson, the
events as links, and one named mechanical gate (a test, CI step or lint, with a path
and command for the check). Deduplication key: `lesson-gate:<project>:<mahler-id>`,
stored durably as in D39; at most one open proposal per key, and a closed proposal is
re-filed only after 3 *new* events. Proposal only (D39): D20 never edits CI or merges.
The lesson stays advisory, and keeps being loaded, until a PR adds the check;
that PR then archives the lesson. A gate that cannot be named is reported as such,
not guessed.

**D25 isolation.** Lessons and usage rows are scoped to one configured project and
its account binding. The scanner, catalog, usage table and D20 pass read only that
project's repo and rows; there is no global lesson index, no cross-project
deduplication, promotion or "similar lesson" suggestion, and no lesson text in any
cross-project report, digest or notification (D39's audit sees only counts and
names, never content). Personal and work projects are never mixed in a prompt, ledger
query or issue. A lesson never moves between repos automatically; a human copies
it, in a PR in the target repo.

**Out of scope here.** Scanner, loader, usage table, curation pass, gate proposals
and recipe edits are separate build issues.

### D45 — Net backlog: open-count deltas from hourly ledger snapshots (mahler#1104)

Allocated with `mahler next-id mahler D`. The digest and console show, per
project, the **net backlog** (issues opened − closed) over 24h / 7d / 30d. It is
the change in the in-scope open-issue count between two snapshots: the newest,
and the latest one at or before the window start. That difference *is* opened
minus closed, so no separate cumulative counters are kept.

- **No extra GitHub calls (#1098).** `sync` already has the open issues in hand;
  it records `len(issues)` (or the in-scope count for `scope = "label"`
  projects) in `backlog_snapshots`. A 304 tick reuses the last count. The
  console and digest read only the ledger.
- **Hourly, 35-day retention.** At most one row per project per hour; rows older
  than 35 days are pruned on write.
- **Short history is flagged, never passed off as a full window.** When no
  snapshot reaches the window start, the oldest is used and the figure carries
  "only Nd of history". History starts when this shipped; nothing is backfilled.
- A snapshot failure is logged and never breaks sync.

### D46 — Trust-gated public issue intake (mahler#1126, #1134)
**Status:** Amended (2026-12-23, mahler#2356): Hidden-marker lookups count only a trusted actor's or Mahler's own configured account's or App's marker.
**Status:** Amended (2026-12-23, mahler#2355): The configured App's `<slug>[bot]` comment login is trusted for D10 completion evidence, not for agent comment context.

An issue is admitted when its GitHub `authorAssociation` is `OWNER`, `MEMBER`,
or `COLLABORATOR`, or its author login matches the repository owner or the
authenticated GitHub identity configured for that project. For issue admission
only, a configured GitHub App's `app/<slug>` author login is trusted too. The
slug is derived from that App's authenticated metadata and cached per App; it is
never hard-coded or inferred from another installation. Association and login
matching use one shared deterministic actor predicate. Failure to resolve either
configured identity cannot turn an unknown author into a trusted one, and other
Apps and bots (including repository Actions identities) remain untrusted. The
App identity is not added to comment trust: Mahler-authored agent notes remain
outputs rather than instructions in later agent context. It is trusted, as
`<slug>[bot]`, only as an author of D10 completion evidence and of hidden markers.

Hidden markers (`<!-- mahler:... -->`) are how Mahler finds the issue or comment it
already wrote, and some are predictable. `issue_by_marker` and `find_comment`
therefore skip a match unless a trusted actor, or the project's own account or App
(`<slug>[bot]`, never the bare slug), wrote it. When an identity lookup fails and
the only matches are unattributed, the lookup raises instead of reporting "not
found", which would make the caller file a duplicate. A marker found this way is
still not agent context.

An otherwise-untrusted issue is admitted only when it carries the project's
configured `scope_label`, a collaborator-controlled GitHub action. Mahler state
labels and `Part of` relationships are never opt-ins: intake trust is classified
before scope inheritance and planned-child detection. Other untrusted issues
are held in the ledger as non-schedulable `parked` items, with the author,
association, and opt-in label shown in the console. A later trusted author or
scope-label opt-in resumes normal intake.

GitHub's open-issue payload identifies the issue author but does not reliably
identify who last edited the current body. Once an issue is admitted, its
current body remains admitted after later edits by another actor; reconstructing
body-edit provenance is outside this decision.

### D47 — Repository-scoped GitHub App tokens for agent runs (mahler#1143, #1128)
**Status:** Amended (2026-10-25, mahler#1265): Project-bound fine-grained PATs are supported for work projects.
**Status:** Amended (2026-10-23, mahler#1211): Copilot receives project GitHub identity through its private hosts file.

This amends D14's original GitHub authentication assumption for agent runs.
Allocated with `mahler next-id mahler D`. Coding agent runs (sort, build, fix,
review) require GitHub API access for issue triage, comments, labels, and
context, but must operate under least privilege. An agent run must never receive
ambient human credentials (`GH_TOKEN`, `GITHUB_TOKEN`, keychain, or saved CLI
state), conductor-level permissions, or access to repositories outside its own
project.

- **Finite permission set.** Minted agent tokens request only the capabilities
  required by recipes:
  - `metadata: read`
  - `contents: read`
  - `issues: write`
  - `pull_requests: read`
  - `checks: read`
  - `actions: read`
  All other capabilities are excluded: `contents: write`, `administration`,
  `secrets`, and `workflows` are never granted.
- **One-repository restriction.** Every scoped token request restricts access to
  exactly one repository (`repositories = [repo]`). Tokens never span multiple
  repositories or organizations.
- **One-hour GitHub expiry.** Scoped installation tokens carry GitHub's maximum
  one-hour (60-minute) lifetime. Mahler caches valid tokens privately and refreshes
  them 300 seconds before expiration.
- **Conductor-owned pushes (D18).** Agents build, the conductor ships. Git pushes
  remain strictly conductor-owned operations performed through conductor credentials
  or push direct subprocesses. Agent tokens cannot write contents or push refs.
- **Fail-closed credential boundary.** If a GitHub App is missing, misconfigured,
  JWT signing fails, scope input is invalid, or token exchange fails, the request
  raises a secret-safe error and fails closed. Mahler never falls back to an
  ambient human credential or unconfined token.
- **Private cache isolation.** Scoped tokens are cached under
  `$MAHLER_HOME/github-app-tokens` in files with `0600` permissions within a `0700`
  directory. Cache keys incorporate the app ID, installation ID, repository name,
  and a SHA-256 hash of the exact scope. A scoped request can never read or reuse
  a broader conductor token or a token minted for a different repository or scope.
- **Fine-grained PATs for work projects** (mahler#1265, decided 2026-10-25). Work
  projects (google-chat-nav, google-workspace-connector, sit-stand-walk) use
  org-scoped fine-grained PATs, not an App. `[github_pats.NAME]` holds only
  `token_file` (and optional `repository`); a project binds with `github_pat = NAME`,
  never together with an App provider. The file must be a regular `0600` file owned
  by the current user and non-empty. A provider serves exactly one project and its
  `repository` must equal that project's repo. Mahler cannot narrow a PAT, so the
  owner creates it with the finite permission set above on that one repository. Any
  failure raises a secret-safe error (path and reason, never contents) and the launch
  ends, with no fallback to ambient credentials, `gh` login state or any App. The
  token reaches the run only as its `GH_TOKEN` (or Copilot's `hosts.yml`) and is
  registered with `redact.py`. Projects with neither an App nor a PAT remain on the
  transitional identity unless `require_scoped_identity` is set.
- **Per-role issue access** (mahler#2219, decided 2026-12-17). App tokens minted for
  `build`, `fix` and `review` runs carry `issues: read`; `sort` (and `discuss`) keep
  `issues: write`. PATs cannot be narrowed per role, so a `github_pats` project's runs
  keep the PAT's fixed permissions and still start. Every piece of agent-authored text
  reaches GitHub only through the conductor, passed through `redact.redact`: the
  `NEEDS-YOU` question, the `pr-body.md` and `manual_steps` text merged into PR bodies, and
  the issue drafts of Decision 2350.
- **Copilot keeps its own login** (amended mahler#1211). Copilot CLI signs in with
  `COPILOT_GITHUB_TOKEN`, `GH_TOKEN` or `GITHUB_TOKEN` before its stored login, and it
  refuses an App installation token ("Access denied by policy settings"). So for a
  `kind = "copilot"` run, a token the run sets for `gh` (this App token, or another
  account's overlay token) goes into `hosts.yml` in the run's private `GH_CONFIG_DIR`
  instead of the environment. `gh` still acts as the project's identity, and Copilot
  uses the login under its own `COPILOT_HOME`. No other credential reaches the run. A
  refusal that still happens ends the run as `auth_denied`: no attempt is charged,
  and that platform is held for that project only (`auth_hold:<project>:<platform>`,
  6 h), so it keeps serving projects where its login works.

### D50 — Unattended macOS smoke: the desktop gate and a sleeping display (mahler#1172, #1173)

Decided 2026-10-21 (gate) and 2026-10-22 (posture, owner): full local macOS smoke runs on the
signed-in mini with its current settings, with no password on wake. couch-tour#686 (smoke for
v0.91) used all three attempts on 2026-10-20 at `CGSSessionScreenIsLocked=true`. A sleeping
display looks idle, so D40's idle check passed, the run started, and the smoke runner found
the lock shield. Android passed on the `phishin_test` AVD, but macOS never ran.
couch-tour#251 wants promotion gated on a smoke PASS, so macOS smoke has to run with nobody
present.

- **Why it was "locked".** With "Require password" = Never, a sleeping display still raises
  loginwindow's lock shield (`kLWLockFromDisplayDim`), and `CGSSessionScreenIsLocked` reads
  true. Any user activity lifts it in under a second with no password; the 2026-10-20 20:26
  unlock shows this. The display had been off since 08:03, so the 14:26 runs met the shield.
  It was no manual lock, and no Screen Sharing session either: the MBP's session connected at
  20:26 that evening and detached 2026-10-21 12:59.
- **The gate checks the session too.** Besides HIDIdleTime, `mahler desktop` now requires
  that this user owns the one console session, that login has finished, and that the screen
  is open (`ioreg -n Root -d1 -a`: `IOConsoleUsers`, `CGSSessionScreenIsLocked`,
  `IOConsoleLocked`). Unreadable readings fail closed. A shielded screen counts as open
  only when waking needs no password (`sysadminctl -screenLock status` says off). Then
  `run` declares user activity (`caffeinate -u -t 2`), waits 3 s and reads the session
  again, deferring if the shield is still up. A lock that needs a password always defers.
- **A deferred GUI deliverable parks; it doesn't fail.** When the GUI run *is* the task, as
  with a smoke run, the recipe ends `STATUS: BLOCKED desktop gate: GATE-DENIED <reason>`.
  Finalize accepts only that marker, which the gate prints with every denial and a child that
  itself exits 75 never prints. Prose about a locked screen keeps the ordinary BLOCKED path.
  It applies to build and fix runs after the usual stale-epoch checks. The item parks without
  charging an attempt and pings once. A PR fix run that ship.py charged at launch gets that
  charge back: `fix-charge:<run>` holds the counters from before and after, and the cycle's
  `:charged` mark is cleared so the relaunch is charged exactly once.
- **Unparking.** Each tick, `recheck_blocked` asks `desktop.run_check` as a `--scheduled`
  run would (desktop lock free, inside `gui_window`, idle, session open). Only when that
  passes does the item go back to `ready`, or to `verifying` for a PR fix run, so ship.py
  resumes its CI/review cycle instead of starting a fresh build. A gate that opens again
  the same night or during a preferred weekday window is used then: the issue asked for a retry
  in the next idle window, and that is the next one. A locked mini costs no runs, only a wait.
  `/mahler go` still resumes at once.
- **Options weighed.**
  - **Unlocked session, display asleep.** The display may sleep, but no screen saver, no
    "require password" on wake, and no auto-logout. *Chosen* (already configured). Pros: it uses the real
    signed-in beta, its fixtures and AX permissions, so every journey runs; it costs nothing
    and needs no new code beyond the above. Con: anyone physically at the mini gets Mike's
    signed-in session. The mini is in his home and personal (no other users). FileVault
    stays on, so a reboot or a stolen disk is still protected, and after a reboot the gate
    defers ("no GUI session") until he logs in once.
  - **Compromise: "require password 8 hours after the display turns off".** This keeps a
    lock, but the window drifts with his last use: if he stops at 17:00 the mini locks at
    about 01:10, mid-window. It's less predictable, and runs then park rather than fail.
  - **Headless dummy display (HDMI plug).** This solves a missing display, not a lock. It's
    only needed if the monitor is unplugged rather than switched off.
  - **GitHub-hosted macOS runner.** couch-tour is public, so `macos-14` minutes are free, and
    `macos-tests.yml` already runs a small XCUITest suite there. But the smoke journeys need
    a signed-in Phish.in fixture. That would mean real account credentials as secrets in a
    public repo, which is a worse exposure than an unlocked mini at home. Without them, the
    signed-in and sync journeys SKIP, and a SKIP is not a PASS. AX access for the
    shell-driven runner isn't guaranteed on hosted images either. It suits deterministic UI
    checks, not the promotion gate.
  - **Local macOS VM (tart).** This gives the best isolation, with no lock and a disposable
    signed-in state. But it needs a 50+ GB image with Xcode on the ExtSSD, its own fixture
    account and TCC grants, and upkeep with each Xcode update. It's the fallback if the
    owner won't run unlocked.
  - **Hybrid (Android local, macOS in CI).** This inherits the hosted runner's coverage gap,
    so it can't produce a full PASS.
- **Chosen (owner, 2026-10-22): the existing unlocked-on-wake session.** In the owner's
  words: "full local macOS smoke on the signed-in mini, with my current settings (no
  password on wake), is acceptable." On 2026-10-21 the mini already
  had `sysadminctl -screenLock` off (Lock Screen → "Require password after screen saver
  begins or display is turned off" = Never), screen saver idleTime 0, no auto-logout, system
  sleep 0, and the display off after 3 hours. No settings change was needed. Agents never change these settings, because security settings are the owner's.

### D51 — Timed project priority (mahler#1123)

One enabled project's waiting candidates may temporarily sort before every other
project's candidates. The owner chooses exactly one hour, one day or one week; one
durable `priority_boost` JSON KV record stores the project and UTC start/expiry
timestamps. Starting the same project extends it from the current time. Starting a
different project atomically replaces the old boost and records which project was
replaced. The console must name that project and require confirmation before replacement.

- The boost is the first candidate sort key, ahead of issue priority, scarce-builder
  protection and the configured `scheduling.priority_projects`. Without a live boost,
  the existing ordering is unchanged.
- Every scheduler tick reconciles expiry before other passes, even if there are no
  candidates. Expiry removes the record and emits one `priority_boost_expired` event;
  malformed KV is discarded safely. Start, same-project extension, replacement and
  stop are also ledger events with project and UTC timestamps.
- `mahler prioritize <project> 1h|1d|1w|off` and the console use the same ledger
  operations. Remaining time is derived from expiry and never stored.
- This changes only who receives the next eligible free slot. It does not raise
  project or global concurrency, change eligibility, or stop/preempt running work.

### D52 — Waiting on the world is not waiting on you (mahler#1259)

`needs_you` is only for D13 owner-only decisions. About 84% of stuck items were not that:
the conductor hit something outside the item (repo-wide CI red, capacity, GitHub, setup)
and gave up onto the owner. Those now use a separate `waiting` state (label
`mahler:waiting`).

- `waits.hold(led, project, n, cause, reason, resume=…)` sets `waiting` and writes a
  `wait:<project>#<n>` KV record: machine-readable `cause` (one of `waits.CAUSES`), the
  state to `resume` into, `since`, a `wake` check, `checks` and `next_at`. It never pings.
- Each tick `waits.recheck` evaluates the cause's wake in `waits.WAKES`. When met, the item
  resumes by itself; otherwise `next_at` backs off 15m, 30m, 1h, 2h, 4h, capped at 6h.
  Causes without a specific wake simply retry when `next_at` arrives.
- A record that is missing or whose `bound_at` no longer matches `state_changed_at`
  (the item moved on) is treated as cause `other` with a fresh record.
- Backstop (not for `ci_billing`, which can last a month and has already pinged once for
  the project): after `wait_escalate_hours` (default 72) the item becomes `needs_you` once
  with "Retry now or park?" and one ping. `/mahler go` and `/mahler park` work on a
  waiting item and clear the record.
- The console groups `waiting` with in-progress work and does not count it as needs-you.
- **Owner-only categories (mahler#1263).** A sort/build/fix/review `STATUS: NEEDS-YOU` must start
  with `[<category>]`, one of `product`, `money`, `credentials`, `data-policy`,
  `irreversible` (`finalize.OWNER_CATEGORIES`, parsed by `parse_needs_you_category`; the tag
  is stripped before the question is stored). Anything else (scope, process, access the
  conductor holds, "please verify") is not an owner decision. The first such question per
  attempt cycle puts the item back to `ready`/`inbox` (or `verifying` for review) with no attempt charge and no ping, and
  the next build/fix/review prompt carries "The previous run asked: …, decide it yourself"
  (`decide-yourself:<project>#<n>` kv, cleared when a run ends DONE). A second one in the same
  cycle parks as `needs_you` and pings, so a mis-tagged real owner question still arrives.
  A no-change claim's `owner_question` follows the same rule; a disallowed one becomes a
  "Needs a human to check" line in the evidence comment instead of a park.
- **Permission-gated review evidence (mahler#1611).** Reviewers cannot block on live
  checks requiring capabilities agents lack (such as `workflow_dispatch` / `actions:write`,
  repo settings or admin actions) when a documented fallback is met or a linked follow-up
  covers live verification. Record the missing coverage honestly as a non-blocking note or
  follow-up; deciding whether that fallback satisfies the admitted criteria is technical,
  not an owner question. Review retry prompts require REVIEW-PASS or REVIEW-FAIL.
- **Agent WAITING status and retry exclusion (mahler#1548).** A run ending with
  `STATUS: waiting` does not charge an attempt or move the item to failed; it is
  held in `waiting` with cause `other` and the agent's reason, resuming into `inbox`
  or `ready`. On retry/escalation after a failed attempt for the same role on platform P,
  P is excluded from the next attempt's candidates if another route can serve it,
  falling back to P only when nothing else can.

### D54 — Project-chat decision IDs (mahler#1819)

Project chats never reserve decision IDs. The builder implementing the change
allocates the next free ID at rebase or implementation time using the project's
atomic allocator. A chat without access to it leaves an unnumbered placeholder
or instruction for the builder, rather than guessing or claiming a number.

We reject generic merge-time renumbering: decision headings can have
repository-specific meaning and syntax, and prose links or cross-file references
may not be safely found and rewritten. See the
[project-chat workflow](docs/by-hand.md#working-with-mahler-from-a-project-chat).


### D56 — Three-day age window for verified advisory fixes (mahler#1895)

Owner decision: Mike, 2026-12-03. The dependency age gate introduced by
mahler#1130 retains its 14-day default, with a 3-day window only when all four
conditions hold:

1. The same ecosystem and package name already resolves on the base ref in the
   same manifest directory; this is a version change, not a new package.
2. The base version has a high or critical OSV advisory absent from the new version.
   Moderate, low and unknown severity do not qualify.
3. Publisher and source from registry metadata both match the base version.
   Missing evidence or a changed publisher or repository retains 14 days.
4. The new version has no high/critical advisory; the existing advisory block,
   including unknown severity, still applies.

Base metadata and advisory lookups use the same transport as ordinary vetting.
Any failed lookup or ambiguous base version retains the 14-day window. Findings
name the applied advisory-fix window and fixed advisory IDs, including in reviewer
gate evidence; an age hold expires at publication plus the applied window.

The default protects against hallucinated or hijacked packages. Holding a verified
security patch for two weeks also prolongs a known vulnerability, as groundwork#532
showed for cross-spawn. Three days preserves a settling period for malicious
releases while allowing existing packages' verified security fixes sooner.

### D57 — Handoff board lifecycle and monthly Done clearing (mahler#1874, #1878, #1879)
**Status:** Amended (2026-12-23, mahler#2397): Untagged checks worded as Open, Play, Rerun or Repeat, or after a place phrase, are optional too.

Each root ask has at most one Trello card, created from the ledger's durable mapping and
moved only forward through `In flight`, `Stuck`, `Your move`, `Done`. Entering Stuck or
Your move pings once; with a board configured the per-event pings are suppressed.
Reconciliation of descriptions, checklists and lists applies only to mapped cards and never
adopts a card created by a Claude session or the owner.

The one exception is monthly Done clearing: on the first tick seen in each local calendar
month, every card in the configured `Done` list is archived, external cards included. It is
the sole operation allowed to affect non-Mahler cards. Work is bounded per tick, already
gone cards are tolerated, and the `handoff_done_archived_month` key is set only after the
list enumerates empty, so a missed first day or a partial failure retries. Dry runs neither
mutate Trello nor advance the key. Setup is in docs/trello-handoff.md.

Required versus optional steps (mahler#2065): explicit tags determine whether a step is
required or optional (`Optional UAT:`, `Optional check:` and `Optional test:` count as
tags). An untagged step is optional only when it contains no keep-required marker (a secret,
deploy, approval, decision, merge and so on, quoted text included), it opens in one of these
ways, and every clause of it is recognised as looking at something or describing what to
expect (mahler#2452):

- A check verb (check, confirm, verify, try, test and similar).
- `Play …` with a check word (confirm, check, verify, make sure, see whether) or "should".
- `Rerun …` of a test, suite or smoke run, with a check word.
- `Open …` or `Repeat …` with a check word. Only a check can be repeated: "Repeat on the
  iPad", never "Repeat the migration". A bare `Repeat …` is optional only when every
  step before it is, and never when it names steps by number.

One leading place phrase ("On the phone, …") made only of known place words is skipped, and
merge timing such as "after merge" isn't a marker. The rule lists what is accepted, not what
is refused, so an action nobody thought of keeps its step required. That is deliberate: a
step kept by mistake costs one tick, and one hidden by mistake is never seen.

What the rule doesn't check, so builders should tag steps:

- It reads grammar, not meaning. An instruction worded exactly like a description, or made
  only of accepted words, can still slip through.
- It doesn't know what "it" is: "resume it" passes for a track and for a daemon alike.
- A command in brackets straight after its noun ("an item (e.g. `…`)") is taken as an example,
  so "Open Terminal (`…`)" passes with a check. A command anywhere else as its own clause
  keeps the step required.
- It never reads what is inside quotes or backticks, except for the marker words above and
  installer file names.

An
unparseable-section placeholder is also optional. Only required steps put a finished card in Your move and fill
its `Your steps` checklist; a finished item with only optional checks goes straight to Done
with those checks listed in the description, so Your move holds only what blocks an
outcome. Every other untagged step is required, because a missed secret or deploy costs
more than an extra card (couch-tour#967).
When every required checklist item is ticked, the next reconcile moves the card to Done.
`mahler board move <id> done --force` lets a session close a Mahler-owned card only when
its issue has finished and no required step is left unticked.

### D58 — Outbound Trello intake (mahler#2024)

Mike chose option A: one-shot outbound HTTPS polling, not a public listener, webhook
or tunnel. A separate launchd job runs every 15 seconds, with a ten-minute tick
fallback; neither polling nor routing calls a model. Standalone and fallback polls share
`trello-poll.lock`, independently of the tick lock, and load the pinned app on every
invocation. An empty ledger starts at the newest action, not
historical board activity. Later cycles stage at most ten 1000-action pages before
insertion; a full tenth page fails without advancing the cursor. Overlap is deduplicated.
Recorded self-writes match within five minutes to prevent loops. Backward mapped-card
moves raise needs-you, and comments on mapped needs-you or failed items use the existing
GitHub answer outbox. Installation and operational details are in docs/trello-handoff.md.

### D59 — One bounded plan check before building (mahler#2082)

After sorting, items at or above the configured size threshold (default `size:m`)
and goal children get a read-only plan check at the planning baseline; smaller
non-children proceed directly. Planned goal children born ready use the same
gate. The decision to run the check is label arithmetic, not model judgment
(D15). Its independent role uses D33's routing and measured scorecard.

PASS or no result proceeds to build. REVISE records the findings on the issue
and sends them to one more sort; after that, build without another check. Even
if a second REVISE is received, record its findings and build anyway. The
per-item round and result survive restarts, and comment delivery is retried.
The check gets no GitHub write token and does not change repository files.

### D61 — Host concurrency envelope (mahler#2165)

The host defaults to four concurrent runs. `[host] max_concurrent_runs` may
lower that limit or raise it to a hard ceiling of six. Above-ceiling values
load as six; non-positive or non-integer values load as the default four.
`concurrency.total` and every platform's `max_runs` are clamped to this cap.
The effective maximum is the minimum of the total limit, the sum of enabled
projects' effective `max_parallel`, and the sum of quota-group limits.
Shared quota groups count once, using the largest enabled member's `max_runs`
(default one), matching the scheduler's per-platform admission threshold.

**Clamp and warn at load; refuse in writers.** Load runs every tick: rejecting
the existing total of eight would stop every project on deployment, breaking
D17. Clamping keeps the daemon running safely without rewriting live config.
Warnings retain each TOML key, configured value and value used.
`mahler config check` reports the configured and effective envelope and exits
one when warnings exist; settings writers refuse unsafe configurations instead
of persisting them.

Mahler itself remains at one change at a time (D17). A larger
`projects.mahler.max_parallel` takes effect only with
`allow_self_parallel = true` and a future ISO datetime in
`allow_self_parallel_until`; it still cannot exceed the host cap. Missing,
invalid or expired permission clamps it to one with a warning and is refused
by writers. Datetimes without an offset are interpreted as UTC. This is an
explicit, temporary exception, not a new self-hosting default.

**Expiring burn-week overrides (mahler#2166).** `[burst_override]` has an
ISO `until`, interpreted in local time when no offset is supplied, and optional
`burst`, `claude_peak`, `concurrency`, `platforms.<name>` and `projects.<name>`
tables. Platform overrides admit only `max_runs`; project overrides only
`max_parallel`. Unknown or invalid keys are ignored with warnings. Before
expiry these values overlay the base before the host envelope, so the host cap
still applies; an active override also permits temporary Mahler self-parallelism.
Missing or invalid expiry disables the override. Base `human_quiet_minutes = 0`
and `claude_peak.enabled = false` are restored to safe defaults with warnings;
these relaxations must be explicitly placed in the active override. On expiry
the normal settings return without editing the file, and the tick logs an event
and sends one owner notification per expiry. Host-load sensing is separate work.

### Decision 2132 — Depth cap for self-filed advisory work (#2127)

Agent-generated advisory work needs a depth brake to prevent unbounded chains.
When the reviewed PR's source issue is already a `Review follow-up:`, the
conductor records further follow-up findings on the PR instead of filing more
issues. Concrete blocking findings retain their existing behavior.

### D63 — Fixes and reviews that can launch come before new sorts (mahler#2328)

`schedule` hands out run slots before `ship` runs, and `ship` only got what was
left under the host cap (D61). A queue of sorts and plan-checks could therefore
keep a red-CI fix or a review waiting for hours while its item held the project's
build slot (groundwork#619, phish-in#1147). The stall rule of mahler#1815 opens
soft quota to a stalled item and mahler#2253 stops a dependency deadlock, but
neither kept a run slot for it.

**Fixes and reviews that can launch reserve slots ahead of sorts and
plan-checks; sorts take the rest.** Before dealing slots, `schedule` counts the
`verifying` items, and the capacity waits due for a re-check, whose fix or review
`ship` could start now: its platform has headroom, and no active run, lease,
project capacity, CI-blocker hold or launch breaker stands in the way. For each,
up to the host cap, a slot and its platform's quota slot are held back from
`sort` and `plan-check` only (`ship_reserved` hold). Builds are unchanged. When
the project's build slot is held by such an item, that project's sorts and
plan-checks also never take the last unreserved slot.

The count comes from the ledger alone, so the PR may have moved since the last
ship pass. A reservation `ship` did not use is released right after it, in the
same tick, to the candidates that waited. With nothing launchable the
reservation is zero and sorts fill every slot.

**A reservation, not a pass reorder.** Running `ship` first would break the
candidate ordering and platform accounting that `schedule` shares across sorts,
plan-checks and builds.

### Decision 2350 — The conductor files the issue drafts a run leaves (mahler#2350)

This amends D18. Runs hold no GitHub write access (D47), but some items need issues
filed. On switchboard#56 five findings had complete drafts and no issues: four build or
fix runs and two reviews ended over the missing links, and the item failed.

**A run writes drafts to a file; the conductor files each one once.** A build or fix
run writes a JSON list of `key`, `title` and `body` to `MAHLER_ISSUE_DRAFTS_FILE` in its
run directory. A file, unlike the final message, is not truncated and can be validated
before the conductor uses it. An invalid file is ignored whole and logged. An item gets at most ten drafted issues over all its runs. Titles and bodies
are redacted, and the conductor's own markers and `Depends on:` lines are removed. So is
`Part of #<source issue>`, which would make the source wait on its own draft.
Drafts count when the run ended `DONE` or `BLOCKED`, when D18 accepted it on green checks
without a STATUS line, or when quota or another capacity limit stopped it: the next run gets
a new run directory and would never see them.

- **Once.** Drafts merge by key in the ledger. The filing pass runs every tick, paused
  or not, and checks the recorded URL, then a marker built from project, source issue
  and key, before it creates an issue. One comment on the source issue lists the links,
  and later build, fix and review prompts carry them.
- **Waiting is free.** A run that ends BLOCKED because issues are not filed puts its item
  in `waiting` with cause `issue_drafts` (D52), refunds a fix charge and counts no
  attempt. It resumes as soon as every draft has a URL. A failed review also waits while
  drafts are unfiled, whether it judged a PR or a no-change claim. That verdict was reached
  without the links, so the same head or claim is reviewed again before anything is charged.
- **Links reach the commit.** A resumed build or fix is told to commit any links the work
  needs before it ends `DONE`, even if verify already passes on the replayed branch.
- **No free loop.** The same BLOCKED reason with no drafts parks the item, uncharged. Once
  every draft is filed it is an ordinary, charged BLOCKED.
- **Depth cap.** An issue filed from a draft files no drafts of its own (as Decision 2132).
  The ledger remembers such issues, because sorting can rewrite the marker away.
