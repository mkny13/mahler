"""Mahler's Claude Code hook settings (mahler#2087).

Hooks go in the per-machine, gitignored `.claude/settings.local.json`, never in
the shared `.claude/settings.json`: an untracked copy of the shared file blocks
the janitor's primary fast-forward once a repo commits its own."""

import json
import os
import re
import shlex

from . import runner

MAHLER_SCRIPT_RE = re.compile(
    r"""(^|[/\s"'])\.claude/hooks/(session_start|pre_tool_use|heartbeat)\.py["']?$""")


def _is_mahler_command(cmd):
    return isinstance(cmd, str) and bool(MAHLER_SCRIPT_RE.search(cmd.strip()))


def _is_mahler_group(grp):
    hs = grp.get("hooks") if isinstance(grp, dict) else None
    return bool(hs) and all(isinstance(h, dict) and _is_mahler_command(h.get("command"))
                            for h in hs)


def is_mahler_only_settings(data):
    """True only for a settings dict holding nothing but Mahler's hook entries."""
    if not isinstance(data, dict) or set(data) - {"hooks"}:
        return False
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        return False
    for groups in hooks.values():
        if not isinstance(groups, list):
            return False
        for grp in groups:
            if not isinstance(grp, dict) or not isinstance(grp.get("hooks"), list):
                return False
            if not _is_mahler_group(grp):
                return False
    return True


def merge_hooks_settings(settings_local_path, mahler_hooks):
    """Upsert Mahler's hook groups into settings.local.json, keeping every
    other key and every non-Mahler hook. Idempotent."""
    data = {}
    if os.path.exists(settings_local_path):
        with open(settings_local_path) as f:
            data = json.load(f)
    hooks = data.setdefault("hooks", {})
    for event, groups in mahler_hooks.items():
        kept = [g for g in hooks.get(event, []) if not _is_mahler_group(g)]
        hooks[event] = kept + list(groups)
    os.makedirs(os.path.dirname(settings_local_path), exist_ok=True)
    with open(settings_local_path, "w") as f:
        json.dump(data, f, indent=2)
    return data


def _normalize_commands(data, repo):
    if not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
        return False
    changed = False
    for groups in data["hooks"].values():
        if not isinstance(groups, list):
            continue
        for group in groups:
            entries = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(entries, list):
                continue
            for entry in entries:
                cmd = entry.get("command") if isinstance(entry, dict) else None
                if not _is_mahler_command(cmd):
                    continue
                script = MAHLER_SCRIPT_RE.search(cmd.strip()).group(2) + ".py"
                path = os.path.abspath(os.path.join(repo, ".claude", "hooks", script))
                normalized = f"python3 {shlex.quote(path)}"
                if cmd != normalized:
                    entry["command"] = normalized
                    changed = True
    return changed


def _tracked(repo, path):
    try:
        runner.git(repo, "ls-files", "--error-unmatch", path)
        return True
    except runner.GitError:
        return False


def migrate_project_hooks(repo, base="main", dry_run=False):
    """Move an untracked Mahler-only .claude/settings.json into
    settings.local.json and drop untracked .claude/hooks/* files that collide
    with paths tracked in origin/<base>. Returns a list of action strings."""
    actions = []
    settings = os.path.join(repo, ".claude", "settings.json")
    local = os.path.join(repo, ".claude", "settings.local.json")
    if os.path.isfile(settings) and not _tracked(repo, ".claude/settings.json"):
        try:
            with open(settings) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = None
        if is_mahler_only_settings(data):
            actions.append("moved untracked .claude/settings.json hooks into settings.local.json")
            if _normalize_commands(data, repo):
                actions.append("normalized Mahler hook commands to primary checkout")
            if not dry_run:
                merge_hooks_settings(local, data.get("hooks", {}))
                os.remove(settings)
    if os.path.isfile(local):
        with open(local) as f:
            data = json.load(f)
        if _normalize_commands(data, repo):
            actions.append("normalized Mahler hook commands to primary checkout")
            if not dry_run:
                with open(local, "w") as f:
                    json.dump(data, f, indent=2)
    try:
        untracked = runner.git(repo, "ls-files", "--others", "--exclude-standard",
                               "--", ".claude/hooks/").splitlines()
        upstream = set(runner.git(repo, "ls-tree", "-r", "--name-only",
                                  f"origin/{base}", "--", ".claude/hooks/").splitlines())
    except runner.GitError:
        return actions
    for rel in untracked:
        if rel in upstream:
            actions.append(f"removed untracked {rel} (tracked in origin/{base})")
            if not dry_run:
                os.remove(os.path.join(repo, rel))
    return actions
