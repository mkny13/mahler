# Fresh-eyes audit: operator console (mahler#2310, part of #2304)

Audited: `mahler/console/*` (all ten files) and `mahler/console_walkthrough.py`, plus the `serve.py` call sites they depend on. Judged against D10, D27 and D29. Reproductions were throwaway scripts run from `/tmp/aud` with `Ledger(':memory:')` or temp dirs, and none are committed.

## Summary

The console is built the right way. Reads come from one state snapshot, writes sit behind an explicit `ACTIONS` registry, and `tests/test_console_boundary.py` enforces the D27 split between ledger-only and queued actions. I found no action that bypasses the tick in a way D27 forbids. I found six reproduced defects: a non-object line in a run log breaks the whole Running view, the outbox holds the SQLite write lock across GitHub calls, several actions accept unvalidated input, and a shared capability pool can hide the silent-run permission banner. There is also one reasoned defect in the live-text validator, one production-imports-tests design problem, and about 15 dead CSS selectors; every audited file, including all 3,630 lines of `state.py` and 2,673 lines of `page.py`, was read end to end.

## Coverage

| Item | Result |
|---|---|
| `console/__init__.py` | read, no significant problem |
| `console/actions.py` | read: console-2, console-3, console-4 |
| `console/live_text.py` | read: console-5 |
| `console/logtail.py` | read: console-1, console-8 |
| `console/outbox.py` | read: console-6 |
| `console/page.py` | read end to end: console-D1 (dead CSS); otherwise no significant problem |
| `console/revert.py` | read, no significant problem (idempotent via KV key and marker, conflict path handled) |
| `console/state.py` | read end to end: console-1 (caller side), console-10 |
| `console/console.css` | cross-checked against producers: console-D1 |
| `console/console.js` | function and fetch-endpoint check: no unused function, every `/api/*` endpoint has a handler; no significant problem |
| `console_walkthrough.py` | read: console-7 |
| D10 | no significant problem: failure reports only, no verdict queue (also covered by `2289-operator-intake.md`) |
| D27 | console-6 (queue plus lock), console-2 (unvalidated writes); boundary test holds |
| D29 | no significant problem: `_d_*` and `_p_*` dispatch matches `VIEWS` and `TABS` apart from `settings`, which is handled separately |

## Correctness

### console-1: one non-object line in a run log breaks the Running view (reproduced)
- Evidence: `mahler/console/logtail.py:100-108` parses JSON inside a try, then calls `_extract_time(obj)` outside it; `mahler/console/logtail.py:155` calls `obj.get`. `live_status` wraps the stat work at `mahler/console/logtail.py:201-214`, then calls `tail` outside the try at `mahler/console/logtail.py:216`. The callers are `state.py:939` (`_runs`, once per running run, per render) and `serve.py:193-194`.
- Failing input: a run log whose last 200 lines contain valid JSON that is not an object (`42`, `null`, `[1,2]`).
- Wrong result: `TypeError` or `AttributeError` escapes. `/api/run/<id>/log` returns 500, and the console state build for every view fails while that run is active.
- Reproduction (`python3 /tmp/aud/r4.py`):
  ```
  '42\n' -> raises TypeError argument of type 'int' is not a container or iterable
  '[1,2]\n' -> raises AttributeError 'list' object has no attribute 'get'
  'null\n' -> raises TypeError argument of type 'NoneType' is not a container or iterable
  live_status raises TypeError argument of type 'int' is not a container or iterable
  ```
- Prior-coverage check: not in `1670-operator-maintenance.md`, `2289-operator-intake.md`, the security audits, or the log of `logtail.py`. Introduced by #311 and never audited.

### console-2: `capture` stores an unvalidated `attachment` that is later put into the GitHub issue body (reproduced)
- Evidence: `mahler/console/actions.py:331-332` (`capture`) copies `body["attachment"]` into the payload without a check. `mahler/console/outbox.py:39-47` (`format_attachment`) interpolates it into a Markdown link and a path. The upload route requires `^[0-9a-f]{32}\.(png|jpe?g|gif|webp|heic)$` (`mahler/serve.py:209-215`, `/attachments/`), but capture never applies it. `uat_fail` has the same gap at `mahler/console/actions.py:584-585`.
- Failing input: `attachment = "../../.ssh/id_rsa) [click](http://evil.example"`.
- Wrong result (`python3 /tmp/aud/r1.py`): the payload is queued as given and renders as `Attachment: [../../.ssh/id_rsa) [click](http://evil.example](https://m.ts.net/attachments/../../.ssh/id_rsa) ...`. This is injected link text in a GitHub issue that agents read. Only the owner's tailnet can call this, so the severity is low.
- Prior-coverage check: the 2244 security audit covers execution, not this write path.

