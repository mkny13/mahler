"""`mahler board`: session-owned cards on the Builds board (mahler#1987).

Session cards live outside the ledger, so the handoff reconciler (which only reads cards
mapped in the ledger) never moves or edits them; only the monthly Done archive touches them.
Arguments are plain data: nothing here ever goes through a shell.
"""
import re
import sys

from . import config, handoff, notify, redact, trello

SESSION_MARK = "Mahler session card"
LISTS = {"in-flight": "In flight", "stuck": "Stuck", "your-move": "Your move", "done": "Done"}
NOTE_PREFIX = "Needs you: "


class BoardError(Exception):
    """One-line, credential-free message for the operator."""


def _line(text):
    return handoff._one_line(str(text))


def make_client(cfg):
    try:
        policy = config.trello_policy(cfg)
    except ValueError as err:
        raise BoardError(f"[trello] config is invalid: {_line(err)}")
    if policy is None:
        raise BoardError("[trello] is not configured in ~/.mahler/config.toml")
    return trello.Client(policy)


def _desc(repo, link, note=None):
    lines = [SESSION_MARK, f"Repo: {repo}"]
    if link:
        lines.append(f"Link: {link}")
    if note:
        lines.append(NOTE_PREFIX + note)
    return "\n".join(lines)


def _is_session(card):
    return SESSION_MARK in (card.get("desc") or "").splitlines()


def add(client, title, source, repo, link=None):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo or ""):
        raise BoardError("--repo must look like owner/name")
    title = _line(title)
    if not title:
        raise BoardError("title is empty")
    client.label_id(source)                      # fail before creating a card without its label
    card = client.create_card("In flight", title, _desc(repo, link))
    client.add_label(card["id"], source)
    return card["id"]


def move(cfg, client, card_id, target, note=None, steps=(), force=False, led=None):
    list_name = LISTS[target]
    if force and list_name != "Done":
        raise BoardError("--force only applies when moving to done")
    if steps and list_name != "Your move":
        raise BoardError("--steps only applies when moving to your-move")
    if note and list_name != "Stuck":
        raise BoardError("--note only applies when moving to stuck")
    try:
        card = client.get_card(card_id)
    except ValueError:
        raise BoardError("invalid card id")
    if not _is_session(card):
        if force:
            return _force_done(client, card, led)
        raise BoardError("not a session card: refusing to move a card Mahler or someone else owns")
    if card.get("closed"):
        raise BoardError("card is archived")
    current = {v: k for k, v in client.lists.items()}.get(card.get("idList"))
    desc = card.get("desc") or ""
    if note:
        kept = [l for l in desc.splitlines() if not l.startswith(NOTE_PREFIX)]
        client.update_card(card_id, desc="\n".join([*kept, NOTE_PREFIX + _line(note)]))
    if list_name != current:
        client.move_card(card_id, list_name)
        if list_name in handoff.PING_LISTS:
            _ping(cfg, card, list_name, note)
    if steps:
        handoff._sync_checklist(client, card_id, [_line(s) for s in steps])


def _force_done(client, card, led):
    """Close a Mahler-owned card whose issue finished with nothing required left (mahler#2065)."""
    if led is None:
        raise BoardError("--force needs the ledger")
    if card.get("closed"):
        raise BoardError("card is archived")
    row = led.q1("SELECT project,root_issue FROM trello_cards WHERE card_id=?", (card["id"],))
    if row is None:
        raise BoardError("--force only closes cards Mahler maps to an issue")
    project, n = row["project"], row["root_issue"]
    root = led.item(project, n)
    if root is None or root["state"] not in handoff.FINISHED:
        raise BoardError(f"{project}#{n} is not finished: refusing to close its card")
    items = led.items(project)
    settled = handoff._settled(handoff._load(led, project, n))
    required = handoff.combined_steps(root, handoff._descendants(items, n), settled)
    checklists = client.get_checklists(card["id"])
    if required and not handoff._steps_all_checked(client, card["id"], required, checklists,
                                                   settled):
        raise BoardError(f"{project}#{n} still has required owner steps: tick them on the card first")
    current = {v: k for k, v in client.lists.items()}.get(card.get("idList"))
    if current != "Done":
        handoff._sync_checklist(client, card["id"], required, checklists)
        rec = handoff._load(led, project, n)
        rec.update(list=current, expect="Done")
        handoff._save(led, project, n, rec)
        client.move_card(card["id"], "Done")
        rec.update(list="Done")
        rec.pop("expect", None)
        rec.pop("pin", None)
        handoff._save(led, project, n, rec)


def _ping(cfg, card, list_name, note):
    name = _line(card.get("name") or "")
    if list_name == "Stuck":
        notify.send(cfg, f"Stuck — {name}", _line(note or name), priority="high", tags="warning")
    else:
        notify.send(cfg, f"Your move — {name}", name, priority="high", tags="bell")


def find(client, text):
    needle = (text or "").strip().lower()
    if not needle:
        raise BoardError("search text is empty")
    names = {v: k for k, v in client.lists.items()}
    out = []
    for card in client.board_cards():
        if needle in f"{card.get('name') or ''}\n{card.get('desc') or ''}".lower():
            where = "archived" if card.get("closed") else names.get(card.get("idList"), "?")
            out.append(f"{card['id']}\t{where}\t{_line(card.get('name') or '')}")
    return out


def run(a, cfg, client=None, led=None):
    """CLI entry; returns an exit code and never prints credentials."""
    try:
        client = client or make_client(cfg)
        client.resolve()
        if a.board_cmd == "add":
            print(add(client, a.title, a.source, a.repo, a.link))
        elif a.board_cmd == "move":
            move(cfg, client, a.card_id, a.list, a.note, a.steps or (),
                 force=getattr(a, "force", False), led=led)
        else:
            for row in find(client, a.text):
                print(row)
        return 0
    except (BoardError, trello.TrelloError, ValueError) as err:
        print(f"mahler board: {redact.redact(str(err))[:300]}", file=sys.stderr)
        return 1
