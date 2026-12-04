# Splitting ship.py

`mahler/ship.py` was 4,100 lines and 119 functions, the largest and most-changed file in
the conductor. We are splitting it into single-purpose modules so a builder, often a
small-context free model, reads less unrelated code for each edit.

**This work runs by hand in interactive Opus sessions, one stage per issue and PR, never as
a Mahler build.** ship.py decides what merges, so a slip here can merge something it
shouldn't. File each stage's issue only when you start it, and claim it at once, so the
backlog never holds an unclaimed stage for a builder to pick up.

## Rules for every stage

1. **Move code only.** Make no logic changes, renames or cleanups in a stage PR, so a
   reviewer can check the diff by moving text around. File anything you notice as its own
   issue.
2. **ship.py re-exports every moved name** (`from .new_module import (...)  # noqa: F401`).
   Callers and `ship.X` references keep working unchanged.
3. **Moved code calls back into ship through `_ship().name(...)`**, a function-level
   `from . import ship`. That avoids an import cycle. It also keeps the tests'
   `patch.object(ship, "name", ...)` working: tests replace functions on the `ship`
   module, and a moved function that called `name` directly would silently skip the
   replacement. Before moving a section, list which ship names the tests patch
   (`grep -rhoE 'patch\.object\(ship, .[a-z_]+' tests | sort | uniq -c`). Make sure moved
   code reaches every one of them through `_ship()`. `start` is the big one (~78 patches).
4. **Constants used on both sides** move to the new module and are re-exported.
5. Run all five verify commands from CLAUDE.md, then finish with `mahler ship`.

## Stages

| # | Section (function range in ship.py) | New home | Status |
|---|---|---|---|
| 1 | Dependency and bot PRs: `_VERSION` … `_close_superseded_bot_prs` | `dependency_prs.py` | done (mahler#1902) |
| 2 | CI-blocker detection: `unstick`, `_pr_fails_check` … `detect_ci_blocker` | `ci_blocker_detect.py` | done (mahler#1905) |
| 3 | Dependency-vetting gate: `_unpack_vet_gate` … `_hold_dependency_vetting` | `vet_gate.py` | done (mahler#1911) |
| 4 | Red CI and reruns: `_apply_run_pr_body` … `_rerun_pr_body_failure`, `_stale_red_behind_base` … `_post_fix_push_comment` | `ci_failures.py` | done (mahler#1924) |
| 5a | Review gate, design follow-ups, review routing, review runs, capacity waits and stall pings: `_review_required` … `_fix_wait` | `review_gate.py` | done (mahler#1936) |
| 5b | Findings, repeat and convergence checks, review exhaustion, review-triggered fixes: `_finding_files` … `_review_triggered_fix` (~580 lines, incl. ship.py's remaining `_kv_json_list` copy) | `review_fix.py` | mahler#1939 |
| 6 | Optional, last: `_open_pr`, `_shipped` and the post-merge recorders | decide then | — |

The watch-and-merge core stays in ship.py: `ship`, `_ship_project`, `_ship_item`,
`_watch_pr`, `_merge_queued`, `_ci_pending`, `_closed_pr`, the rebuild helpers and
`_unowned_prs`. It is the part we most want readable in one place, and the riskiest to
move.

Stages 2–4 are independent of each other. Stage 5 is the largest: move it in two PRs if
the diff gets hard to read.

## Noticed, not fixed (file separately)

- `_kv_json_list` was defined twice in ship.py (once near `_pr_authors`, once near
  `_accumulated_findings`), with equivalent bodies. Stage 5a moved the first copy to
  `review_gate.py` verbatim. Stage 5b (mahler#1939) dropped ship's second copy: the
  bodies differed only in a local variable name (`val` vs `v`). `review_fix.py` imports
  the `review_gate.py` copy, and ship.py re-exports it for `ship._kv_json_list` callers.