### console-3: `digest_seen` accepts any future event id (reproduced)
- Evidence: `mahler/console/actions.py:143-152` (`digest_seen`) checks the integer type and `upto >= 0`, then stores the cursor without an upper bound. `brief_seen` validates that the event exists at `mahler/console/actions.py:282-287`.
- Failing input: `{"upto": 1000000000000}`.
- Wrong result: `console_seen_event` becomes 1e12, so the "N new" chip stays cleared for every future event. Reproduced: `SEEN_KEY 1000000000000`.
- Prior-coverage check: `2289-operator-intake.md` marked `digest_seen` as kept for having a caller, and did not check its input.

### console-4: `cut_release` returns a 500 on a mixed-type `item_numbers`, and passes `notes` through unvalidated (reproduced)
- Evidence: `mahler/console/actions.py:695-701` (`cut_release`), where `sorted(previewed_items)` runs on unvalidated list elements. `notes` is stored as given (`body.get("notes")`) at `mahler/console/actions.py:724`.
- Failing input: `item_numbers = ["x", 5]` gives `TypeError '<' not supported between instances of 'int' and 'str'`, which `serve.do_POST` turns into HTTP 500 "the action failed". `notes = {"a":[1]}` is queued and stored in the payload, so the publish handler later fails or posts a non-string.
- Prior-coverage check: `1670-operator-maintenance.md` D31 row says conformant and read only the happy path.

### console-5: the live-text validator rejects the item references the facts contain (reasoned from reading, validator behaviour confirmed)
- Evidence: `mahler/console/live_text.py:119-120` (`valid_text`) rejects any text containing `#` (and `[]{}|<>` and backticks). The facts it prompts with carry `ref` values like `mahler#2310` (`_needs_facts` at `mahler/console/live_text.py:152-154`, `collect` at `mahler/console/live_text.py:160-161`). The prompt at `mahler/console/live_text.py:198-200` uses `INSTRUCTIONS` (`mahler/console/live_text.py:37`) and never says to avoid refs.
- Confirmed: `valid_text('Mahler is building mahler#2310 on claude.')` returns `None`; a sentence without a ref passes.
- Wrong result: a faithful sentence naming an item is discarded after a paid gateway call. `_mark_failed` then suppresses that hash for 6 hours (`FAIL_BACKOFF_SECONDS`), so the template shows. The fix is an instruction not to name issue numbers, or to strip them from facts, not loosening the validator.
- Prior-coverage check: #2115 capped calls and added backoff but did not address why valid output fails.

### console-6: the outbox holds the SQLite write lock across GitHub calls (reproduced)
- Evidence: `mahler/console/outbox.py:303-312` (`drain`) wraps `handler(...)` in `ctx.led._tx()`. Handlers call `gh.create_issue` (`mahler/console/outbox.py:65`), `comment` (`mahler/console/outbox.py:82`), `close_issue` (`mahler/console/outbox.py:111`) and git through `revert` (`mahler/console/outbox.py:131-135`). The connection uses `busy_timeout=10000` (`ledger.py:546-552`).
- Failing state: a slow `gh` call, such as a retry or network stall, on any queued action.
- Wrong result: every other writer fails with `database is locked` after 10 s: console POSTs (pause, answer, Undo), the Trello poller, `mahler` CLI. A second connection while a handler ran gave `second writer BLOCKED during handler (simulated gh call): database is locked`. Reproduced with `python3 /tmp/aud/r3.py`. The same transaction also means a crash after the GitHub side effect but before `finish_action` rolls the row back to pending. `capture`, `answer` and `cut_release` then run again and duplicate the issue or comment (`uat_fail` and `atlas_issue` have markers; these three do not).
- Prior-coverage check: `1670-operator-maintenance.md:61` described the transaction as the intended fence and did not examine its duration. The tick-freeze RCA concerns a different lock.

### console-10: shared capability aliases can hide the silent-run permission banner (reproduced)
- Evidence: `mahler/console/state.py:620-638` collapses aliases such as `work-codex-gpt1-low` and `work-codex-gpt1-medium` to the display name `work-codex-gpt1`, and `_quota` replaces the row's platform name with that display name at `mahler/console/state.py:765-772`. `_silent_runs` then queries `runs.platform` using the display name at `mahler/console/state.py:2307-2315`, although run rows retain the actual alias.
- Failing state: a shared pool is on the `hold` state after a `work-codex-gpt1-low` run stopped with `stop_reason='silent'`.
- Wrong result: `_silent_runs` returns no row, so `_banners` omits the `RUN SAT SILENT` warning and its instruction to check for a macOS permission dialog. Reproduction (`python3` with `Ledger(':memory:')`, two aliases in `quota_group='codex@work'`, and one ended silent run):
  ```
  quota names: ['work-codex-gpt1']
  members: ['work-codex-gpt1-low', 'work-codex-gpt1-medium']
  silent banner matches: []
  ```
