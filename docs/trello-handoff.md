# Builds board setup (mahler#1874, #1879)

Mahler keeps one card per root ask on a private Trello board. It is optional: with no
`[trello]` table, nothing happens.

## 1. Create the board

Create a **private** board named `Builds` (this installation's own is
https://trello.com/b/8duQzPiI/builds) with exactly these lists, in this order:
`In flight`, `Stuck`, `Your move`, `Done`. List names must match exactly; Mahler
refuses to run against a board whose configured lists differ.

## 2. Get the IDs, key and token

- Board URL (preferred): use the board's URL, `https://trello.com/b/<id>/<slug>`.
  Mahler looks up the board ID and the four lists by exact name, and refuses to run if a
  list is missing, closed or duplicated. Nothing else to copy.
- Explicit IDs (alternative): open the board, append `.json` to its URL, and read `id` plus
  each list's `id` under `lists`. Or call `GET /1/boards/<board>/lists`.
- API key and token: create a Trello Power-Up at trello.com/power-ups/admin, copy its API
  key, and generate a token with read/write scope.

## 3. Install in `~/.mahler/config.toml`

Fields of `[trello]`: `key`, `token`, and either `board = "<URL>"` (Mahler resolves the
lists by name) or `board_id` plus the table `[trello.lists]` with `"In flight"`, `"Stuck"`,
`"Your move"`, `"Done"` (each a list ID). Give `board` or `board_id`, never both.
See `config.example.toml` for the shape; it holds placeholders only.

Cautions: put real values only in the private `~/.mahler/config.toml`, keep it
`chmod 600`, never commit it, and never paste the key or token into issues, logs or chat.
Mahler redacts them from its own output; treat anything else as exposed. If a token leaks,
revoke it in Trello and issue a new one.

## Outbound intake (option A)

Option A uses outbound HTTPS polling only: no listeners, webhooks, registration or
Tailscale Funnel. No model or agent is used. A separate one-shot launchd job runs at
load and approximately every 15 seconds; the ordinary tick provides a fallback at most
once per ten minutes. Standalone and fallback polls share `trello-poll.lock` but not
the tick lock, so a busy tick does not prevent a standalone poll. If the tick is
sending queued console writes at that moment, the answers wait for the next drain (D27).

After this change is merged, re-run `launcher/install.sh` on the mini and enable the
separate job with `launchctl bootstrap gui/$(id -u) "$HOME/Library/LaunchAgents/local.mahler.trello-poll.plist"`.

The installer preserves an existing private config. For an already loaded poll job,
first run `launchctl bootout gui/$(id -u)/local.mahler.trello-poll`, then bootstrap it
again. Logs are `~/.mahler/logs/trello-poll.out.log` and `trello-poll.err.log`.

The first cycle records the newest action as a baseline, without replaying board
history. Later cycles stage up to ten pages of 1000 actions, oldest first for routing;
an overflowing tenth page or any failed fetch leaves the cursor unchanged and logs a
safe error. Repeated actions are deduplicated. If the backlog exceeds the limit, operator
intervention is needed; retries alone cannot consume that interval.

To prevent loops, Mahler matches its recorded writes to board actions within a
five-minute self-write window and does not route matched actions. A backward move of a
mapped card raises needs-you. Comment-as-answer posts a nonempty comment of at most
4000 characters on a mapped `needs_you` or `failed` item as its GitHub answer, through
the existing outbox; other actions are recorded but do not start an agent.

## 4. Monthly Done clearing

On the first tick seen in each local calendar month (including when the daemon was offline
on day one), Mahler archives every card in the configured `Done` list. Archived cards stay
searchable in Trello. This is the **only** operation that touches cards Mahler did not
create. The month is recorded only after the list enumerates empty, so a failure retries
on the next tick. Dry runs change nothing.

## 5. Rule for external Claude sessions

Mahler recognises its own cards by the `Mahler issue: <url>` line in the description and
never edits other cards. Interactive sessions manage their own card with `mahler board`,
run on the daemon host (over `ssh` when the session is elsewhere), never through a
Trello connector. The "mini", the work laptop, the board URL and the source labels below are
this installation's own setup.

Lists and labels are looked up by name on the board (`--source` picks the label, e.g.
`Session · mini`). Session cards carry a `Mahler session card` line; the reconciler never
reads or edits them, and `move` refuses cards without that line. Entering `stuck` or
`your-move` sends one ntfy ping. `move <id> done --force` closes a Mahler-owned card once
its issue has finished and no required step is left unticked.

Mahler's own cards: a builder step tagged `(optional)` is a check of something already
shipped. An untagged step counts as optional too when every part of it is only looking or
checking: it starts with a check verb, or is an Open, Play, Rerun-the-tests or Repeat step that
says what to confirm, with or without a leading "On the phone, …". A step that mentions a
secret, approval, deploy, decision or similar, or that has any part Mahler doesn't recognise
as looking or checking, is required. Only required
steps put a finished card in Your move; a card with only
optional checks goes to Done with them listed in its description, and a Your move card
moves to Done by itself once every `Your steps` item is ticked (DESIGN D57). From the work laptop run `ssh mac-mini 'mahler board …'`.
If the mini is unreachable, append the card (title, source, repo, target list, steps) to
`~/.claude/active-items-pending.md` under a "Builds board" heading.

A required step that asks for an answer on an issue ("Decide on #104 whether …", "comment on
#16") clears by itself once that issue closes. The card then lists it under "Cleared (no
longer needed)" and goes to Done, without a ping, if nothing else is left.

A builder's post-merge agent steps are never owner steps. After a confirmed merge the
conductor files one follow-up issue for them, and the source card links it as
`Agent follow-up: <url>` (DESIGN D57).

Add the block below to the applicable CLAUDE.md files. It is written for this installation, so
substitute your own board URL.

```
## Builds board
The private Trello board "Builds" (https://trello.com/b/8duQzPiI/builds; lists: In flight,
Stuck, Your move, Done) has one card per thing Mike asked for. Handle your own card with
`mahler board find "<text>"`, `mahler board add "<outcome>" --source ... --repo ...` and
`mahler board move <id> stuck|your-move|done`, over ssh to the mini when you are not on it.
Never use a Trello connector to add, find or move cards: `mahler board` moves also update
Mahler's ledger. On the mini only, a connector may read cards and tick `Your steps` items.
Tick a step only once you have confirmed it is done, and when every step is ticked run
`mahler board move <id> done --force`. Never touch cards that contain a "Mahler issue:"
link, except to tick confirmed steps and close the card that way. Never write that phrase
in a card description. Never archive cards: Mahler clears Done monthly.
```

Commands:

```
mahler board add "<outcome>" --source "Session · work MBP" --repo <owner/name> [--link URL]   # prints the card id
mahler board move <card-id> stuck --note "<what is needed>"
mahler board move <card-id> your-move --steps "step one" --steps "step two"
mahler board move <card-id> done
mahler board find "<text>"      # open and archived cards
```

