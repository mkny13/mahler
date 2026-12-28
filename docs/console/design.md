<!-- The Phase 2 console design was handed off on 2026-09-15.
     Historical prototype details and screenshots are identified below;
     current shipment behavior follows DESIGN D10/D27 (2026-10-06). -->

# Handoff: Mahler console (Phase 2 UI)

## Overview

The operator console for Mahler, the autonomous conductor that runs coding agents
(Claude Code, Antigravity `agy`, Cline, Copilot, Codex, Kilo) through each project's
GitHub-issue backlog. Two form factors, one state model:

- **Phone** — triage from a Pixel in under a minute: what needs a decision, what
  is running, what changed recently, and fast capture into the backlog.
- **Desktop** — a single pane of glass: a left rail of views, a dense main
  column, and a right sidebar of standing status.

Served over Tailscale by `mahler serve` (ROADMAP Phase 2 / Phase 3 item 1). It
replaced the former read-only status page (`mahler/serve.py`) — that page's content
is preserved as the desktop Event stream + Backlog views.

## About the design files

`Mahler Console v2.dc.html` is a **design reference created in HTML**. It is a
prototype of look and behavior, not production code to copy. It runs on a
bespoke streaming-template runtime (`support.js`) that has nothing to do with
Mahler's stack, and all its data is mock data inlined in the file.

The task is to **recreate these designs in the target environment**. Mahler is
Python + stdlib `http.server` today with no frontend build step, so the natural
implementation is server-rendered HTML from `mahler/serve.py` plus a small amount
of vanilla JS — no framework, no bundler, matching how `serve.py` already works.
If you would rather introduce a framework, that is a codebase decision; the
design does not require one.

Open the file in a browser to see it live. It is a canvas of turns — turn 3
(top) is the wired desktop console, turn 2 below it holds the working phone
console (`2a`) and two desktop alternatives that were **not** chosen (`2c` is
the ancestor of `3a`; `2b` and `2d` are rejected). **Build `3a` and `2a` only.**

## Fidelity

**High-fidelity.** Colors, type sizes, spacing, states and copy are all final and
intended to be matched. Two caveats:

- The **light theme is the reference**; dark is a token swap of the same layout.
- All numbers, issue titles, log lines and timestamps are **plausible mock data**
  taken from the real ledger/router/config shapes. Do not ship them as strings —
  they are there to show density and formatting.

The design deliberately uses **no design system**. Broadsheet is bound to the
design project but was ruled out for this console by the user: they asked for a
minimally styled, maximally readable, neutral light/dark utility. Do not
reintroduce serif type or the cyan/magenta accents.

---

## Design tokens

Two themes as CSS custom properties on a wrapper class. Light is the reference.

| Token | Light | Dark | Used for |
| --- | --- | --- | --- |
| `--bg` | `#ffffff` | `#0f1113` | page ground |
| `--surf` | `#f4f5f6` | `#181b1e` | left rail, log panel |
| `--ink` | `#0d1013` | `#f2f4f6` | body text |
| `--mut` | `#4a5158` | `#a7aeb5` | secondary text, metadata |
| `--line` | `#d6dadd` | `#2b3135` | 1px rules, gauge tracks, button borders |
| `--acc` | `#1256c4` | `#7cb0ff` | running state, links, primary actions |
| `--accq` | `#e8f0fd` | `#16243a` | accent-quiet fill (historical prototype, chips) |
| `--warn` | `#8f4a06` | `#e59a5c` | paused, past estimate, over soft limit |
| `--warnq` | `#fcf0e6` | `#2b1d14` | warning banner ground |
| `--bad` | `#a8180f` | `#f4918a` | needs-you, p1, hard limit, Fail |
| `--badq` | `#fdeceb` | `#2e1a18` | needs-you banner ground |
| `--good` | `#10602c` | `#62d68f` | confirmations (passed, saved) |

Contrast: `--ink` on `--bg` ≈ 18:1, `--mut` on `--bg` ≈ 7:1, and every accent
is a deep step so 13px text on it still clears 4.5:1. **The earlier gold
(`#8a5b00` / `#e0b155`) was rejected as unreadable — do not reinstate it.**

**Theme resolution.** Three states: `auto` (default) follows
`prefers-color-scheme` live via a `matchMedia` change listener; `light` and
`dark` override. The header/rail button cycles auto → light → dark → auto and
labels itself with the current state.

### Type

System UI stack (`system-ui, -apple-system, "Segoe UI", sans-serif`) for
everything except numbers and identifiers, which use
`ui-monospace, SFMono-Regular, Menlo, monospace` with
`font-variant-numeric: tabular-nums`. Monospace carries issue refs
(`mahler#41`), platform names, percentages, timestamps, state chips, priority
chips and log lines — anything you scan or compare rather than read.

| Role | Size / weight / line-height |
| --- | --- |
| Brand "Mahler" | 16–17px / 600 / 1 |
| View title (desktop header) | 15px / 600 / 1 |
| Section label (`ACTIVE RUNS · 2`) | 10.5px mono / 400 / 1, `letter-spacing: .1em`, uppercase, `--mut` |
| Needs-you question | 14.5px (desktop) / 15px (phone) / 400 / 1.45 |
| Body + table cell | 13px / 400 / 1.45 |
| Metadata line | 11px mono / 400, `--mut` |
| Run timing, percentages | 11–11.5px mono, tinted by state |
| Log line | 11.5px mono / 1.5 |
| Button label | 12.5–14px / 600 (primary) or 400 (secondary) |

### Spacing, radius, borders

- Radius: `4px` on buttons, inputs, cards and gauges; `6px` on desktop dialogs;
  `20px` (pill) on chips; `18px` on the phone frame (prototype only).
- Section gap 14–18px; card padding 11–14px; page padding 14px (phone) /
  16–20px (desktop).
- **No shadows and no filled cards in the content area.** Structure is 1px
  `--line` rules and whitespace. The only filled surfaces are the left rail
  (`--surf`), the log panel (`--surf`), banner grounds (`--warnq` / `--badq`)
  and primary buttons.
