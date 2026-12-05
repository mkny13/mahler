# Handoff board setup (mahler#1874, #1879)

Mahler keeps one card per root ask on a private Trello board. It is optional: with no
`[trello]` table, nothing happens.

## 1. Create the board

Create a **private** board named `Handoff` with exactly these lists, in this order:
`In flight`, `Stuck`, `Your move`, `Done`. List names must match exactly; Mahler
refuses to run against a board whose configured lists differ.

## 2. Get the IDs, key and token

- Board ID and list IDs: open the board, append `.json` to its URL, and read `id` plus each
  list's `id` under `lists`. Or call `GET /1/boards/<board>/lists`.
- API key and token: create a Trello Power-Up at trello.com/power-ups/admin, copy its API
  key, and generate a token with read/write scope.

## 3. Install in `~/.mahler/config.toml`

Fields of `[trello]` (all required): `board_id`, `key`, `token`, and the table
`[trello.lists]` with `"In flight"`, `"Stuck"`, `"Your move"`, `"Done"` (each a list ID).
See `config.example.toml` for the shape; it holds placeholders only.

Cautions: put real values only in the private `~/.mahler/config.toml`, keep it
`chmod 600`, never commit it, and never paste the key or token into issues, logs or chat.
Mahler redacts them from its own output; treat anything else as exposed. If a token leaks,
revoke it in Trello and issue a new one.

## 4. Monthly Done clearing

On the first tick seen in each local calendar month (including when the daemon was offline
on day one), Mahler archives every card in the configured `Done` list. Archived cards stay
searchable in Trello. This is the **only** operation that touches cards Mahler did not
create. The month is recorded only after the list enumerates empty, so a failure retries
on the next tick. Dry runs change nothing.

## 5. Rule for external Claude sessions

Mahler recognises its own cards by the `Mahler issue: <url>` line in the description and
never edits other cards. Add this to the applicable CLAUDE.md files:

```
## Handoff board
The private Trello board "Handoff" (lists: In flight, Stuck, Your move, Done) has one card
per thing Mike asked for. Add or move your own card through the Trello connector. Never
touch cards that contain a "Mahler issue:" link, and never write that phrase in a card
description. Done is cleared monthly.
```
