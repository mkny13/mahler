# RCA: the Dec 9–10 tick freeze (burst + external drives)

Issue: mahler#2158 · Written 2026-12-13 · Host: the Mac mini · Times are Eastern (ET) unless marked Z (UTC).

## Owner summary

**What happened.** From the afternoon of Dec 9 until about 7:20 AM on Dec 10, Mahler mostly stood
still. A tick normally starts every few minutes; it started only every 20–57 minutes, two
ticks hung until they were killed, and the Mac needed two restarts. Overnight, every tick
spent about 27 minutes waiting on the external drive and launched nothing that worked.
Nobody was told. You noticed by hand.

**Were the burst and the file moves to blame?** Mostly yes, though neither one alone did it:

1. **The file moves set the trap (Oct 8–9).** Moving the project repos and Mahler's
   worktrees to the USB drive (ExtSSD160) put Mahler's busiest file work behind a macOS
   privacy check for removable drives. That check has failed before: on Dec 1 it froze
   Mahler for 4½ hours (mahler#1854), and the drive returned "interrupted system call"
   errors on Nov 19–21 and Dec 5. So the earlier admin note that "rules out" the moves is
   too strong. The moves didn't cause the freeze on the day, but they are why a privacy
   check failing could freeze Mahler at all.
2. **The burst pulled the trigger (Dec 8–9).** Burn week roughly quintupled the work: up
   to 8 agent runs at once instead of 3–5, and 16–35 runs started an hour instead of 2–7.
   About six chat sessions ran full test suites at the same time. Nearly all of that disk
   work went through one USB link. At about 7:54 PM on Dec 9 the macOS service that answers
   "may this program read the external drive?" (`sandboxd`) hung. Every program that asked
   then waited forever, Mahler included.
3. **Mahler had no defence (latent bugs).** Its file and git calls had no time limit that
   could break a stuck system call. Some of its per-tick work grew with every run ever made,
   for example one `lsof` per old run (2,294 of them). It had no sense of host load, and no
   alarm for "ticks are slow". So a host problem turned straight into a freeze.

**What's fixed already.** Time limits on git and file calls, and a hung tick now exits and
pings you (#2073). One `lsof` per tick instead of thousands (#2084). The Trello poller has
its own lock (#2066). Drive errors no longer trip false "can't launch" alarms (#2062).
Each tick checks that the drive is readable, and pings you if it isn't (#2085). Mahler
starts through its own named launcher, which holds the Full Disk Access grant (#2089). On
the host side: Full Disk Access is granted, Spotlight and Backblaze skip the worktrees,
and the burst settings are back to normal.

**What's still open (filed by this RCA).**

| # | Guardrail | Why |
|---|---|---|
| mahler#2159 | Record how long each tick takes, put a ceiling on a whole tick, and ping you when ticks run slow | The overnight freeze would still go unreported today |
| mahler#2160 | Launch less on its own when the Mac is overloaded | Nothing stops a burst from swamping the host |
| mahler#2161 | Refuse burst settings beyond a safe envelope, and make burn-week overrides expire | The knobs you set could ask for more than the Mac can take |
| mahler#2162 | Delete old run folders, and fail CI if a tick's work grows with history | 2,355 run folders (1.9 GB) are never deleted; ticks still take ~9 min (#2112) |
| mahler#2163 | A stalled tick must never roll back good code | On Dec 9 a drive fault rolled back a good commit and filed a false bug |

Ranked root causes and how sure we are: see [Contributing factors](#contributing-factors).

## Timeline

| When (ET) | What | Source |
|---|---|---|
| Oct 8–9 | `move-home-scripts-to-ssd.sh` / `move-claude-vm-to-ssd.sh` move repos, Claude session storage and `worktree_root` to `/Volumes/ExtSSD160`. From Oct 8, 41 sporadic "source session storage is inaccessible" launch failures follow (through Dec 4). | ledger `runs.outcome` |
| Oct 20 | `concurrency.total` raised 4 → 8. | config comment |
| Nov 18 | #1607 adds ownership-by-marker: one `lsof` per `~/.mahler/runs/*/process-marker`, every tick. Its cost grows with every run. | git `f13a55b6` |
| Nov 19–21 | First EINTR ("Interrupted system call") from git on the external drive. | ledger events, #2062 |
| Nov 29 | Spend-down: Claude group `max_runs` 1 → 3. | config comment |
| **Dec 1, 03:17–07:45+** | **Precursor freeze.** A removable-volume privacy prompt (TCC `kTCCServiceSystemPolicyRemovableVolumes`) for `node` sits unanswered. The daemon's `chmod` on the worktree root blocks. Every tick's `schedule` pass burns its 300 s budget, no runs launch for 4½ h, and there is no ping. | #1854 |
| Dec 5 | Cluster of EINTR / "clone config inaccessible" errors (10 events). Dependency vetting blocks. | ledger events |
| Dec 8, 20:43–21:07 | **Burn week starts.** Claude `max_runs` 3 → 4; mahler `max_parallel` 1 → 2; phish-in 1 → 2; `burst.hard` 97 → 99; `weekly_lead_hours` 5 → 168; `human_quiet_minutes` 20 → 0. Runs started per hour jump from 2–7 to 16–18. | `config.toml.bak-burn*-20261208`, ledger |
| Dec 9, 02:00–12:00 | 15–35 runs/h. Ticks slow from a ~5 min median to 8–17 min (the per-marker `lsof` now costs seconds each). | tick.log, ledger |
| Dec 9, ~10:11 | `[claude_peak] enabled = false` (run Claude through peak hours). | `config.toml.bak-100pct-20261210` |
| Dec 9, 12:52 → 18:27 | The launch breaker opens and recovers 5 times on "clone config inaccessible" and EINTR. Each opening sends a "can't launch runs" ping. | ledger `launch_broken`/`launch_recovered` |
| Dec 9, ~13:45 | Owner reboot #1 ("to free up space"). | orchestrator transcript |
| Dec 9, 16:31 (21:31Z) | The launcher **rolls back** good commit 699564d (#2059) after two failed ticks caused by drive errors. The self-update check files false bug #2061. | update.log, #2062 |
| Dec 9, between 10:11 and 20:18 | mahler `max_parallel` 2 → 3. | config backups |
| Dec 9, 19:54 | **`sandboxd` hangs** (its replacement hangs again at 20:32). `access()` on every `/Volumes` path, even the SMB share, blocks indefinitely; `stat()` still works. tccd logs `XPC forwardMessage error: Connection invalid`. | admin notes, orchestrator transcript |
| Dec 9, 20:09 | Tick 33065 hangs finalizing a stopped run (`git` in `runner.snapshot`, then a blocked `open()` in `cleanup_cli_state`). The pass budget fires, but SIGALRM can't break a call parked in the kernel. | tick.log, #2073 |
| Dec 9, 20:18 | `burst.hard` → 99.9 ("max for 1h"). | `config.toml.bak-ease-20261210` |
| Dec 9, 20:25 | Owner authorizes killing 33065; it is killed. The next tick also hangs (37+ min). | transcript, update.log |
| Dec 9, ~21:22 | Owner reboot #2 (a normal restart was blocked). Load average **~105** four minutes after boot. Spotlight (`mdworker_shared`, `corespotlightd`) and Backblaze (`bztransmit`) are top CPU users; four `bzfilelist` scans had piled up before the reboot. | transcript |
| Dec 9, 21:43 | After the reboot, TCC **denies** the launchd-run daemon access to ExtSSD160 (`Operation not permitted` / EINTR); interactive shells still work. | #2085 |
| Dec 9, 21:47 | Config eased: Claude `max_runs` 4 → 2, mahler `max_parallel` 3 → 2. | `config.toml.bak-end-burn-20261210` |
| **Dec 9 22:00 → Dec 10 07:20** | **Silent freeze.** Every tick takes 25–29 min: `janitor` (`_stale_worktrees`, git), `backup.run` (`load_env`) and `backup.run_ledger` each burn their full 300 s budget and return. One canary launch per tick fails with EINTR. Nightly backup (due 03:00) slips to 07:19. **No ping about the tick itself.** | tick.log (92 stall lines on Dec 10), ledger |
| Dec 10, ~07:20 | Owner kills pid 31997 (identity unknown) so chat sessions can start, and grants Full Disk Access to `/bin/sh`, Homebrew Python and git. Excludes the worktrees from Spotlight. Launches recover at 07:41. | admin notes, ledger |
| Dec 10, 07:00–09:00 | Catch-up spike: 29 and 42 runs/h. | ledger |
| Dec 10, 08:00 | #2084 merged (PR #2088): one batched `lsof` per pass; finished markers pruned. | GitHub |
| Dec 10, 09:59 | #2073 merged (PR #2074): bounded finalize snapshots; stall guard exits a hung tick and pings. | GitHub |
| Dec 10 (day) | Admin session: indexing off for ExtSSD512Sync; Backblaze excludes worktrees, DevCache, Docker; both SSDs found behind **one** ASMedia ASM1352R bridge on a single 5 Gb/s link. | admin notes |
| Dec 11–12 | #2085 (path-access preflight + ping) and #2089 (named launcher) merged. | GitHub |
| Dec 11–13 | No killed ticks; 2 stall lines (GitHub calls). But ticks still take a ~8.5 min median, against 5.4 min before burn week, because of #2112. | tick.log |

## The numbers

Tick cadence comes from `~/.mahler/logs/tick.log{,.1}`, which only go back to Dec 4.
launchd starts a tick every 60 s when none is running, so the gap between tick starts is
roughly how long a tick took.

| Day | Ticks | Stall lines¹ | Killed | Median gap | 90th pct | Longest |
|---|---|---|---|---|---|---|
| Dec 4 | 224 | 0 | 0 | 5.4 min | 7.0 | 18.9 |
| Dec 5 | 245 | 4 | 0 | 5.1 | 7.4 | 18.6 |
| Dec 6 | 251 | 0 | 0 | 5.3 | 6.1 | 16.4 |
| Dec 7 | 215 | 2 | 0 | 5.9 | 7.8 | 21.5 |
| Dec 8 | 212 | 2 | 0 | 6.2 | 7.7 | 24.5 |
| **Dec 9** | 129 | **34** | **1** | 8.6 | 16.6 | **57.4** |
| **Dec 10** | 116 | **92** | 0² | 9.1 | 23.4 | 43.5 |
| Dec 11 | 158 | 0 | 0 | 8.6 | 10.1 | 18.1 |
| Dec 12 | 167 | 2 | 0 | 8.1 | 9.8 | 21.4 |
| Dec 13 (partial) | 103 | 0 | 0 | 8.4 | 9.5 | 18.6 |

¹ Each stall prints twice (the log line and the tick's summary), so halve these for
events. ² A second hung tick was killed at 01:25Z Dec 10 (`blocked tick_failed` in update.log);
its tick.log line was lost to the reboot.

Where the Dec 9–10 stalls were (pass → blocked operation), deduplicated:

- Dec 9: `watchdog` → `git` in `runner.snapshot` from `finalize._save_work` (the large
  majority); `watchdog` → `remove_worktree` rmtree; `watchdog` → `open` in
  `cleanup_cli_state`; `ship` → `git`; `post_merge.advance` → `gh`.
- Dec 10: `janitor.maybe_run` → `_stale_worktrees` and `git`; `backup.run` → `load_env`;
  `backup.run_ledger` → `backup_ledger`; `ship` → `git`/`command`.

Runs (ledger): peak concurrent runs were 3–5 a day from Nov 20 to Dec 8, and **8** on Dec 9
and Dec 10. Runs started per day: 80 (Dec 8), **445** (Dec 9), 248 (Dec 10), 170 (Dec 11).
Between 22:00 Dec 9 and 07:00 Dec 10, one run started an hour and every one failed to
launch.

Drive-error events in the ledger (EINTR / "clone config inaccessible"): 1 (Nov 19), 1
(Nov 20), 10 (Dec 5), **33 (Dec 9)**, **60 (Dec 10)**, none before Nov 19.

Per-run state today: `~/.mahler/runs` holds 2,355 run folders (1.9 GB), 146 of them still
with markers after #2088's pruning. The ledger is 340 MB, with ~66,700 kv rows and ~284,000
events.

## Contributing factors

Confidence: **high** means it's directly in the logs; **medium** means the evidence fits but
it wasn't measured in isolation.

### Triggers (what changed in the days before)

| Factor | How it contributed | Confidence |
|---|---|---|
| **Burn-week concurrency** (Claude `max_runs` 4, mahler `max_parallel` 3, phish-in 2, burst lines 99/99.9, `human_quiet_minutes` 0, peak limits off) | It took runs from 2–7 an hour to 15–35, and up to 8 at once. Every run clones, fetches, tests and snapshots on ExtSSD160, so I/O and process count on the USB drive and in `/Volumes` permission checks rose sharply. Ticks slowed the same day, before `sandboxd` hung. | High that it was the main load. Medium that it alone caused the hang. |
| **Parallel chat sessions' test runs** (about six) | Added CPU and disk load the conductor couldn't see. `human_quiet_minutes = 0` told the burst to ignore interactive use. | Medium (reported by the orchestrator, not measured) |
| **Reboot #2 without the launchd daemon's TCC grant** | After the restart, macOS denied the launchd-started tick access to ExtSSD160 while shells were fine. That caused the 9-hour overnight freeze. | High |

### Latent defects in Mahler (why a host problem became a freeze)

| Defect | How it contributed | Status | Confidence |
|---|---|---|---|
| **No hard timeouts on file and git calls.** The 300 s pass budget is SIGALRM, which can't interrupt a system call parked in the kernel. | Ticks 33065 and its successor hung until killed while holding `tick.lock`, so nothing launched, finalized or merged. | Fixed by #2073/#2074 (bounded subprocesses plus an exit-and-ping guard). #2094 follow-up for `read_text`. | High |
| **Per-tick work that grows with history** | 2,294 `lsof` calls per tick, at 2–5 s each under load, gave 15–60 min ticks (#2084). Also about 470 GitHub calls per tick for old workflow watches (#2112, still open: ~9 min ticks today). Run folders are never deleted. | #2084 fixed; #2112 open; **#2162 new** | High |
| **One lock for the tick and the Trello poller** | Long ticks starved the 15 s poller, so board moves went unrouted for minutes or hours. | Fixed by #2066/#2067 | High |
| **No whole-tick ceiling, no tick-duration record, no slow-tick alarm** | Overnight Dec 10, passes each timed out at 300 s and *returned*, so every tick was "successful". Nothing measured or reported 27-minute ticks. | **#2159 new** | High |
| **No self-limiting under load** | Mahler kept launching at its configured limits while load was ~105 and the drive was failing. | **#2160 new** | High |
| **Owner-facing knobs with no safe envelope** | Validation only checks `burst.hard < 100`. Nothing ties `max_runs`, `max_parallel` and `concurrency.total` to what the host can take, and temporary overrides don't expire. | **#2161 new** | High |
| **A failed pass reruns the watchdog**, which re-enters the same stuck finalize | It multiplied the Dec 9 watchdog stalls: the same snapshot `git` stalled again after each failed pass. | Partly addressed by #2074 (finalize failures now retry next tick) | Medium |
| **The launcher treats host faults as bad code** | Drive errors made two ticks fail, and the launcher rolled back good commit 699564d. Since #2074, a stall exits 75, and two in a row would do the same. | **#2163 new** | High |
| **Each incident fixed one call site.** #1854 (Dec 1) asked for a worktree-root preflight and a host-problem ping, but only the launch-path symptoms were fixed. | The same TCC failure returned eight days later through different call sites (snapshot, janitor, backup). | #2085 now probes every project path each tick | High |

### Environmental factors (the Mac mini itself)

| Factor | How it contributed | Confidence |
|---|---|---|
| **macOS removable-volume privacy (TCC / `sandboxd`)** | The direct cause of the indefinite blocks: `access()` on all `/Volumes` paths waited on a hung `sandboxd` (19:54 and 20:32). After reboot #2, missing Full Disk Access for the launchd process chain gave EPERM/EINTR all night. | High |
| **Both SSDs behind one USB bridge** (ASMedia ASM1352R, one 5 Gb/s link) | All worktrees (ExtSSD160) and the Android/Gradle caches (ExtSSD512Sync) shared one link under burst load. It's a plausible reason I/O latency rose enough to expose the `sandboxd` problem. | Medium |
| **Spotlight indexing the worktrees** | Thousands of short-lived files per run were indexed. Spotlight was a top CPU user after the reboot. | Medium |
| **Backblaze scanning the same files** | Four `bzfilelist` scans piled up, stuck on the same blocked checks. That added load, and probably delayed the restart. | Medium |
| **Unknown pid 31997** | It blocked new Claude Code sessions on the morning of Dec 10. Its identity is unknown. | Low |

### Ranked root causes

1. **The hot path lives on a TCC-gated USB drive, and Mahler had no way to survive that
   drive stalling** (Oct 8–9 move + missing timeouts and preflight). Without this, load
   would only have meant slowness.
2. **Burn-week load with no host-aware ceiling.** Config allowed 8 concurrent runs plus
   unthrottled chat sessions, and Mahler never backed off.
3. **Per-tick work that scales with history** turned load into 15–60 min ticks, which held
   the lock and starved everything else.
4. **No alarm on tick health.** The freeze ran 9+ hours before you noticed. On Dec 1 it ran
   4½ hours.

## Answers to the three questions

### Why didn't the watchdog or the circuit breaker (DESIGN D17) recover on its own?

- **The run watchdog lives inside the tick.** It watches agent runs, not the tick. When the
  tick itself is stuck, the watchdog is stuck with it. Worse, after a failed pass the tick
  reruns the watchdog, which went back into the same stuck finalize.
- **D17's rollback only looks at exit codes.** launchd won't start a second tick while one
  is running, so a hung tick never reaches the launcher's check. A slow tick that finishes
  exits 0 and is recorded as a clean, known-good tick. The one time D17 did act (Dec 9,
  21:31Z) it rolled back *good* code, because the failures came from the drive.
- **The launch circuit breaker** paused launches and tried a canary every 30 minutes,
  which is right for a broken platform. But a host problem can't be fixed by waiting: every
  canary failed overnight, and the breaker has no notion of "the host is sick".
- **The pass budget** (SIGALRM, 300 s) can't interrupt a system call parked in the kernel.
  #2074 added a separate guard thread that exits the process so launchd can restart it.

### Why did nothing alert you until you noticed by hand?

- Stall lines went only to `tick.log`. Nothing counted them, timed ticks, or pinged.
- The pings that *did* go out were the launch breaker's "can't launch runs in <project>".
  They opened and closed five times on Dec 9 and named git errors, not "Mahler is
  frozen". That reads as noise, and #2062 has since removed most of it.
- The console showed "Nothing is running", which looked like a quiet queue, not a freeze.
- Today #2074 pings when one pass never returns, and #2085 pings when a project path is
  unreadable. The overnight pattern, where every pass times out and returns, **still
  wouldn't ping**. #2159 closes that gap.

### Which owner-facing burst knobs can push Mahler past what the host can take?

All of these, and none is checked against the host today:

| Knob | Normal | Burn week | Effect |
|---|---|---|---|
| `[concurrency] total` | 8 | 8 | Hard cap on concurrent runs. 8 is above what this Mac handled (peak 3–5 before the freeze). |
| `[platforms.claude*] max_runs` | 1 | 4 | Concurrent Claude runs (shared group) |
| `[projects.<p>] max_parallel` | 1 | mahler 3, phish-in 2 | Concurrent work per repo. For mahler it also breaks D17's "one conductor change at a time". |
| `[burst] soft` / `hard` | 90 / 97 | 92 / 99 → 99.9 | How much quota the burst may use, and so how long it keeps launching |
| `[burst] weekly_lead_hours` | 5 | 168 | How early in the week the burst starts (168 = all week) |
| `[burst] human_quiet_minutes` | 20 | 0 | 0 means the burst ignores your own Claude use, so chat sessions and the burst pile up |
| `[claude_peak] enabled` | on | off | Lets Claude runs go through peak hours |

#2161 adds a safe envelope and expiring overrides. #2160 makes Mahler back off on its own
whatever these say.

## Was the owner's claim right?

> "seems like the burst + the file moves broke mahler"

**Mostly yes.** The admin briefing ruled the Oct 9 moves out ("two months without
trouble"), but the ledger says otherwise:

- Launch failures for "source session storage is inaccessible" started **Oct 8**, the day
  of the moves, and recurred 41 times through Dec 4.
- Git calls on the drive returned EINTR on Nov 19–21 and Dec 5.
- **Dec 1** was a 4½-hour, unreported freeze caused by the same removable-volume privacy
  check (#1854).

The burst didn't create the weakness. It made the drive and its permission service work
hard enough to fail outright, and it made Mahler's history-sized passes slow enough to hold
the lock for most of an hour. One correction to the claim: the overnight freeze on Dec 10
came from the reboot dropping the daemon's drive permission, not from the burst, which had
already been eased at 21:47.

## Corrective actions

| Action | Issue | State |
|---|---|---|
| Hard timeouts on git and file ops; hung-tick guard exits and pings | mahler#2073 / PR #2074 | Done |
| Bounded `read_text` in `cleanup_cli_state` | mahler#2094 | Closed |
| One batched `lsof` per pass; prune finished markers | mahler#2084 / PR #2088 | Done |
| Trello poller gets its own lock | mahler#2066 / PR #2067 | Done |
| EINTR doesn't trip launch breakers or false alarms | mahler#2062 | Done |
| Per-tick path-access preflight with a ping (TCC, unmounted drive) | mahler#2085 | Done |
| Named, FDA-grantable launcher | mahler#2089 | Done (needs `launcher/install.sh` re-run, see below) |
| Workflow-watch polling scales with history (~9 min ticks now) | mahler#2112 | Open |
| **Tick health: duration record, whole-tick ceiling, slow-tick ping, stale-tick ping from the console** | **mahler#2159** | New (type:goal) |
| **Automatic launch back-off under host pressure** | **mahler#2160** | New |
| **Safe envelope for burst/concurrency config; expiring overrides** | **mahler#2161** | New (type:goal) |
| **Bounded per-run state; CI guard against O(history) passes** | **mahler#2162** | New |
| **Launcher: a stall exit (75) never rolls back or blacklists a commit** | **mahler#2163** | New (launcher, hand-installed) |

Candidates looked at and not filed separately:

- **A preflight that the worktree volume responds before a launch** is covered by #2085:
  each tick probes every project's path and `worktree_root`, and skips and pings on
  failure. #2160 also uses a slow probe as a back-off signal.
- **A host-environment canary (TCC, Spotlight, disk)** is split: TCC and unreadable paths
  are covered by #2085, and load and slow-volume signals are inputs to #2160 and are
  recorded by #2159. Spotlight and Backblaze are host settings (see below), not something
  the daemon should change.

## Host changes (owner only)

Already done (Dec 10): Full Disk Access for `/bin/sh`, Homebrew Python and git; Spotlight
excludes `.mahler-worktrees`; indexing is off on ExtSSD512Sync; Backblaze excludes
`.mahler-worktrees`, `DevCache` and `Docker`.

Recommended:

1. **Re-run `launcher/install.sh`.** On Dec 13 the installed launcher
   (`~/.mahler/bin/mahler-launcher`) was still the Oct 3 copy, and launchd still started it
   through `/bin/sh`. So #2089's named `mahler-launch` wrapper isn't in use yet. After
   re-running it, grant Full Disk Access to the `mahler-launch` wrapper and remove `/bin/sh`
   from Full Disk Access, as the admin notes planned.
2. **Separate the two SSDs onto different USB controllers or ports** (today both sit behind
   one ASM1352R bridge on one 5 Gb/s link). Or move `worktree_root` to the internal disk,
   which has ~21 GB free; the worktrees use 428 MB today.
3. **Keep the burst at normal settings** until #2159–#2161 land.

## Lesson recorded

`.agents/skills/lesson-host-stall-guards/SKILL.md`: SIGALRM pass budgets don't bound
blocking file or volume calls, so each such call needs its own guard, and a host-level
fault must be classified as a host fault, never as a code or platform fault.