- Left-edge accent: a 3px solid border-left in `--bad` marks a bad banner.
  Urgency edges (mahler#1112) use the same 3px edge on cards and rows:
  `--bad` for failed items and Recent problems; `--warn` for needs-you questions,
  backlog rows and changes waiting to be tested. Everything else, including
  parked items and active runs, stays neutral. `state.py` decides each row's
  `edge`; rows reserve the 3px so edged and plain rows line up.

### Touch targets

Every phone control is `min-height: 44px` (`48px` on sheet confirm buttons).
Desktop drops to `min-height: 32–38px`. Filter chips and inline Undo buttons are
`30px`. Do not go below these.

---

## Shared state model

Both form factors read one state object. Field names below are the prototype's;
rename freely, but the transitions matter.

| State | Type | Meaning |
| --- | --- | --- |
| `theme` | `"auto" \| "light" \| "dark"` | persist across sessions |
| `paused` | bool | Pause All. Drives banner + header state label |
| `peakOverride` | bool | true = Claude may build during peak hours |
| `tab` | `"now" \| "triage" \| "browse"` | phone view |
| `dtab` | `"now" \| "needs" \| "test" \| "capture" \| "backlog" \| "history"` | desktop view |
| `answers` | `{ [itemId]: string }` | needs-you answer, optimistic, undoable |
| `drafts` | `{ [itemId]: string }` | typed reply in progress |
| `uat` | `{ [itemId]: "pass" \| "fail" }` | Historical prototype verdict state; retired |
| `capture` / `project` / `attached` | string / string\|null / bool | capture composer |
| `open` | `{ [project]: bool }` | backlog group expansion |
| `digestOpen` / `digestSeen` | bool | "3 new" filter chip |
| `bannersOpen` | bool | expanded banner stack |
| `runId` / `bugId` / `undoId` | id \| null | which overlay is open |

Every mutation in the prototype is local and optimistic. In the real console each
one is a POST that writes a ledger event; the UI should apply optimistically,
then reconcile on the next poll. Poll interval: today's page refreshes every 30s;
keep that, or use SSE if `serve.py` grows it.

### Derived values

- **System state** — `paused` → `PAUSED`; else `runs.length` → `RUNNING · N`;
  else `IDLE`. Colors `--warn` / `--acc` / `--mut`.
- **Run progress** — `min(100, round(elapsed / estimate * 100))%`. Under
  estimate: `--acc`, label `"18m of ~26m"`. Over: `--warn`, label
  `"34m · 12m past estimate"`.
- **Quota bar** — worst window fills the bar; a 1px `--ink` tick at 55% opacity
  marks the soft line. Hard/backed-off platforms fill 100% in `--bad` and label
  `off`; unmetered platforms fill 0% and label `unmetered`.
- **Badge counts** — Triage badge = needs-you items with no answer yet. Rail
  "What changed" = recent shipments, with no attention count. Rail "Event stream" = `3 new` until
  `digestSeen`.

---

## Screens — phone (`2a`)

390 × 772 reference frame (Pixel-class). Fluid: single column, everything
`max-width`-free, one vertical scroll container between a fixed header and the
overlays.

### Header (fixed, both tabs)

Two rows inside a `1px --line` bottom border:

1. Brand `Mahler` + state label (`RUNNING · 2`, 10px mono, tinted) on the left;
   on the right a theme button (44×36, bordered, label `Auto`/`Light`/`Dark`) and
   a **Pause all / Resume** button (36px tall, 12px horizontal padding,
   `white-space: nowrap`, `flex: none`). Paused state inverts it to a filled
   `--acc` button reading `Resume`.
2. A three-up tab row, each tab `flex: 1`, 46px tall, `border-bottom: 2px`
   (`--ink` when active, transparent otherwise), label 15px (600 active / 400
   inactive), with a small mono count beside it: `Now` + run count in `--acc`,
   `Triage` + needs-you count in `--bad`, `Browse` (no count).

**Landing tab:** open on `Triage` if anything is in needs-you,
otherwise `Now`.

### Now

The health view. Sections top to bottom:

1. **Peak-hours line** — one bordered, tappable 44px row. Label (12.5px,
   `--mut`): *"Claude peak hours 05:00–11:00 PT — planning only, free tiers
   build"*; right side action word `Override` in `--warn`. Overridden state
   reads *"Peak hours overridden — Claude may build until you switch back"* with
   `Restore` in `--acc`. Tapping toggles. **Semantics: during peak hours free
   tiers keep building and only Claude is held back.** This is not in the
   codebase yet — see Open questions.
2. **Section header** — `ACTIVE RUNS · N` with, beside it, a pill chip reading
   `3 new` (6px `--acc` dot + 10.5px mono label) when there is an unseen digest.
   Tapping expands the digest **below the header, above the runs**: three
   `HH:MM — event text` lines and a `Mark all seen` link that clears the chip
   permanently. A right-aligned link toggles the mock 0-runs scenario (prototype
   affordance only — do not ship).
3. **Run cards** — bordered, tappable, 44px min. Issue ref (12.5px mono) left,
   platform badge right (10px mono, bordered, `--mut`); title 14px; a 3px
   progress bar; then timing (tinted) left and live status right
   (`pushing commits`, `no tool call 6m`). Tap → full-screen run detail.
4. **0-runs explanation** (replaces the run list when nothing is running) —
   a bordered block headed *"Nothing is running. Four things are holding it:"*,
   then one row per binding reason, each a plain-English sentence, a countdown in
   mono `--mut`, and where an escape exists an outlined `--acc` button:
   - *"Claude is in your peak hours — it plans but doesn't build until 11:00 PT.
     Free tiers are unaffected."* · `42m left` · **Let Claude build**
   - *"agy-claude and agy-gemini are both past 85% on the weekly window, so the
     scheduler won't start there."* · `weekly resets Mon 00:00` · no override
   - *"kilo and cline-free are backing off after quota errors."* ·
     `kilo 18m · cline-free 47m` · **Clear backoff**
   - *"mahler#39 holds the project's only parallel slot until its PR merges — CI
     has been pending 6 minutes."* · `verify timeout in 54m` · **Open PR #112**

   Verbosity is variable by design: list every reason that is actually binding,
   with a countdown when one exists and an override only when the user can
   genuinely act.
5. **Capacity** — `CAPACITY` label plus one sentence, e.g. *"3 of 6 quota pools
   available — agy-claude, agy-gemini, copilot. claude is held by peak hours
   until 11:00; kilo is backing off until 11:12."* Then `All quota gauges →`
   linking to Browse.

### Triage

1. **Banners** (see Alerts) — at most one expanded, the rest behind a summary
   line. Triage only; never on Now.
2. **`NEEDS YOU · N`** — one card per item: 3px left border (`--bad` for p1,
   `--line` otherwise), a meta row (ref · priority chip · `waiting 42m`), the
   question at 15px/1.45, then two answer buttons side by side (first filled
   `--acc`, second outlined) at 44px, and below them a 44px text input
   (*"or say something…"*) with a 44×44 send button. Answering collapses the
   card to `You said: <answer>` + an `Undo` link.
3. **`WHAT CHANGED`** — recent shipments with evidence and staging/PR links.
   Optional **This is broken** opens the bug sheet and files linked p1 fix work.
   No verdict count or pass control: automated evidence or 14 quiet days completes
   work; adverse evidence inside that window reopens an early automated completion.
4. **`CAPTURE`** — 3-row textarea (*"Type or dictate. Goes to the inbox — no
   project needed."*), a wrapping row of pill project chips
   (`inbox (no project)` selected by default, then `mahler`, `groundwork`,
   `couch-tour`), a dashed 44px attach button that toggles to
   `screenshot-2026-09-14.png ✓`, and a filled 44px **Save**. Saving clears the
   composer, prepends the item to that project's backlog group, auto-expands it,
   and shows *"Saved to mkny13/&lt;project&gt; as a new issue · sorting run queued. It
   settles 10 minutes before anything picks it up."*

### Browse

Order: **quota → backlog → history**.

1. **`QUOTA · WORST WINDOW`** — per quota pool: name (12.5px mono) + model
   (10.5px mono `--mut`, ellipsised) on the left, state label right; a 12px bar
   with the soft-line tick; then a detail line (*"5h 63% · weekly 44% · soft line
   60%"*). Footnote: *"Tick marks the soft line — Mahler stops starting runs
   there. Hard line yields work in flight."*
2. **`BACKLOG`** — one collapsible group per project. Header row (44px) with the
   project name and `N open · show|hide`; expanded rows are priority chip ·
   title · state chip, separated by 1px rules.
3. **`HISTORY`** — `HH:MM` · `event_kind` · detail, one row per event. Merge
   events carry a 36px `Undo` button that opens the revert confirm sheet.

### Overlays (phone)

- **Run detail** (full screen) — back link `← Now` + ref; title, then a mono
  meta line (`agy-claude · run 118 · worktree 41-118 · epoch 3 · lease held`);
  progress bar + timing; `LIVE LOG` panel on `--surf` with newest-first mono
  lines tinted by kind (tool calls and heartbeats `--mut`, commits `--ink`,
  passing verify `--good`, stalls `--warn`); footer **Leave running** (outlined)
  and **Stop & hand off** (outlined `--bad`), both 48px.
- **Bug sheet** (bottom sheet over a `rgba(10,12,14,.5)` scrim) — *"What went
  wrong?"*, mono meta line for the failed item, a 3-row textarea
  (*"One line is enough — it opens a p1 bug with the build SHA and your note."*),
  the dashed attach button, then **Cancel** / **File p1 bug** (filled `--bad`).
- **Undo sheet** — *"Revert &lt;event detail&gt;?"* + *"This opens a revert PR, waits
  for CI, merges it and redeploys. The branch is kept for 14 days."*, then
  **Keep it** / **Open revert PR**. Undo is always confirm-then-act; never an
  act-then-undo toast.

---

## Screens — desktop (`3a`)

`grid-template-columns: 190px 1fr 306px`, min-height 660px, reference width
1200px. The main and right columns each own a 1px `--line` edge. Below ~1100px,
collapse the right column into the bottom of the main column; below ~760px fall
back to the phone layout.

### Left rail (`--surf`)

Brand, then six full-width view buttons (40px, `border-left: 2px` — `--acc` when
active, transparent otherwise; active row also flips to `--bg` and 600 weight),
each with a right-aligned mono count:

`Now` (run count, `--acc`) · `Needs you` (open count, `--bad`) ·
`What changed` (no attention count) · `Capture` · `Backlog` (total items) ·
`Capacity` · `Event stream` (`3 new` until seen).

**The event stream is a rail item on purpose.** The user does not want a live
feed in their peripheral vision — it must be one click away and otherwise
invisible. Do not put it back in the sidebar.

Pinned at the rail's bottom: a `Theme · Auto` button.

### Main column

Header row: current view title, and right-aligned a bordered peak-hours button
(*"Peak hours until 11:00 · Claude plans only"* + `Override`).

- **Now** — peak-hours sentence, then `ACTIVE RUNS · N` as dense rows
  (`grid-template-columns: 124px 1fr 100px 116px 90px` — ref, title, platform,
  timing, mini bar), 1px rules, whole row clickable. 0-runs state is the same
  reason block, laid out horizontally: sentence, countdown, override button.
  Capacity sentence below a rule; the `Capacity` label is a link to the
  full-screen Capacity view.
- **Capacity** (mahler#335) — defaults to one bordered card per quota group:
  account/provider name, worst label, slot count, the gauge bar with its soft
  tick, and a row per quota window (`5h · bar · 63% · soft 60% · resets 13:40`).
  A shared pool appears exactly once here—never again as one of its capability
  aliases. **By capability** switches to the individual routable model slots,
  grouped into Large, Medium, and Small routes by the largest issue size each
  slot can take. Each slot carries its shared account reading and its own soft
  line; the selection persists in local storage. Reachable from any view via
  the rail. (Now and the sidebar no longer repeat capacity — mahler#532.)
  In both modes, a card with running or stopping tasks has a 1px blue accent
  border, an **in use** header badge, accent model text, and active issue refs
  in its metadata. Shared pools aggregate their member slots. The highlight
  clears on refresh once all those runs finish; quota availability stays
  independent. No filled background, shadow, animation, or transition.
- **Needs you** — banners first, then one row per item: question + meta (+ a
  34px inline reply input) on the left, answer buttons right-aligned, `Undo`
  after answering.
- **What changed** — recent shipments with evidence, staging/PR links and optional
  **This is broken** reporting through the bug sheet. No pending-verdict count,
  bulk pass action or owner testing queue. It is a hidden view: neither layout's
  Needs you shows it, and Built is the visible shipment history (mahler#2295). D10 retains historical evidence while completion uses automated
  evidence or a 14-day quiet period, with early adverse reopening.
- **Capture** — same composer at `max-width: 560px`, plus an explicit target
  line: *"Opens a GitHub issue in mkny13/&lt;project&gt; · labels type:feature, p2,
  mahler:inbox"* (reads *"the inbox repo"* with no project selected).
- **Backlog** — collapsible groups; rows are
  `grid-template-columns: 34px 1fr 84px` (priority, title, state).
- **Event stream** — rows are `grid-template-columns: 46px 108px 1fr 74px`
  (time, event kind, detail, Undo).

### Right sidebar (standing status, same on every view)

1. State label + **Pause all / Resume** on one row.
2. **Needs-you card** — the single oldest open item: `NEEDS YOU · N` label, the
   question, ref + wait time, its answer buttons, and `All N →`. Hidden when the
   queue is empty.
3. `Event stream →`.

Backlog and Capacity are **not** repeated here (mahler#532): they are their own
views, and rebuilding them beside every page made every page slower.

There is deliberately **no quick-capture box here** — Capture is one rail click
away, and a second composer was redundant.

Desktop overlays are the same bug and undo flows as centered 430px dialogs
(6px radius, `rgba(10,12,14,.45)` scrim, right-aligned actions).

---

## Alerts & notifications

None of this exists in the codebase yet; it was designed from the user's
priorities. Three mechanisms:

**1. Persistent banners** for blocked states, in Triage / Needs you only, never
on Now. Full-width, `--warnq` or `--badq` ground, 3px left border, a mono
uppercase kind label, one plain-English sentence, and an action button when
there is a way out. **At most one is expanded** — the most severe — with the
rest collapsed behind a tappable summary line (*"1 more notice · run sat
silent"*) so runs stay above the fold.

Severity order and copy:

1. `PAUSED BY YOU` (`--warn`) — *"Nothing new will start. Runs in flight finish
   at their next checkpoint. Quota probes and GitHub sync keep going."* ·
   **Resume all**
2. `ALL PLATFORMS OVER SOFT LINE` (`--warn`) — *"Every builder is at or past its
   soft line, so the scheduler is holding. It starts again on its own as windows
   roll over."*
3. `HOT HOLD · <project>` (`--warn`) — *"You have uncommitted edits in
   groundwork from 4 minutes ago. No new runs start there until 20 minutes after
   you stop. Work in flight continues."*
4. `RUN SAT SILENT · <platform>` (`--bad`) — *"Run 124 printed nothing for 10
   minutes and was stopped. Check the Mac mini for a macOS permission dialog —
   it blocks the agent with no output."* · **How to fix**

**2. Unread digest** — a small `3 new` filter chip beside the `ACTIVE RUNS`
label, expanding in place to the events since the last look, with `Mark all
seen`. It is a chip, not a banner: an earlier card-style digest was rejected for
interrupting the flow.

**3. Severity tiers** — needs-you events are full-ink `--ink`; FYI events are
`--mut`. The same split governs push: needs-you pushes, FYI accumulates into the
digest. Existing ntfy delivery is the transport; tapping a needs-you push should
deep-link to that item in Triage / Needs you.

---

## Behavior notes

- **Pause all** is a single toggle, immediate, no confirm. It shows its banner
  and flips the state label; it does not kill running work.
- **Peak-hours override** is a toggle with no confirm, and it is reversible from
  the same control.
- **Needs-you answers** apply optimistically with an inline `Undo`; the typed
  reply and the buttons write the same field.
- **This is broken** always goes through the bug sheet — never a bare fail.
- **Undo a merge** always confirms first.
- **Capture** never blocks on project selection; unassigned captures create the
  `inbox` group.
- Transitions: none beyond default; this is a utility console, not an
  experience. Keep any state change instant.

## Backend surface this implies

Read (all already in the ledger / `mahler status`): active runs with elapsed vs
estimate and last status; items by state per project with priority; quota per
platform per window with soft/hard thresholds, reset times and backoff; recent
events. Plus two things that are **not** in the ledger today: a per-run live log
tail, and a structured "why is nothing running" answer (the scheduler knows all
four reasons; it needs to expose them).

Write: pause/resume; peak-hours override; answer a needs-you item (comment +
state transition); optional failure report (file p1 bug, link, route); create an
issue from capture with labels `type:*`, `p2`, `mahler:inbox`; stop-and-hand-off
a run; open a revert PR; clear a platform backoff; mark digest seen; in-app settings
(mahler#353).

## Data shown (all mock)

Platforms, models and thresholds are current as of the last rescan of
`mahler/config.py`:

| Platform | Model | Windows | Soft / hard |
| --- | --- | --- | --- |
| `claude` | `sonnet` | 5h, weekly | 60/70 · 70/80 |
| `claude-low` | `haiku`, size s only | 5h, weekly | 60/70 · 70/80 |
| `agy-claude` | `claude-opus-4-6-thinking` | 5h, weekly | 85/85 · 90/90 |
| `agy-gemini` | `gemini-3.8-flash-high` | 5h, weekly | 85/85 · 90/90 |
| `agy-gemini-pro` | `gemini-3.1-pro-high` | 5h, weekly | 85/85 · 90/90 |
| `cline-free` | free tier, size s only | unmetered | backoff 60m |
| `copilot` | `claude-sonnet-5` | monthly (1500 AI credits) | 80 · 95 |
| `kilo` | `kilo-auto/free`, size s only | unmetered | backoff 60m |
| `codex` | `gpt-5.6-terra` | 5h, weekly | 70/90 · 70/90 |
| `codex-low` | `gpt-5.6-luna`, size s only | 5h, weekly | 70/90 · 70/90 |
| `codex-high` | `gpt-5.6-sol` | 5h, weekly | 70/90 · 70/90 |
| `work-codex-gpt1-astra` | `gpt-6-astra` | 5h, weekly | 100/100 · 100/100 |

Mock runs: `mahler#41` on agy-claude (18m of ~26m), `groundwork#83` on
cline-free (34m, 12m over). Mock needs-you: `couch-tour#9` (API key, p1),
`groundwork#81` (date format, p2), `mahler#36` (watchdog test, p1, 3 attempts).
Historical prototype UAT fixtures: `mahler#39`, `groundwork#87`. Projects: mahler, groundwork,
couch-tour.

## Assets

None. No images, no icon font, no SVG. The few glyphs are text characters
(`←`, `↑`, `▴`, `▾`, `↗`, `→`, `·`). If you add icons, the design has no
opinion — but it needs none.

## Open questions for the implementer

1. **Claude peak hours (5–11am PT) do not exist in the codebase.** The design
   assumes: Claude is held back from building, free tiers keep building, and a
   manual override releases Claude until toggled back. `ROADMAP` has
   *"peak-hours reserve for interactive Claude"* as a backlog item — build that
   first, or the header control has nothing to toggle.
2. **Live log tail** — no endpoint exists. Either tail the run's `log_path` or
   drop the log panel and keep the run detail to metadata + Stop.
3. **Structured idle reasons** — the scheduler decides these already but does not
   record them. Without them the 0-runs view degrades to one generic sentence,
   which is the single most valuable thing in the design.
4. **Not surfaced anywhere:** routing preference order (`sort` vs `build` lists),
   and why Claude's thresholds are tighter than everything else (60/70 vs 85/85).
   Both are visible in `config.py` and invisible in the console.

## Files in this bundle

- `HANDOFF_PROMPT.md` — paste into Claude Code to start the build.
- `Mahler Console v2.dc.html` — the design reference. Build **turn 3 / `3a`**
  (desktop) and **turn 2 / `2a`** (phone). `2b`, `2c` and `2d` are rejected
  desktop alternatives kept for context only.
- `support.js` — the prototype runtime. Required to open the HTML; **not** part
  of the implementation.
- `screens/` — reference screenshots, light theme at 2x:
  - `desktop-01-needs-you.jpg` — default landing view, banner + needs-you rows
  - `desktop-02-now.jpg` — active runs, dense rows
  - `desktop-03-now-zero-runs.jpg` — the idle explanation with countdowns and
    overrides
  - `desktop-04` — historical prototype UAT screenshot (superseded; filename retained)
  - `desktop-05-capture.jpg` — composer with the GitHub issue target line
  - `desktop-06-backlog.jpg` — collapsible project groups
  - `desktop-07-event-stream.jpg` — history with inline Undo
  - `phone-01-triage.jpg` — historical prototype banner, needs-you cards, UAT, capture
  - `phone-02-now.jpg` — peak-hours line, digest chip, run cards
  - `phone-03-now-zero-runs.jpg` — the idle explanation on a phone
  - `phone-04-run-detail.jpg` — full-screen live log + Stop
  - `phone-05-browse-quota.jpg` — quota gauges with models and soft-line ticks

---

## Implementation (D27)

How the design maps onto Mahler. The decision and its reasons are DESIGN.md D27.
The code is `mahler/console/` (state, page, actions, CSS, JS), served by
`mahler/serve.py`.

### Atlas: project inventory cache (mahler#1532)

`mahler/atlas.py` keeps an inventory of every project, managed or not, for the
Projects view. Sources are enabled configured projects, the direct child folders
of `[atlas] scan_roots` (default `~/scripts`, `/Volumes/ExtSSD160/scripts`), and
Claude Code session files (`~/.claude/projects/*/*.jsonl`, first 50 lines, for
`cwd`). `[atlas] ignore` (names, or paths with `/`) filters discoveries, never
managed projects; `[atlas.phase]` overrides a phase, a path beating a name.
Folders outside the roots and managed paths are never touched (no stat, list,
resolve or git): they are recorded from session data alone, so an iCloud folder
cannot hang a scan. Symlinks inside the roots are resolved and merged; an
escaping link is not followed. Phases: managed = `onboarded` (no items ever),
`building` (open items or a run in 7 days), else `steady`; unmanaged = `idea`
(no git and under three non-doc files, or session-only) else `prototype`.
The whole scan has an 8 s budget (scoped SIGALRM, restoring any enclosing timer);
a timeout keeps the previous cache. The result is `{scanned_at, projects}` in kv
`atlas:scan`; the tick refreshes it at most once an hour (`atlas:last_attempt`
throttles failures too, and paused ticks still run it; dry-run ticks do not).
`mahler atlas scan` forces a refresh; `mahler atlas show` reads the cache only.
Claude Code deletes sessions after about 30 days, so `sessions` counts recent work only.

### Projects (mahler#1533)

A read-only view over the cached Atlas scan (`atlas:scan`, mahler#1532). `state._projects`
reads the cache only and never scans, so the 30 s refresh stays fast. It sits right after
Backlog on desktop; the rail count is the number of early projects.

- **Phases and order:** idea, prototype, onboarded, building, steady, then most recently
  touched first. "Early" means idea, prototype or onboarded.
- **Summary strip:** five phase counts; the first three are tagged "early". Clicking one
  filters to that phase.
- **Filters:** Early (default), Not in Mahler, Building + steady, Work, All.
- **Columns:** Project (freshness dot, name, `work` tag), Phase, Open, Done, Runs/wk, Last
  touched, What it is. Unmanaged rows show `–` for Open, Done and Runs/wk. Header buttons sort
  by Project (A to Z), Open (desc) and Last touched (most idle first); a second click returns
  to phase order. Filter and sort live in localStorage (`mahler.projects.filter`,
  `mahler.projects.sort`) and are re-applied after each refresh. The table has its own
  `overflow-x: auto` wrapper.
- **Freshness dot:** green when touched within 7 days, amber within 30, hollow beyond.
- **Phone:** no new tab. The same rows, as a stacked list with the same pills, sit at the top
  of the Browse tab.
- **Detail overlay:** a row click opens a read-only panel (description, phase, path, first
  seen, last touched, Claude Code sessions "last ~30 days", and for managed projects the
  open/done/runs counts and open items). It is requested as `project_detail=<key>`, because
  `project` already means the scope.
- **Incubator mode (mahler#1536):** a List / Incubator switch sits above the controls. List is
  the default; the choice is saved in localStorage (`mahler.projects.mode`, guarded reads and
  writes, anything but `incubator` means List). Incubator shows only idea, prototype and
  onboarded records as cards (same on desktop and phone), ordered by phase, then oldest
  `last_touched` first (never touched sorts first). A card has the name with freshness dot,
  phase chip, the ladder idea → prototype → onboarded → first ship with the current rung
  marked, description, last-touched age, the next step, and the Park / Archive actions (below). Next steps are fixed copy in `state.PROJECT_NEXT_STEPS`, no
  model: idea → `file_issue`, prototype → `onboard`, onboarded → `file_first_issue`.
- **Park, Archive, Restore (mahler#1537):** owner-only workflow state, kept in one versioned
  ledger KV document (`atlas:states`, `{"v": 1, "states": {key: {state, at}}}`) keyed by the
  stable Atlas record key. It never writes `[atlas]`, folders, git or GitHub, and it is backed
  up with the ledger. `POST /api/atlas_state {key, state: park|archive|restore}` accepts only a
  key in the current cached scan, queues the change for 60 seconds, and replaces any older
  pending change for that key. The card shows "Parking… / Archiving… / Restoring…" with Undo
  (`atlas_state_undo {id}`), which works only while the action is still pending. The tick
  rechecks the key against the latest cache, applies it, and emits a `project_state` event; a
  repeat is skipped as "already …", a vanished key is skipped, a failed write is a failed
  outbox action. Visibility: **parked** records leave the Incubator but stay in the List and
  board and in phase counts; **archived** records leave the List, board, Incubator, counts and
  the nav badge. The `Parked & archived` filter shows both as cards with a Restore button.
  Restore removes the override, so the record returns to wherever its Atlas phase puts it.
  Archive asks for confirmation (`data-confirm`). Same controls on desktop and phone.
- **Incubator issues (mahler#1538):** each card's next step opens a server-rendered composer
  (title and body, editable) that queues `POST /api/atlas_issue {key, kind, title, body,
  client_id}` for 60 seconds, with a pending line and Undo (`atlas_issue_undo {id}`). Targets
  are never taken from the request: `File as issue` (idea) and `Onboard to Mahler`
  (prototype) go to `[atlas] intake_project`, an optional enabled Mahler project (for example a
  managed ideas repository; validated at load, nothing hard-coded). Without it both buttons are
  disabled with the reason. `File first issue` (onboarded) goes to the card's own enabled
  managed project, with a blank title and body. Templates (`state.issue_template`) use only
  Atlas fields: the idea carries its description and source key; the prototype is titled
  `Onboard <name> to Mahler` with path/repo, description and a checklist (repository
  visibility, git/GitHub, project config, first product issue). **Onboarding** here means that
  request issue only: the action never runs git, creates a repository, or touches the folder.
  The tick rechecks key, expected phase, parked/archived state, enabled target and target
  mapping, then creates the issue through the target project's own GitHub client with its scope
  label (when configured) plus `type:feature`, `p2`, `mahler:inbox`. A `client_id` (and a body
  marker) makes repeats idempotent. The outbox result holds the issue URL and number; an
  `atlas_issue` event is recorded on the target project; failures stay visible as failed actions.
- **Empty state:** "No scan yet. It runs hourly, or run `mahler atlas scan`." (no cache, or a
  corrupt one).

### Shipment contract (owner, 2026-10-06)

The historical manual queue accumulated 277 pending changes versus 5 verdicts,
all passes (last 2026-09-27). It is retired: What changed is history, not an owner
inbox. Automated evidence or exactly 14 days with no defect reported completes a
shipment. Adverse evidence inside that window reopens early automated completion;
optional reports create fix work. Historical `uat` storage remains intact (D10).
The separate console walkthrough remains a software testing practice.

### Shipped implementation

- Both layouts (`3a` desktop, `2a` phone) in one server-rendered document, both
  themes, the 1100px and 760px breakpoints, the 30-second refresh.
- Now (runs, live status/logs, the 0-runs explanation), Needs you,
  Backlog and the desktop dependency graph, Event stream, What changed, quota
  gauges, the right sidebar, banners, the unread-digest chip, and run detail.
- Writes that only touch the ledger: Pause all / Resume, the peak-hours override,
  Clear backoff, and marking the digest seen.
- Tick-applied writes: structured needs-you answers with a 60-second Undo,
  Capture with image attachments, Stop & hand off, optional This is broken reports with a linked p1 bug, and confirmed merge reverts through the normal CI-gated pipeline.
- Scheduler-recorded structured holds, automatic console restart after a code
  update, and ntfy needs-you deep links.

### Project scope and Overview (mahler#1119, mahler#1122)

The optional `project` query parameter selects an enabled project; absent,
empty, disabled, or unknown names keep the Mahler-wide view. The desktop rail
and phone header expose the same switcher, with each enabled project's current
status and latest published version. Project scope lands on Overview and limits
Needs you, Backlog, Releases, Stats, and Event stream to that project. Capacity,
Models, and Settings are Mahler-wide and are not offered in project navigation.
Changing scope updates the URL, preserves the active layout, and survives reload;
choosing all projects removes the query parameter and restores the normal landing
view.

#### Overview Information Hierarchy and Ordering

The Overview answers what is open, active, blocked, shipping and recently completed,
plus what changed since the owner last looked, without changing autonomous execution.

1. **Desktop Header (`.dhead`):**
   - Project name, status chip (`RUNNING · N`, `PAUSED`, `IDLE`), published version chip, repository URL link (`owner/repo ↗`).
   - Parallel jobs indicator with stepper buttons (`Parallel jobs · N running · max M`).
   - Pause / Resume button for this project, and `+ Add issue` button (opens Capture overlay).

**Overview header controls (mahler#1124).** The stepper writes `max_parallel` through the
targeted `set_max_parallel` action, never the Settings form: `config.set_project_max_parallel`
reloads `config.toml`, accepts only an enabled project and a non-boolean integer 1–64 (− is
disabled at 1, + at 64), changes only `[projects.<name>].max_parallel`, and replaces the file
privately and atomically; on any failure the file is left untouched. It does not raise the
limit on its own and never stops running jobs. Beside it the read-only copy
`Mahler-wide: X of Y in use` shows running/stopping runs against `concurrency.total`.
**Pause project / Resume project** (`pause_project`, `resume_project`) is operational state,
not config: one ledger KV flag `project_paused:<name>`. A paused project supplies no new
sort/build/fix/review candidates (the scheduler holds `project_paused`) and takes no slot,
but active runs continue and still count. It stays enabled, listed in the scope switcher as
`paused`, and its Overview stays reachable. Repeats are idempotent; only real transitions
emit `project_pause` / `project_resume` events. Distinct from **Pause all**, which stops every project.

2. **Main Column Ordering:**
   - **Headline KPIs (`.kpis.five`):** Six headline measures: open count with 7-day delta (`open · −N in 7d`), active run count (`active`), queued count with next item reference (`queued · next #N`), waiting on owner with wait age (`waiting on you · 2h 10m`), other blocked count (`blocked otherwise`), and done in 7 days with last shipment age (`done 7d · last 3h ago`).
   - **Needs you:** Open owner questions for this project, answerable inline via option buttons (`data-act="answer"`) or custom text input, with pending replies and undo.
   - **Active now:** In-flight runs showing issue ref and title, role, platform, timing progress (`14m of ~25m`), and visual progress bar.
   - **Queued & Blocked (`.two`):** Two equal columns. Queued shows open items in dispatch order linking to Backlog; Blocked shows items waiting on owner, dependencies (`waits on #N`), parked CI failures (`parked · CI red twice`), or scheduler holds.
   - **Shipping Pipeline (`.pipe`):** Built-but-unfinished changes and recently merged items showing the 6 stage dots: Built → PR → CI checks → Review → Merged → Confirmed live. Below it, an expandable plain-English "How a change ships" explainer accurate to DESIGN D18, D11, and D10 (all prose kept in `state.py`).
   - **Dependencies Graph (`.graph`):** Accessible SVG DAG for interdependent items within the project, showing ranked columns and a color-coded status legend (needs you, waiting, running, done).
   - **Completed · last 7 days:** Work merged within the last 7 days, indicating platform, age, and verification state (`verified` or `quiet N/14d`).
   - **Activity:** Project-scoped recent ledger events.

3. **Right Sidebar (`.project-side`):**
   - **What's new · since you last looked:** Shipped changes since the owner's last acknowledged event with a `Mark read` action (`data-act="brief_seen"`).
   - **Releases:** Current published version, unreleased draft change count, suggested version, and `Cut release →` action (`data-open-release`).
   - **Open issues · 30 days:** 30-day net backlog trend line and 30d net change.
   - **Who built it · 30 days:** Proportional breakdown of builds across AI platforms over the last 30 days.
   - **Project settings:** Read-only summary of the project's configured account and verification command (`verify`).

#### Shipping Stage Evidence Rules

Stage status is derived solely from recorded ledger evidence:
- **Built:** Always green (`ok`) once the agent finishes its work branch and local verification.
- **PR:** Green (`ok`) when a GitHub pull request is opened by the conductor; neutral if pending.
- **CI checks:** Running checks show in-progress (`now`) with progress text (`3 of 5`); passing checks show `ok`; failing checks show `bad` with the failing check name (`✕ test_chat`).
- **Review:** Active independent review shows in-progress (`now`) with reviewing platform; failed review shows `bad` (`review failed; fixing`); clean review shows `ok`.
- **Merged:** Shows `ok` once merged to main; prior stages remain neutral until merged.
- **Confirmed live:** Post-merge check pass marks `ok` (`verified`); unverified changes within the 14-day post-merge window show waiting (`wait`) with `quiet N/14d`.
- **Ambiguous or unavailable stages** remain neutral rather than inventing synthetic evidence.

#### Phone Condensation

On mobile devices, the Overview collapses into a single condensed tab (`.tabv-overview`):
- Compact headline block (`.ph-open`) combining open count, 7-day delta, and inline breakdown (`1 active · 4 queued · 1 on you · 2 blocked · 7 done 7d`).
- Inline Needs-you cards with direct answer buttons.
- Active runs with platform and timing.
- Combined Queued and Blocked list.
- Shipping rows with status badges and PR references.
- Compact parallel jobs control, What's new list, and Release summary.

### Changed from the design (owner, 2026-09-15)

These override the verbatim spec above.

- **Hot hold wording.** The designed banner said "You have uncommitted edits… No
  new runs start there", but Mahler detects an active Claude Code session, and a
  hot hold only holds builds. It now reads: *"You were working
  in groundwork with Claude Code 4 minutes ago. No new builds start there until 20
  minutes after you stop. Work in flight continues."*
- **No inbox; a project dropdown.** Capture always files into a project, chosen
  from a dropdown beside the text box: one composer, no second step. The design's
  `inbox (no project)` chip, the project chips, the target line, "the inbox repo"
  and the inbox backlog group are all dropped. The dropdown remembers the last
  project you saved to; the very first time it reads `Project` and Save waits for
  a choice. The placeholder becomes *"Type or dictate."*

### Judgment calls the design didn't settle

- **Peak override.** From the console it holds until you switch it back, as the
  copy says. `mahler peak --off` keeps its timed default. The desktop header button
  only appears inside the window or while an override is live; the Now line
  always shows the schedule.
- **Digest on desktop.** Opening the Event stream marks it seen (the desktop has
  no Mark all seen link).
- **Run detail on desktop** opens as a centred dialog, like the other desktop
  overlays but 560px wide.
- **Gauges** default to one quota group (claude and claude-opus share one), with
  capability suffixes deliberately omitted; a shared quota never also gets an
  alias-level card in that view. The Capacity toggle exposes routed models by
  Large, Medium, and Small route capacity when needed. The model line carries the plan (`plan` in the
  platform config, e.g. `free tier`, `business plan`), or the account for a
  second login.
- **Event stream** leaves out lease and stats bookkeeping, and the state changes
  that repeat a `run_started`, `pr_opened` or `pr_merged` row.
- **GitHub remains authoritative.** Needs-you answers use the console queue and
  become normal human GitHub replies; direct replies still work.

### Copy added during implementation

Sentences the design had no text for. Same voice, and reviewable here in one
place:

- Idle reasons: *"You paused everything, so nothing new starts."* (Resume all) ·
  *"claude and work-claude-medium have no fresh quota reading, and Mahler counts unknown
  as over the line."* · *"kilo is on hold after a run never started."* (Clear
  backoff) · *"groundwork has max_parallel set to 0, so its 3 waiting item(s)
  stay put."* · *"You have been working in mahler, so new builds there wait until
  20 minutes after you stop."* · *"Nothing is waiting to start — finished changes
  are waiting on CI."* · headline *"Nothing is running."* when there is no list.
  Kept from the old status page: *"The backlog is empty — nothing to work on."*
  and *"3 item(s) queued, but no platform has headroom for them right now."*
- Quota details: *"no fresh reading — counted as over the line"* (label
  `stale`), *"on hold until 11:12 — a run never started"* (label `hold`),
  *"quota error — backing off until 11:12"*.
- Capacity line phrases: *"is past its soft line"*, *"has no fresh quota
  reading"*, *"is on hold until 11:12"*.
- Hot hold banner: *"under a minute ago"* when it is under a minute.
- Stale page (mahler#1108): *"Couldn't refresh · showing 14:02"* in both headers
  after a failed 30s refresh, with the time the page last updated; it stays until
  the next refresh succeeds (no toast, no reload).
- Event kinds shown: `run_started`, `pr_opened`, `pr_merged`, `escalated`
  (*"retried a tier up (2 → 3)"*), `handoff`, `backoff_cleared` (*"cleared by hand
  on kilo"*), and the state an item moved to (`needs_you`, `ready`, …).

- Scheduler holds (fresh for three minutes): *"{n} item(s) need a builder that
  takes size:{size}, and none in the route does."* · *"{n} {role} item(s) have
  no platform with headroom — {summary}."* Summary groups use `busy`, `past the
  line`, `peak hours`, `too small`, `below required tier`, `no fresh reading`,
  `wrong account`, and `unavailable`; an empty route says `no platforms in the route`.
- *"{n} item(s) were just sorted and settle for {settle_minutes} minutes before
  a build starts."* · countdown `first in {m}m`.
- *"{ref} waits for {refs} to close."* With more than three: *"{n} items wait
  for other issues to close."*
- *"{ref} waits — {area or files} already in progress."* · *"{project} is at
  its limit of {max_parallel} run(s)."* · *"{project} waits — its canonical
  lease host is unavailable."*
- The generic queued/no-headroom sentence is only a fallback when there is no
  fresh scheduler snapshot. Existing quota, peak, backoff, slot and hot-hold
  explanations keep their countdowns and actions. Dry runs print decisions and
  collect holds without replacing the live snapshot.


### Settings (#353)

Settings is a first-class desktop rail view and a persistent phone-header action.
Both destinations render the same complete, server-backed form. It exposes enabled
state, provider and model overrides for configured platforms; ordered sort, plan and
build routes at their existing global/account/project scopes; overall, tier and
project concurrency; and scheduler timing thresholds.

Routing uses ordered rows with touch-sized move, remove and add controls rather than
requiring TOML or comma-separated text. Model inputs suggest models already present
in configuration while remaining editable, because provider CLIs may add model names
before Mahler ships a hard-coded list. Account environment variables and all other
credentials are excluded from the settings projection.

The browser does not replace a dirty settings form during its 30-second refresh.
Save submits one complete snapshot to `POST /api/settings`; the server validates the
whole snapshot, proves the TOML round trip, and atomically replaces `config.toml` only
after every check passes. The page explains that running work is unaffected and the
new configuration is loaded by the scheduler on its next tick.


### Answer delivery (#247)

Answers stay in the ledger for at least 60 seconds, then the next tick posts the
reply using the project's GitHub login, even while paused. Pending answers show
`You said: …` and `Undo`, and do not count as needing attention. Failed sends
return to the open list; their failure is recorded in the event stream.

The tick claims each pending row as `sending` before it posts, so Undo cannot
succeed while that row is being sent. No ledger transaction is open during the
GitHub call, so other writes carry on. Until the outcome is recorded, the console
still shows the row as queued and still refuses a duplicate. If the process dies
between the claim and the record, the next drain fails the row with "interrupted,
check GitHub"; the queue does not automatically retry recorded
failures. Console replies explicitly bypass the GitHub wrapper's agent marker so
the existing comment sync handles answers and `/mahler` commands.

### Weekly quota resets (mahler#603)

Capacity has a third mode, **Weekly**, alongside By quota and By capability.
Desktop and phone Browse show the same compact list: `Sun 13:40 · Claude Personal`.
Each line groups quota pools with the same local reset date and minute, with names
in routing order. Days run Sun–Sat; times within a day run earliest first. Shared
quota groups appear once, and weekly windows take precedence over monthly windows.

Weekly cycles roll forward in whole elapsed 604800-second steps to their next
occurrence, including when this week's reset has passed. No past reset is listed.
Monthly resets are actual dates, never extrapolated. Unknown resets, routes with
no weekly/monthly cycle, and monthly resets outside the current local week each
have a short muted footer. The server's local timezone is named once; each reset
is localized separately across daylight-saving changes.

The schedule is built only for Capacity, phone Browse, and the full state API;
other page fragments omit it. The existing Weekly mode toggle is unchanged.

### Timed project priority (mahler#1123)

Project Overview offers only **1 hour**, **1 day** and **1 week**. When active,
the banner names the one boosted project, shows derived time remaining and the
absolute UTC expiry, and offers Extend and Stop. The scope switcher marks that
project with `▲`. A different project can be selected for priority from its
Overview, but replacing the active boost first asks for confirmation naming both
projects; the server enforces the confirmation too.

There is one durable boost. Its candidates sort before every other project's
candidates, including p1 work, and before static `scheduling.priority_projects`.
After that first key, existing issue-priority, scarce-builder and static-project
ordering remains unchanged. Expiry is reconciled by every scheduler tick, not by
page refresh, and logged once. This affects only the next free slot: project/global
concurrency limits and running work are unchanged. The console writes locally to
the shared ledger and makes no GitHub call.


## Console decisions and screen details

The governing rules and write boundary remain in [D27](../../DESIGN.md#d27--the-operator-console-server-rendered-standard-library-writes-through-the-tick); shipment evidence is in [D10](../../DESIGN.md#d10--how-you-talk-to-mahler).

- **What changed** (a hidden view; neither layout's Needs you shows it, and Built is
  the visible shipment history) shows recent shipments with their evidence,
  links and optional **This is broken** capture. It is history, not an owner inbox:
  no pending-verdict count, pass control or backlog reminder. D10's 2026-10-06
  decision (277 pending changes versus 5 historical passes) retires manual verdicts.
  Automated evidence or a 14-day quiet period completes work; adverse evidence
  inside that window reopens an early automated completion. Reports file linked
  p1 fix work, while shipment and historical verdict storage remain intact.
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

### Hold reasons and dependencies (D29)

The original D29 design below describes a desktop Backlog List/Graph toggle. The current renderer instead shows the dependency SVG on project Overview in both layouts; the global Backlog is the scheduler queue. The original decision remains in [D29](../../DESIGN.md#d29--console-hold-reason-rows-link-to-their-items-a-dependencies-graph-for-the-big-picture).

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
