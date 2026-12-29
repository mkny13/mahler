# Documentation accuracy audit (mahler#2544, part 3 of 3: #2547)

Date: 2026-12-29. Compared [ARCHITECTURE.md](../../ARCHITECTURE.md),
[ROADMAP.md](../../ROADMAP.md) ("Current state" and "Still open" only) and six operator
guides with the code, `git show` of each merged PR and `bin/mahler <command> --help`.
This is a repository-only check: it attests to no live machine configuration.

"Accurate" means no change was needed. "Corrected" names what changed.

## Merged pull requests

| PR | Claim checked | Source | Result |
|----|---------------|--------|--------|
| #2342 | How detached services and agent runs are launched for macOS permissions | `launcher/mahler-spawn.c`, `launcher/install.sh`, `mahler/runner.py` (`under_launcher`) | Corrected: named launchers added to ARCHITECTURE (components, run flow) and the API-credits guide |
| #2384 | Slow-tick alert rules | `mahler/ledger.py` (`record_tick_health`), `mahler/tick_health.py` | ARCHITECTURE accurate; corrected: sustained-slowdown alert added to ROADMAP |
| #2401 | STATUS lines containing angle brackets | `mahler/platforms.py` (`status_line`) | Accurate: no document claims they are dropped |
| #2405 | Heartbeat and lease renewal against expiry and capacity | `mahler/ledger.py` (`heartbeat`, `resume_lease`) | Accurate: the map only says leases expire; DESIGN D6 carries the amendment |
| #2414 | CI-duration check | `mahler/ci_duration.py`, `mahler/gh.py` (`workflow_runs_since`) | Accurate: the map only says CI duration is monitored |
| #2420 | Conductor files a run's issue drafts | `mahler/issue_drafts.py` | ARCHITECTURE accurate; corrected: added to ROADMAP |
| #2424 | Issue closed as not planned or duplicate releases no dependents | `mahler/ledger.py` (`UNBUILT_CLOSES`), `mahler/sync.py` | ARCHITECTURE and the commands guide accurate; corrected: added to ROADMAP |
| #2425 | Closed issues and cross-repository blockers are noticed | `mahler/gh.py` | Accurate |
| #2426 | Queued console writes are sent outside the ledger transaction | `mahler/console/outbox.py` | Trello guide accurate; corrected: `sending` and interrupted sends added to ARCHITECTURE |
| #2470 | Sorts take no project build slot | `mahler/tick.py` (`_check_eligible`) | Accurate (the map already said so; the code now matches) |
| #2472 | One follow-up issue for post-merge agent steps | `mahler/issue_drafts.py` (`follow_up`), `mahler/post_merge.py`, `mahler/handoff.py` | ARCHITECTURE accurate; corrected: ROADMAP, Trello guide and the post-merge loop guard |
| #2475 | Runs may not be required to file issues | `mahler/sync.py` (`issue_filing_demands`), `recipes/sort.md`, `recipes/plan-check.md` | Corrected: admission rule added to ARCHITECTURE run flow |
| #2477 | API credits have no expiry burst; the allowance is a firm cap | `mahler/api_credits.py`, DESIGN D41 | Corrected: ROADMAP's "confirmed-credit" wording and the guide's confirmed-grant claims (synthesized grants also spend) |
| #2489 | `mahler ship` needs evidence for parent verification | `mahler/cli.py` (`cmd_ship`) | `docs/by-hand.md` accurate; corrected: added to ARCHITECTURE shipping flow |
| #2501 | Native blocked-by links are declared dependencies; dry runs change no close state | `mahler/ci_blockers.py`, `mahler/sync.py` | Corrected: commands guide says which dependencies `/mahler go` keeps |
| #2506 | Commands on issues with more than 100 comments | `mahler/sync.py`, `mahler/gh.py` (`LIST_COMMENT_CAP`) | Accurate |
| #2507 | A `BLOCKED` reason with a stated time wakes then | `mahler/finalize.py` (`_stated_time`), `mahler/waits.py` | Corrected: added to ARCHITECTURE and ROADMAP |
| #2515 | Parent issue cache projection and delta writes | `mahler/gh.py` | Accurate: covered by the map's "flags and caches" |

## Operator guides

| Guide | Claim checked | Source | Result |
|-------|---------------|--------|--------|
| [commands.md](../commands.md) | Comment commands, `config check`, `board`, `review-adjudicate`, `scorecard` | `mahler/gh.py` (`COMMAND_RE`), `mahler/sync.py`, `mahler/cli.py`, `--help` | Corrected: declared-dependency wording; the rest accurate |
| [burst-safely.md](../burst-safely.md) | Host cap, self-parallel permission, override keys and expiry | `mahler/config.py` (`apply_burst_override`, `apply_host_envelope`) | Corrected: an active override also permits self-parallel; past-dated example replaced; the two expiry fields' different timezone defaults named |
| [post-merge-validation.md](../post-merge-validation.md) | Contract fields and defaults, detectors, commands | `mahler/config.py`, `mahler/post_merge.py`, `mahler/cli.py` | Corrected: machine path replaced, nonexistent `post-merge resume` command, loop guard; dated table labelled, evidence unchanged |
| [build-caches.md](../build-caches.md) | Worktree cleanup and per-run CLI state | `mahler/runner.py` | Corrected: external-drive paths labelled as this installation's setup |
| [trello-handoff.md](../trello-handoff.md) | Board setup, polling, card rules, `board` commands | `mahler/board.py`, `mahler/handoff.py`, `mahler/trello_poll.py`, `mahler/config.py` (`trello_policy`) | Corrected: board URL and hosts labelled as installation-specific; follow-up link added |
| [team-api-credits.md](../team-api-credits.md) | Grants, gateway, discussion prerequisites | `mahler/api_credits.py` (`current_grant`), `mahler/discuss_credits.py` | Corrected: grants may be synthesized; gateway launcher noted |

## Design record and history

[DESIGN.md](../../DESIGN.md) was not edited. No decision covering these pull requests was
found to read as shipped when it is not, or the reverse, so no issue draft was written.
This was not a full review of the design record.

ROADMAP's historical phase records were left unchanged. Its Phase 8 bullet still lists an
end-to-end API-credits trial as remaining, while the dated evidence in
[team-api-credits.md](../team-api-credits.md) records it as passed on 2026-10-11; read the
phase bullet as history.
