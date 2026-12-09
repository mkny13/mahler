# Mahler console audit: 2026-12-09

The audit measured the live console on the mini (`127.0.0.1:8787`) and profiled it against a snapshot of the live ledger.
It judges the console against the six jobs Mike uses it for.

## Summary

The console has **12 views in its left rail**, but only three of Mike's six jobs are served well.
Every page load takes **5–30 seconds**, and each click that changes something waits behind those loads.
The two causes are separate:

1. **Slow:** each request recomputes almost the whole system state, and requests take turns behind one lock.
2. **Cluttered:** views grew one feature at a time and are organized around Mahler's internals, not around Mike's questions.
   The biggest offender is "What changed": 262 items, 42,000 pixels tall, with a red **Fail** button on every row.

## Job by job

| Job | Where it lives today | Verdict |
| --- | --- | --- |
| See what's running | **Now** | **Good.** Clear run list with progress bars. The "Stuck rate" block above it is jargon (`by cause: unknown 6, silent 2, ci_failed 1…`). |
| Unblock stuck items | **Needs you** | **Partly.** Questions with answer buttons work well. But the Now view says 12 items got stuck this week, and only **1** shows up here. Parked, verifying and failed items have no screen that says, in plain words, what happened and what Mike can do. Explanations mix in technical detail (PR numbers, `UAT.md uat-091`). |
| Check capacity | **Capacity** | **Poor.** 12 accounts, each with 8–12 lines of quota detail (`43200M 82% soft 70%`, `stale`, `1 routing capability`, `build role not available`). It never answers the real question: *can anything build right now, and when does the next slot free up?* It also takes **9–16 s** to load. |
| Identify bottlenecks | Scattered: Now (stuck rate), Stats, Projects overview, banners, idle reasons | **Missing as a view.** The data exists: hold reasons, idle reasons, net backlog trend, stuck causes. Nothing ranks it as "here's what is slowing things down". |
| Review and prioritize backlog | **Backlog** (+ a project "boost" buried in each project's Overview) | **Poor.** Backlog is 19 collapsed project groups. There is **no way to move a single item up or down, or park it**. The only lever is a whole-project boost, which lives on a different screen. The view also ships 390 KB of HTML (dependency graphs for all projects) even while collapsed. |
| See what's been built | **What changed** (+ Releases, Event stream) | **Poor.** It is grouped by project alphabetically, so a 7-day-old crate-cataloger change sits above today's work. Rows are titled with code review notes (`tests/test_security.py:161 — The last OutboundHosts assertion…`). 270 Fail buttons invite a mis-tap. |

## Clutter inventory

- **12 rail views:** Now, Needs you, What changed, Capture, Backlog, Projects, Releases, Capacity, Stats, Models, Event stream, Settings. Settings also appears as a header button on every view.
  Capture, Projects, Releases, Stats, Models and Event stream serve none of the six jobs directly.
- The **Projects** view lists 23 "idea" folders, including stray worktree clones (`phish-in-971`, `couch-tour-wt-966`…) that aren't projects. Its header also reads "Now" instead of "Projects".
- **Engineering vocabulary** appears throughout: capability slots, routing roles, soft lines, quiet period, sha, verify_failed, burst pool margin.
  Each was meaningful to the agent that added it.

## Why it's slow (measured)

| Measurement | Result |
| --- | --- |
| Full page load (`/`), three tries | 32 s, 5.0 s, 6.5 s; 150 KB |
| State build, Now view, cold → warm | 15 s → 3.2 s |
| State build, Capacity view | 9–16 s (10 s of it is the model scorecard) |
| Backlog view HTML | 390 KB |
| What changed view | 93,000 characters of text, 42,000 px tall |

Causes, biggest first:

1. **Model scorecard rebuilt on most Capacity, Stats and Models loads (~10 s).** mahler#1317 added a cache, but the cache resets whenever a run changes, and with 4–5 runs active that is nearly always.
2. **Project config re-merged about 10,000 times per build (~1.8 s of every 3.2 s warm build).** `config.project_policy` is called for every issue/PR link on the page without memoizing.
3. **Every view builds almost everything.** `state.build` computes briefs, project atlas, releases, backlog, UAT and more whatever view is shown. Only the scorecard is skipped.
4. **One global lock.** Page loads, 30-second background refreshes (from every open tab and the phone) and button clicks all queue behind each other.
   A click on "Accept" can wait for someone else's 15-second refresh.
5. **Slow loads go unrecorded.** The slow-request telemetry from mahler#506 only covers POST actions.
   There were 0 slow events in the last 14 days while GETs routinely took 5–30 s, so this regression went unnoticed.

## Recommendations

### A. Speed (technical, filed as an issue)

Cache the scorecard on a timer instead of resetting it on every run change, memoize project policy per build, build only the selected view's data, stop holding the lock while rendering reads, and log slow GETs.
Target: any view in under 1 s warm and under 3 s cold.

### B. Restructure around the six jobs (needs Mike's OK on the shape)

Cut the rail to six views named after the jobs, and move the rest under one **More** item:

1. **Running:** active runs, plus one plain sentence when idle ("Nothing running: Claude is resting until 5:00, free builders are out of quota").
2. **Needs you:** every item waiting on Mike, not just questions: questions, stuck/parked items and failed verifications.
   Each card gets a plain sentence for what happened, then two or three buttons (*Try again*, *Drop it*, *Talk it through*). Technical detail goes behind a "details" toggle.
3. **Capacity:** one line per account: *ready / busy / out until Thu 6pm*, plus a headline ("3 builders free now; next Claude window 5:00").
   Hide stale and off accounts behind a toggle.
4. **Bottlenecks** (new): a short ranked list of what is slowing throughput this week.
   Examples: "phish-in: 82 open, growing by 6/week", "6 items stuck for unknown reasons", "Codex readings stale for 2 days". Each links to the fix.
5. **Backlog:** one cross-project list in priority order with **Up / Down / Park** on each item and **Boost / Pause** on each project header.
   Capture becomes an "Add" box at the top.
6. **Built:** a newest-first feed of shipped changes using the issue titles (not review notes), last 7 days by default.
   A single *Something's wrong* link per item replaces the always-visible Fail button.

**More:** Projects, Releases, Stats, Models, Event stream, Settings (unchanged, just out of the way).

The Builds Trello board overlaps with 2 and 6. Leave that as is for now, as requested.

## Owner decisions (2026-12-09)

- **Approved:** the six-view layout in B, as shown in the clickable mockup [`docs/console/mockups/six-views.html`](../console/mockups/six-views.html).
- **Live text from the work API:** plain-language text should be written by a model through the work Claude API account, using Mahler's metered gateway in `mahler/api_credits.py`.
  That covers the Bottlenecks list, the Capacity and Running headlines, and the "what happened / what you can do" lines on Needs-you cards.
  Generate it in the background and cache it, never while a page is loading.
  Fall back to the template wording when the pool is spent or the call fails.
- **Capture keeps attachments:** the Backlog "Add" box must keep screenshot and file attachments (the current Capture view's attach, paste and drop).
- Overlap with the Builds Trello board is fine for now.