- Prior-coverage check: not in the `1670-*`, `1698-*`, `1809-*` or `2289-*` audits, `docs/security/`, `docs/rca/`, D15, or the `state.py` history; the existing banner test covers only the single-name `kilo` pool.

## Design

### console-D1 (design): `drain` should claim a row, then call out, then record
- Simpler alternative: in a short transaction set `status='sending'` (so Undo's `cancel_action` already fails); call the handler outside any transaction; in a second short transaction call `finish_action`. A row stuck in `sending` after a crash is resolved at the next drain: `failed` with the message "interrupted, check GitHub", or retried for the marker-protected handlers.
- Migration cost: medium. It adds one status value and one recovery rule to `ledger.py` (with tests in `tests/test_ledger.py`), and changes `drain` and the two Undo paths. No handler changes are needed. Keeps the D27 guarantee that Undo cannot report success during a send.

### console-7: production module imports the test suite
- Evidence: `console_walkthrough.py:9` does `from tests.test_serve import make_cfg, make_led`, and it inserts fixture rows with raw SQL.
- Problem: `mahler console-walkthrough` works only where `tests/` sits next to the package. It imports all of `test_serve` (and its imports) at module load. A change to a test helper silently changes the product command.
- Simpler alternative: move the fixture builder to `mahler/console/fixture.py` and have both the walkthrough and `test_serve` import it. Cost: small, one file moved and two imports changed. This is not the "does the walkthrough still earn its place" question that `2289-operator-intake.md:37` and `1670-operator-maintenance.md:75` settled.

### console-8: the run-log endpoint parses the log twice and reloads config each time
- Evidence: `serve.py:193-194` calls `logtail.tail(run)` then `logtail.live_status(run)`, which calls `tail` again with 200 lines. Each `tail` calls `config.load()` (about 10 ms on this machine) only to read one platform `kind`. `_runs` does the same once per running run per render. #2053 removed the same pattern ("10k config merges per build") elsewhere.
- Simpler alternative: pass the already-loaded `cfg` (or the `kind`) into `tail`, and have the log endpoint derive status from the lines it already parsed. Cost: small, signature change plus two callers.

### console-9: `resume_post_merge` runs in the HTTP process and edits tick-owned rows
- Evidence: `actions.py:796` calls `post_merge.resume(scheduler.Ctx(cfg, led, dry_run=False), ...)`, which writes `post_merge_checks` rows. It is listed under `LEDGER_ONLY` in `test_console_boundary.py`.
- Assessment: this matches D27's own rule ("the same writes other processes do outside the tick", as `mahler resume` does via `cli.py:1200`), makes no GitHub call (`_change` only updates the ledger), and `update_post_merge_check` is guarded by `expected_phase`. No defect. Noted so a later change to `_change` cannot add a GitHub call there without the boundary test failing.

## What to delete

| Candidate | Search | Result |
|---|---|---|
| CSS selectors `.cap-group`, `.capline`, `.dg`, `.dhead-overview`, `.drun`, `.prun`, `.runhead`, `.spark`, `.sproj`, `.sq`, `.sq-row`, `.tabv-now`, `.project-overview`, `.project-overview-links` (about 28 CSS lines) | For each, `grep -rwn --include='*.py' --include='*.js' <name> mahler` excluding `console.css` | 0 producers in `page.py`, `state.py`, `console.js`, `live_text.py` or `serve.py`; no f-string builds them (the dynamic prefixes `vt-`, `ph-`, `fd-`, `f-`, `tag-`, `t-`, `edge-` were checked and kept) |
| Python functions in `console/*.py` | `grep -rw <fn>` over `mahler bin scripts recipes` | None unreferenced except the `_d_*`/`_p_*` view functions that `page.py` selects through `globals()`; those are live |
| JS functions | defined-but-referenced-once scan of `console.js` | none |
| Actions in `ACTIONS` | grep of `console.js` and `page.py`/`state.py` for each name | all have a caller (`resume_post_merge` is reached through the banner `act` at `state.py:2377`; `save_settings` through `/api/settings`) |
| Hidden views `capture` and `test` | `page.py:26` | kept: D27 records "What changed" as a hidden view; not dead by the rule, so not proposed |

## Issue drafts

### Draft 1: Make the run-log parser tolerate non-object JSON lines (console-1, console-8)
- Title: Console: a non-object JSON line in a run log breaks the Running view
- Suggested: `type:bug`, `size:s`
- Body: `logtail._parse_line` assumes each JSON line is an object. A line like `42`, `null` or `[1,2]` raises out of `tail` and `live_status`, which `state._runs` calls unguarded and `/api/run/<id>/log` calls directly. Fix: treat any non-dict result of `json.loads` as a plain line, and guard `live_status` so an exception returns `{"text": "running", "tone": "mut"}`. While there, pass the loaded `cfg` (or `kind`) into `tail` and compute status from the lines `serve.py:193-194` already parsed, so the endpoint reads the file and config once.
- Acceptance: a test writes `42`, `null` and `[1,2]` as the last log lines and asserts `live_status` and `tail` return normally; a build of console state with such a log succeeds; the log endpoint calls `config.load` at most once.
- Prior-coverage check: no earlier audit, commit or D15 entry covers this.

### Draft 2: Don't hold the ledger write lock while the outbox talks to GitHub (console-6, console-D1)
- Title: Outbox drain holds the SQLite write lock across GitHub calls
- Suggested: `type:bug`, `size:m`
- Body: `outbox.drain` runs each handler inside `led._tx()`, so a slow `gh` call blocks every other writer until the 10 s busy timeout, and a crash after the side effect re-runs unmarked handlers (`capture`, `answer`, `cut_release`) and duplicates the issue or comment. Fix: claim the row as `sending` in a short transaction (Undo then refuses), run the handler outside any transaction, record the result in a second short transaction. Resolve a row left in `sending` by a crash as `failed` with a "check GitHub" message. Add a marker to `capture` and `answer`, or accept the failed row.
- Acceptance: a test with a handler that waits proves a second connection can `BEGIN IMMEDIATE` meanwhile; Undo during a send reports "already sent"; a simulated crash leaves a `sending` row that the next drain marks failed. Extend `tests/test_ledger.py` for the new status.
- Prior-coverage check: `1670-operator-maintenance.md:61` accepted the transaction without measuring its duration; no D15 entry covers it.

### Draft 3: Validate console inputs that reach GitHub or the ledger (console-2, console-3, console-4, console-5)
- Title: Console actions: validate `attachment`, `digest_seen`, `cut_release` lists and live-text refs
- Suggested: `type:bug`, `size:s`
- Body: (a) `capture` and `uat_fail` must accept `attachment` only if it matches `^[0-9a-f]{32}\.(png|jpe?g|gif|webp|heic)$`. (b) `digest_seen` must reject an `upto` greater than the newest event id. (c) `cut_release` must require `item_numbers` to be a list of ints and `notes` to be a string of at most a fixed length. (d) The live-text prompt must say "do not write issue numbers or `#`", and `collect` must not pass `ref` into the prompt facts; `valid_text` stays as it is.
- Acceptance: tests for each: a bad `attachment` gets an `ActionError`; a future `upto` is refused; `["x",5]` gives a 400, not a 500; a prompt built for a need contains no `#`.
- Prior-coverage check: none of these is in an earlier audit.

### Draft 4: Housekeeping (console-7, dead CSS)
- Title: Console: remove production import of `tests`, and 14 dead CSS selectors
- Suggested: `type:chore`, `size:s`
- Body: move the walkthrough fixture seeding from `tests/test_serve.py` helpers into `mahler/console/fixture.py` and import it from both; delete the CSS selectors listed under "What to delete".
- Acceptance: `grep -n "from tests" mahler` finds nothing; `tests/test_console_walkthrough.py` passes; every deleted selector has no match in `page.py`, `state.py` or `console.js`.
- Prior-coverage check: `2289-operator-intake.md:37` kept the command itself; nothing covers the import or the CSS.

### Draft 5: Preserve real platform aliases when finding silent runs (console-10)
- Title: Console: shared capability pools hide the silent-run permission banner
- Suggested: `type:bug`, `size:s`
- Body: `_quota` replaces a shared pool's real platform alias with a display-only name such as `work-codex-gpt1`. `_silent_runs` uses that display name in `WHERE platform=?`, so an ended `work-codex-gpt1-low` run with `stop_reason='silent'` is not found and the operator never sees the permission-dialog warning. Keep the pool's display name for rendering, but search silent runs across its `members` and return the actual matched platform (deduplicating a shared pool to its newest silent run).
- Acceptance: a console test creates a held pool with at least two suffixed aliases and a silent run on a non-display alias, then asserts that `_banners` contains one `RUN SAT SILENT` warning naming the actual alias and the permission-dialog guidance; the existing single-platform banner test still passes.
- Prior-coverage check: no earlier audit, commit or D15 entry covers display-name lookup against `runs.platform`; the current test covers only `kilo`, whose display and stored names are identical.

## Owner recommendations

None. Every finding is a code-level fix that changes nothing the owner sees, costs nothing, and reverses no recorded decision.
