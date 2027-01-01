"""GitHub is the backlog (DESIGN D2): this pass makes the ledger match it.

Issues, their labels, their comments and the commands in them come in;
Mahler's own state labels go back out. Closing a parent whose sub-issues are
all done is the same kind of work, so it lives here too.
"""

import json
import hashlib
import re
import uuid
from datetime import timedelta

from . import ci_blockers, config, issue_drafts, no_change, plan_check, releases, waits
from .gh import (GHError, is_missing_issue_error, AGENT_MARK, AGENT_NOTE, LABEL_STATES, LIST_COMMENT_CAP, STATE_LABELS, close_words, depends_of,
                 dependency_ref, dependency_target, files_of, has_sections,
                 label_names, parse_command, part_of, pin_of, priority_of, trusted_actor,
                 completion_evidence, evidence_logins)
from .ledger import QUIET_DAYS, UNBUILT_CLOSES, iso, parse, row_get
from .scorecard import DEFECT_WINDOW, linked_bug
from .ship import (_shipped, mirror_shipped, pr_merged, record_uat_if_needed,
                   migrate_capacity_waits, reset_review_cycle)
from .watchdog import request_stop


# Reparse once after dependency rules change, even on an unchanged collection.
# Bump this for dependency parsing changes here or in gh.py. Version 6 records
# native blockers separately for hold remedies; version 5 keeps cross-repo
# native blockers qualified; version 4 added native blockers;
# version 3 removed self/ancestor deadlocks and preserved qualifiers.
DEPENDS_FORMAT = "6"

_PLAN_REF = re.compile(r"(?<![\w./#-])(?:[\w.-]+(?:/[\w.-]+)?)?#\d+(?!\w)")
_PLAN_DEPENDENCY = re.compile(
    r"\b(?:closed?|clos(?:es|ing)|merged?|merg(?:es|ing)|land(?:ed|s|ing)?)\b", re.I)
_PLAN_ACTION = re.compile(r"\b(?:read|fetch|get|retrieve|inspect|access|use|load|open)\b", re.I)
_PLAN_COMMENT_READ_ACTION = re.compile(
    r"\b(?:read|fetch|get|retrieve|inspect|access|load)\b", re.I)
_PLAN_NEGATED = re.compile(r"\b(?:do not|don't|never|must not|cannot|can't|avoid|no)\b", re.I)
_PLAN_MOCKED = re.compile(r"\b(?:mock(?:s|ed|ing)?|stub(?:s|bed|bing)?|fak(?:e|es|ed|ing))\b", re.I)
# Issue-filing demands (mahler#2351). After a leading File/Create, any wording around
# "issue(s)" is a demand unless the noun only modifies an artefact noun or belongs
# to another noun; listing the allowed determiners instead kept missing phrasings.
_FILING_ACTION = re.compile(
    r"^(?:file|create)(?:\s*(?:,|/|\band\b|\bor\b)\s*\w+)?\s+"
    r"(?P<before>[^.,;:()]*?)\bissues?\b(?!-)(?P<after>.*)$", re.I)
_FILING_QUANTITY = re.compile(
    r"\b(?:sets?|series|batch(?:es)?|couple|numbers?|all|each|any|some|many|most|both|one|\d+)"
    r"\s+of\b|\bat\s+least\b|\bup\s+to\b|\bone\s+or\s+more\b", re.I)
_FILING_OTHER_OBJECT = re.compile(
    r"\b(?:for|of|with|without|about|to|in|on|at|from|by|as|into|per|that|which|and|or|when|if|"
    r"where|whose|via|using|listing|showing|containing|describing|covering|linking|"
    r"summari[sz]ing|parsing|rendering|filing|creating|handling)\b", re.I)
_FILING_COMPOUND = re.compile(
    r"^\s+(?:(?:filing|tracking|handling|parsing|sorting|matching|linking|sync|intake)\s+)?"
    r"(?:templates?|forms?|fixtures?|labels?|trackers?|lists?|tables?|pages?|views?|tabs?|"
    r"panels?|cards?|links?|bod(?:y|ies)|titles?|numbers?|ids?|comments?|contexts?|parsers?|"
    r"builders?|helpers?|handlers?|functions?|modules?|class(?:es)?|tests?|schemas?|records?|"
    r"rows?|columns?|fields?|filters?|quer(?:y|ies)|endpoints?|api|cache|index|importers?|"
    r"exporters?|reports?|types?|states?|events?|queues?|scripts?|commands?|workflows?|"
    r"buttons?|dialogs?|menus?|counts?|badges?|summar(?:y|ies)|dashboards?)\b", re.I)
_FILING_LINK = re.compile(
    r"\b(?:issue\s+links?|links?\s+to\s+(?:[\w-]+\s+){0,3}?issues?|"
    r"filed\s+(?:[\w-]+\s+){0,2}?issues?|"
    r"issues?\s+(?:(?:is|are|was|were|be|been|has|have|gets?)\s+)*filed|"
    r"(?:has|have)\s+(?:[\w-]+\s+){0,2}?linked\s+issues?)\b", re.I)
_FILING_EACH = re.compile(
    r"\b(?:per|each|every)\s+(?:of\s+the\s+)?(?:[\w-]+\s+){0,3}?(?:finding|item)s?\b", re.I)
_FILING_OTHER_FILER = re.compile(
    r"\bmahler\s+add\b"
    r"|\b(?:conductor|mahler|parent)\s+(?:(?:will|then|later|can|must|should)\s+)*"
    r"(?:files?|creates?|opens?)\b"
    r"|\b(?:filed|filing|created|opened)\b[^.;]*\bby\s+(?:the\s+)?(?:conductor|mahler|parent)\b"
    r"|\b(?:left|leav(?:e|es|ing)|hand(?:s|ed|ing)?)\b[^.;]*\bto\s+(?:the\s+)?"
    r"(?:conductor|mahler|parent)\b", re.I)
_FILING_NEGATED = re.compile(
    _PLAN_NEGATED.pattern + r"|\b(?:not|without|instead\s+of|rather\s+than)\b", re.I)
_FILING_EXEMPT = re.compile(r"\b(?:drafts?|later|future|uat|out[- ]of[- ]scope)\b", re.I)
_FILING_EVIDENCE_ROW = re.compile(r"\s*[-*+]\s*(?:met\s*\|\s*unmet|met|unmet)\s*\|", re.I)
POLICY_NOTE_PREFIX = "Rewrite the plan within run policy"


_PLAN_LATER_OR_OUT_OF_SCOPE = re.compile(
    r"\b(?:out[- ]of[- ]scope|uat|later|future|follow[- ]?up)\b"
    r"|\bonce\s+(?:[\w.-]+(?:/[\w.-]+)?)?#\d+\b.*\blands?\b",
    re.I,
)

_DEPENDENCY_PR = re.compile(r"<!--\s*mahler:dependency-pr:(\d+)\s*-->")
_DOWNSTREAM = re.compile(
    r"\bafter\s+(?:this\s+)?(?:merge|merging|shipping),?\s*"
    r"(?:then\s+)?(?:[\w.-]+(?:/[\w.-]+)?)?#\d+\s+"
    r"(?:can|will|may)\s+(?:be\s+retried|proceed|continue)\b"
    r"|\bunblocks?\s+(?:[\w.-]+(?:/[\w.-]+)?)?#\d+"
    r"|\bthen\s+(?:[\w.-]+(?:/[\w.-]+)?)?#\d+\s+"
    r"(?:can|will|may)\s+(?:be\s+retried|proceed|continue)\b", re.I)


def _is_out_of_scope_or_later(line_text):
    """Return True when a plan/done-when line describes out-of-scope, UAT, or later/future work."""
    return bool(_PLAN_LATER_OR_OUT_OF_SCOPE.search(line_text))


def _is_self_ref(dep, project, number, projects):
    """Does a parsed plan ref name the item itself (mahler#2055)?"""
    if number is None:
        return False
    if isinstance(dep, int):
        return dep == number
    if dep["number"] != number or project is None:
        return False
    if projects:
        return dependency_target(dep, project, projects) == (project, number)
    repo = dep["repo"].casefold()
    return project.casefold() in (repo, repo.rsplit("/", 1)[-1])


def plan_blockers(body, project=None, number=None, projects=None):
    """Find explicit prerequisites and forbidden requests in actionable sections.

    With the item's own `number` (and `project`), references to the item
    itself are not prerequisites: a plan may quote its own issue number
    (groundwork#556 looped 32 sorts on its own #556, mahler#2055)."""
    dependencies, policy = [], []
    declared = depends_of(body)
    parent = body_parent(body)
    bot_pr = _DEPENDENCY_PR.search(body or "")
    parent_verify = bool(VERIFY_PARENT_RE.search(body or ""))
    section = None
    in_verify_blockers = False
    for line in (body or "").splitlines():
        if "<!-- mahler:verify-blockers:start -->" in line:
            in_verify_blockers = True
        if in_verify_blockers:
            if "<!-- mahler:verify-blockers:end -->" in line:
                in_verify_blockers = False
            continue
        heading = re.match(r"^##\s+(.+?)\s*$", line)
        if heading:
            section = heading[1].casefold().replace("-", " ")
            continue
        if section not in ("plan", "done when") or line.lstrip().startswith((">", "Depends on:")):
            continue
        # Quoted criterion text in a parent-verify item is not a prerequisite (#2213).
        dep_line = (re.sub(r'"[^"\n]*"|\u201c[^\u201d\n]*\u201d|`[^`\n]*`', " ", line)
                    if parent_verify else line)
        downstream = _DOWNSTREAM.search(dep_line)
        dep_line = _DOWNSTREAM.sub(" ", dep_line)
        clauses = (re.split(r";|\bbut\b|\binstead\b", dep_line, flags=re.I)
                   if downstream else [dep_line])
        for clause in clauses:
            if (_PLAN_NEGATED.search(clause) or not _PLAN_DEPENDENCY.search(clause)
                    or _is_out_of_scope_or_later(clause)):
                continue
            for match in _PLAN_REF.finditer(clause):
                if re.search(r"\b(?:pr|pull request)\s*$", clause[:match.start()], re.I):
                    continue
                ref = match.group()
                parsed = depends_of("Depends on: " + ref)[0]
                if _is_self_ref(parsed, project, number, projects):
                    continue
                if parent is not None and _is_self_ref(parsed, project, parent, projects):
                    continue
                if bot_pr and _is_self_ref(parsed, project, int(bot_pr[1]), projects):
                    continue
                if parsed not in declared and ref not in dependencies:
                    dependencies.append(ref)
        if section == "plan" and not re.search(
                r"\b(?:check|detect|identify|reject|prevent|test)\b.*\bplans?\b", line, re.I):
            for clause in re.split(r";|\bbut\b|\binstead\b", line, flags=re.I):
                if (_PLAN_NEGATED.search(clause) or _PLAN_MOCKED.search(clause)
                        or not _PLAN_ACTION.search(clause)):
                    continue
                # Skip clauses that are out-of-scope / later / UAT
                if _is_out_of_scope_or_later(clause):
                    continue
                comments = (_PLAN_COMMENT_READ_ACTION.search(clause)
                            and re.search(r"\bcomments?\b", clause, re.I)
                            and re.search(r"\bissues?\b", clause, re.I))
                credentials = re.search(
                    r"\b(?:credentials?|tokens?|secrets?|keychain|gh auth|hosts\.yml|"
                    r"GH_TOKEN|GITHUB_TOKEN|COPILOT_GITHUB_TOKEN)\b", clause, re.I)
                if comments or credentials:
                    policy.append(line.strip())
                    break
    return {"dependencies": dependencies, "policy": policy}


def issue_filing_demands(body):
    """Find actionable plan lines requiring a run to file issues."""
    section = None
    in_verify_blockers = False
    result = []
    for line in (body or "").splitlines():
        if "<!-- mahler:verify-blockers:start -->" in line:
            in_verify_blockers = True
        if in_verify_blockers:
            if "<!-- mahler:verify-blockers:end -->" in line:
                in_verify_blockers = False
            continue
        heading = re.match(r"^##\s+(.+?)\s*$", line)
        if heading:
            section = heading[1].casefold().replace("-", " ")
            continue
        if section not in ("plan", "done when") or line.lstrip().startswith(">"):
            continue
        # Evidence rows copy a parent's criteria; they ask this run for nothing.
        if _FILING_EVIDENCE_ROW.match(line):
            continue
        if (_FILING_EXEMPT.search(line) or _FILING_OTHER_FILER.search(line)
                or _PLAN_MOCKED.search(line)):
            continue
        text = re.sub(r'"[^"\n]*"|“[^”\n]*”|`[^`\n]*`', " ", line)
        text = re.sub(r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?(?:\[[ xX]\]\s*)?", "", text)
        text = text.replace("**", "").strip()
        if _files_issues(text) or _links_issue_per_finding(text):
            result.append(line.strip())
    return result


def _files_issues(text):
    """Does the text open by telling the run to file or create issues?"""
    match = _FILING_ACTION.match(text)
    if not match:
        return False
    before = _FILING_QUANTITY.sub(" ", match["before"])
    return not (_FILING_OTHER_OBJECT.search(before) or _FILING_NEGATED.search(before)
                or _FILING_COMPOUND.match(match["after"]))


def _links_issue_per_finding(text):
    """Does one clause require a filed issue or issue link for each finding?"""
    for clause in re.split(r";|[.!?]\s+|\bbut\b", text, flags=re.I):
        link = _FILING_LINK.search(clause)
        if (link and _FILING_EACH.search(clause)
                and not _FILING_NEGATED.search(clause[:link.start()])):
            return True
    return False


def _unresolved_dependency_items(led, projects):
    enabled = {project["name"] for project in projects if project.get("enabled")}
    return {(item["project"], item["number"]): item for item in led.items()
            if item["project"] in enabled and item["state"] not in ("shipped", "done")}


def _dependency_graph(led, projects):
    """Build the enabled, unresolved dependency graph, including parent wait edges."""
    items = _unresolved_dependency_items(led, projects)
    graph = {node: set() for node in items}
    for node, item in items.items():
        project, _number = node
        parent = body_parent(row_get(item, "issue_body", "")) or row_get(item, "parent", None)
        if parent is not None and (project, parent) in items:
            graph[(project, parent)].add(node)
        try:
            deps = json.loads(row_get(item, "depends", "[]") or "[]")
        except (ValueError, TypeError):
            continue
        for dep in deps:
            target = dependency_target(dep, project, projects)
            if target in items:
                graph[node].add(target)
    return graph


def _dependency_cycle_components(graph):
    """Return strongly connected cycle members using iterative Kosaraju traversal."""
    reverse = {node: set() for node in graph}
    for node, edges in graph.items():
        for target in edges:
            reverse[target].add(node)

    visited, order = set(), []
    for root in graph:
        if root in visited:
            continue
        visited.add(root)
        stack = [(root, iter(graph[root]))]
        while stack:
            node, edges = stack[-1]
            target = next(edges, None)
            if target is None:
                order.append(node)
                stack.pop()
            elif target not in visited:
                visited.add(target)
                stack.append((target, iter(graph[target])))

    components, visited = [], set()
    for root in reversed(order):
        if root in visited:
            continue
        component, stack = set(), [root]
        visited.add(root)
        while stack:
            node = stack.pop()
            component.add(node)
            for target in reverse[node]:
                if target not in visited:
                    visited.add(target)
                    stack.append(target)
        if len(component) > 1 or root in graph[root]:
            components.append(component)
    return components


def _reaches_in_depends_graph(led, projects, start, goal):
    """Follow the shared dependency graph for a proposed-edge reachability check."""
    graph = _dependency_graph(led, projects)
    visited, stack = set(), [start]
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node in visited or node not in graph:
            continue
        visited.add(node)
        stack.extend(graph[node] - visited)
    return False


def inspect_dependency_cycles(ctx, projects):
    """Report unresolved ledger cycles without changing dependencies or leases."""
    items = _unresolved_dependency_items(ctx.led, projects)
    graph = _dependency_graph(ctx.led, projects)
    components = _dependency_cycle_components(graph)
    superseded = []
    for node, item in items.items():
        project, _number = node
        try:
            deps = json.loads(item["depends"] or "[]")
        except (ValueError, TypeError):
            continue
        marker = _DEPENDENCY_PR.search(item["issue_body"] or "")
        for dep in deps:
            target = dependency_target(dep, project, projects)
            if (marker and item["state"] == "ready" and target == (project, int(marker[1]))
                    and (target in items or ctx.led.item(*target) is None)):
                superseded.append((node, target))

    key = "dependency-cycle-alerts"
    previous = set(json.loads(ctx.led.get_kv(key) or "[]"))
    current = set()
    def report(fingerprint, title, message):
        if fingerprint in previous:
            current.add(fingerprint)
        elif not ctx.dry_run:
            try:
                sent = ctx.ping(title, message, tags="warning")
            except Exception as exc:  # noqa: BLE001 — notification failure must be retried
                ctx.say(f"dependency diagnostic notification failed: {exc}")
                return
            if sent:
                current.add(fingerprint)
            else:
                ctx.say(f"dependency diagnostic notification failed: {title}")

    def label(node):
        return f"{node[0]}#{node[1]}"

    for component in components:
        # A commutative digest makes the fingerprint independent of ledger ordering.
        total = 0
        for node in component:
            records = [("node", node)] + [("edge", node, target) for target in graph[node]
                                           if target in component]
            for record in records:
                total += int.from_bytes(hashlib.sha256(
                    json.dumps(record, separators=(",", ":")).encode()).digest(), "big")
        fingerprint = f"cycle:{total % (1 << 256):064x}"
        path, positions = [], {}
        node = next(iter(component))
        while node not in positions:
            positions[node] = len(path)
            path.append(node)
            node = next(target for target in graph[node] if target in component)
        path = path[positions[node]:] + [node]
        members = ", ".join(sorted(map(label, component)))
        report(fingerprint, "Dependency cycle detected",
               f"Members: {members}. Cycle: " + " -> ".join(map(label, path)))
    for node, target in superseded:
        report(f"superseded:{label(node)}:{label(target)}",
               "Superseded dependency PR blocks its fix",
               f"{label(node)} depends on superseded PR {label(target)}.")
    if not ctx.dry_run:
        ctx.led.set_kv(key, json.dumps(sorted(current)))


VERIFY_PARENT_RE = re.compile(r"<!-- mahler:parent-verify(?:-followup)?:(\d+):")


def body_parent(body):
    """Parent from `Part of #N`, else from the parent-verify marker (mahler#2114)."""
    parent = part_of(body)
    if parent is not None:
        return parent
    m = VERIFY_PARENT_RE.search(body or "")
    return int(m[1]) if m else None


def repair_verify_selfdep(ctx, project, number, body):
    """One-time: strip the `Depends on: #<parent>` line Mahler wrongly added to a
    parent-verify item (the parent waits on the verify item: deadlock). Returns body."""
    m = VERIFY_PARENT_RE.search(body or "")
    if not m:
        return body
    parent = int(m[1])
    key = f"verify_selfdep_repaired:{project}#{number}"
    if ctx.led.get_kv(key):
        return body
    line_re = re.compile(rf"^[ \t]*Depends on:[ \t]*#{parent}[ \t]*\r?$\n?", re.I | re.M)
    if not line_re.search(body):
        ctx.led.set_kv(key, "1") if not ctx.dry_run else None
        return body
    if ctx.dry_run:
        return body
    new = line_re.sub("", body).rstrip() + "\n"
    gh = ctx.gh(project)
    gh.edit_issue_body(number, new)
    gh.comment(number, f"{AGENT_NOTE}\nRemoved `Depends on: #{parent}`: #{parent} is this item's own "
               "parent and waits on it, so the dependency was a deadlock.")
    ctx.led.set_kv(key, "1")
    return new


def prepare_plan(ctx, project, number, body, open_nums=None):
    """Repair known local open prerequisites; return body, dependencies and replan note."""
    gh = ctx.gh(project)
    projects = config.enabled_projects(ctx.cfg)
    marker = _DEPENDENCY_PR.search(body or "")
    if marker:
        target = (project, int(marker[1]))
        def remove_superseded(match):
            refs = _PLAN_REF.findall(match[2])
            keep = [ref for ref in refs if dependency_target(
                depends_of("Depends on: " + ref)[0], project, projects) != target]
            if len(refs) == len(keep):
                return match[0]
            return match[1] + ", ".join(keep) + match[3] if keep else ""
        repaired = re.sub(r"^([ \t]*(?:>[ \t]*)?Depends on:[ \t]*)([^\r\n]*)(\r?\n|$)",
                          remove_superseded, body, flags=re.I | re.M)
        if repaired != body:
            if ctx.dry_run:
                return body, depends_of(body), "Rewrite the plan: superseded PR dependency requires a GitHub write."
            gh.edit_issue_body(number, repaired)
            body = repaired
    findings = plan_blockers(body, project, number, projects)
    parents = {item["number"]: item["parent"] for item in ctx.led.items(project)}
    known = ctx.led.item(project, number)
    parent = body_parent(body)
    if parent is None and known is not None:
        parent = row_get(known, "parent", None)
    additions, unresolved = [], []
    declared_targets = {dependency_target(dep, project, projects) for dep in depends_of(body)}
    for ref in findings["dependencies"]:
        dep = depends_of("Depends on: " + ref)[0]
        target = dependency_target(dep, project, projects)
        if target == (project, number):
            continue
        if target is not None and target in declared_targets:
            continue
        if target is None or target[0] != project:
            unresolved.append(ref)
            continue
        n = target[1]
        if not _satisfiable_depends(ctx, project, number, parent, [dep], parents):
            unresolved.append(ref)
            continue
        if _reaches_in_depends_graph(ctx.led, projects, (project, n), (project, number)):
            unresolved.append(ref)
            continue
        if (n in open_nums if open_nums is not None else gh.issue_state(n) == "OPEN"):
            if n not in additions:
                additions.append(n)
    if additions:
        if ctx.dry_run:
            return body, depends_of(body), "Rewrite the plan: dependency repair requires a GitHub write."
        body = (body or "").rstrip() + "\n\n" + "".join(
            f"Depends on: #{n}\n" for n in additions)
        gh.edit_issue_body(number, body)
        ctx.led.set_kv(f"plan-comment:{project}#{number}",
                       json.dumps(additions))
    pending = json.loads(ctx.led.get_kv(f"plan-comment:{project}#{number}") or "[]")
    if pending and not ctx.dry_run:
        gh.comment(number, "Added missing dependencies required by the plan: "
                   + ", ".join(f"#{n}" for n in pending) + ".")
        ctx.led.set_kv(f"plan-comment:{project}#{number}", None)
    notes = []
    if findings["policy"]:
        notes.append(POLICY_NOTE_PREFIX + ": do not fetch raw issue comments "
                     "or use ambient credentials. Supply admitted evidence instead. "
                     "Offending plan line(s): "
                     + " | ".join(f'"{line}"' for line in findings["policy"]))
    filing = issue_filing_demands(body)
    if filing:
        notes.append(POLICY_NOTE_PREFIX + ": have the run write issue drafts to "
                     "MAHLER_ISSUE_DRAFTS_FILE and leave filing to the conductor or parent. "
                     "Offending plan line(s): "
                     + " | ".join(f'"{line}"' for line in filing))
    if unresolved:
        notes.append("Rewrite the plan or declare valid dependencies for: " + ", ".join(unresolved))
    return body, depends_of(body), " ".join(notes)


def missing_scope_counts(led, cfg, project=None):
    """Latest full-sync counts; None means this project has not been measured."""
    counts = {}
    for name in cfg.get("projects", {}):
        pol = config.project_policy(cfg, name)
        if (project and name != project) or pol.get("scope") != "label":
            continue
        if not pol.get("enabled", True):
            continue
        value = led.get_kv(f"missing_scope:{name}")
        counts[name] = int(value) if value is not None else None
    return counts


def self_filed_rejection_counts(led, cfg, project=None):
    counts = {}
    for name in cfg.get("projects", {}):
        if (project and name != project) or not config.project_policy(cfg, name).get("enabled", True):
            continue
        value = led.get_kv(f"self_filed_rejection:{name}")
        counts[name] = json.loads(value) if value is not None else None
    return counts


def _record_self_filed_rejection(ctx, project, gh):
    if ctx.dry_run:
        return
    try:
        now = ctx.led.now()
        issues = gh.closed_issues_30d(now=now)
        def self_filed(issue):
            title, body = issue["title"], issue["body"]
            return (title.startswith(("Review follow-up:", "Practices:", "Repo-wide CI failure:"))
                    or bool(re.match(r"^Post-merge .+ fail:", title))
                    or title == "Platform Tier/Capability Assumptions Audit"
                    or "<!-- mahler:practices-audit:" in body
                    or "<!-- mahler:post-merge-failure" in body)
        qualifying = [issue for issue in issues if self_filed(issue)]
        closed = len(qualifying)
        not_planned = sum(issue["stateReason"] == "NOT_PLANNED" for issue in qualifying)
        value = {"closed": closed, "not_planned": not_planned,
                 "percent": round(100 * not_planned / closed, 2) if closed else None,
                 "window_days": 30, "sampled_at": iso(now)}
        ctx.led.set_kv(f"self_filed_rejection:{project}", json.dumps(value))
    except Exception as e:  # noqa: BLE001 — metrics must not break project sync
        ctx.say(f"{project}: self-filed rejection snapshot failed: {e}")


def _record_backlog(ctx, project, open_count):
    """Net-backlog snapshot (mahler#1104), throttled hourly by the ledger.
    `open_count` None (a 304 tick) reuses the last count: the collection is
    unchanged. Never raises — a snapshot failure must not break sync."""
    if ctx.dry_run:
        return
    try:
        if open_count is None:
            last = ctx.led.last_backlog(project)
            if last is None:
                return
            open_count = last["open_count"]
        ctx.led.record_backlog(project, open_count)
    except Exception as e:  # noqa: BLE001 — a metric must never break sync
        ctx.say(f"{project}: backlog snapshot failed: {e}")


def sync(ctx, project):
    led, gh = ctx.led, ctx.gh(project)
    pol = ctx.policy(project)
    migrate_capacity_waits(ctx, project)
    _bootstrap_release_baseline(ctx, project, gh)
    # Conditional poll (mahler#90): a 304 means the open-issue collection is
    # byte-identical to the last full sync — no new issues, no edits, no
    # comments — so both the fetch and the closed-issue checks below can be
    # skipped. The etag is stored only after a clean sync: if anything fails
    # mid-tick, the next tick probes with the old etag and re-fetches.
    etag_key = f"etag:{project}"
    poll_changed, poll_etag = gh.issues_changed(led.get_kv(etag_key))
    _record_self_filed_rejection(ctx, project, gh)
    depends_key = f"depends_format:{project}"
    repair_key = f"unmerged_reconciled:{project}"
    # Version 1 reclassifies issue authors against the configured App identity.
    # Force one full poll after upgrade even when GitHub's collection ETag is
    # unchanged, or pre-existing App holds would never reach the release path.
    intake_trust_key = f"intake_trust_format:{project}"
    intake_trust_current = led.get_kv(intake_trust_key) == "1"
    intake_trust_repair = (not intake_trust_current and any(
        led.get_kv(f"intake_hold:{project}#{item['number']}")
        for item in led.items(project)))
    plan_key = f"plan_admission_format:{project}"
    plan_repair = (led.get_kv(plan_key) != "2" and any(
        item["state"] == "ready" and (
            any(plan_blockers(item["issue_body"], project, item["number"],
                              config.enabled_projects(ctx.cfg)).values())
            or issue_filing_demands(item["issue_body"]))
        for item in led.items(project)))
    verify_repair = any(
        VERIFY_PARENT_RE.search(item["issue_body"] or "")
        and not led.get_kv(f"verify_selfdep_repaired:{project}#{item['number']}")
        for item in led.items(project) if item["state"] not in ("done", "shipped"))
    # An active CI hold whose tracker issue Mahler never imported (filed without
    # the scope label) needs a full poll to admit and label it (mahler#1314).
    hold = ci_blockers.active(led, project, clear=False)
    hold_unimported = bool(
        pol.get("scope") == "label" and hold and hold.get("number")
        and led.item(project, hold["number"]) is None)
    if (not poll_changed and led.get_kv(depends_key) == DEPENDS_FORMAT
            and led.get_kv(repair_key) == "1"
            and not intake_trust_repair and not hold_unimported and not plan_repair
            and not verify_repair):
        if not ctx.dry_run and not intake_trust_current:
            led.set_kv(intake_trust_key, "1")
        if not ctx.dry_run:
            led.set_kv(plan_key, "2")
        _record_backlog(ctx, project, None)
        reconcile_shipped(ctx, project)
        _recheck_unbuilt_closes(ctx, project)
        _resume_dependency_waits(ctx, project)
        ctx.say(f"{project}: GitHub unchanged (304) — sync skipped")
        return
    issues = gh.open_issues()

    scope_label = pol.get("scope_label", "mahler")
    repo_owner = pol["repo"].split("/", 1)[0]
    trusted_logins = (repo_owner,)
    configured_logins_resolved = False
    trust_resolution_failed = False
    admitted_issues = []
    untrusted_issues = []
    for iss in issues:
        labels = label_names(iss)
        login = iss.get("authorLogin")
        opted_in = scope_label not in LABEL_STATES and scope_label in labels
        admitted = (opted_in
                    or trusted_actor(login, iss.get("authorAssociation"), trusted_logins))
        if (not admitted and isinstance(login, str) and login.strip()):
            if not configured_logins_resolved:
                configured_logins_resolved = True
                resolved = []
                for identity in (gh.authenticated_login, gh.app_login):
                    try:
                        configured_login = identity()
                    except GHError:
                        trust_resolution_failed = True
                        continue
                    if isinstance(configured_login, str) and configured_login.strip():
                        resolved.append(configured_login)
                trusted_logins += tuple(resolved)
            admitted = trusted_actor(login, iss.get("authorAssociation"),
                                     trusted_logins)
        (admitted_issues if admitted else untrusted_issues).append(iss)

    open_nums = {iss["number"] for iss in issues}
    active_runs = led.active_runs(project)
    for iss in untrusted_issues:
        n = iss["number"]
        labels = label_names(iss)
        item = led.item(project, n)
        if item is None:
            led.upsert_item(project, n, created_at=iss["createdAt"])
        led.upsert_item(
            project, n, title=iss["title"], issue_body=iss.get("body") or "",
            labels=json.dumps(labels), priority=priority_of(labels), pin=pin_of(labels),
            parent=None, depends="[]", files="[]")
        for run in active_runs:
            if run["number"] == n:
                request_stop(ctx, run, "untrusted issue author")
        login = iss.get("authorLogin")
        association = iss.get("authorAssociation") or "unknown association"
        actor = f"@{login}" if isinstance(login, str) and login else "unknown author"
        opt_in = (f"configure a non-Mahler scope label; `{scope_label}` is a state label"
                  if scope_label in LABEL_STATES
                  else f"add the `{scope_label}` label to opt in")
        reason = f"held: untrusted issue author {actor} ({association}); {opt_in}"
        hold_key = f"intake_hold:{project}#{n}"
        if not led.get_kv(hold_key):
            led.set_state(project, n, "parked", reason, sorted_at=None)
            led.set_kv(hold_key, "untrusted")
        ctx.say(f"{project}#{n}: {reason}")

    if pol.get("scope") == "label":
        cutoff = led.now() - timedelta(hours=24)
        count = sum(1 for iss in issues
                    if scope_label not in label_names(iss)
                    and parse(iss["createdAt"]) < cutoff)
        if not ctx.dry_run:
            led.set_kv(f"missing_scope:{project}", str(count))
        in_scope_nums = {
            iss["number"] for iss in admitted_issues
            if scope_label in label_names(iss)
            or any(l in LABEL_STATES for l in label_names(iss))
            or led.item(project, iss["number"]) is not None
        }
        # If child issues reference an in-scope parent via "Part of #N", inherit scope
        changed = True
        while changed:
            changed = False
            for iss in admitted_issues:
                n = iss["number"]
                if n not in in_scope_nums:
                    parent_n = part_of(iss.get("body"))
                    if parent_n and (parent_n in in_scope_nums or led.item(project, parent_n) is not None):
                        in_scope_nums.add(n)
                        changed = True
        if hold and hold.get("number"):
            in_scope_nums.add(hold["number"])
    else:
        in_scope_nums = {iss["number"] for iss in admitted_issues}
    _record_backlog(ctx, project,
                    len(issues) if in_scope_nums is None else len(in_scope_nums))

    # Prefer this poll over cached ancestry, regardless of GitHub issue ordering.
    parents = {iss["number"]: body_parent(iss.get("body")) for iss in admitted_issues}
    plan_failed = False
    unbuilt = led.closed_unbuilt()
    for iss in admitted_issues:
        n = iss["number"]
        labels = label_names(iss)
        if in_scope_nums is not None and n not in in_scope_nums:
            continue                      # not (yet) handed to Mahler
        comments_available = True
        if len(iss.get("comments") or []) >= LIST_COMMENT_CAP:
            try:
                iss = {**iss, "comments": gh.issue_comments(n)}
            except GHError as exc:
                ctx.say(f"{project}#{n}: error reading issue comments — {exc}")
                comments_available = False
                poll_etag = None
                led.set_kv(etag_key, None)
        if pol.get("scope") == "label" and pol["scope_label"] not in labels:
            labels.append(pol["scope_label"])
            if not ctx.dry_run:
                try:
                    gh.add_label(n, pol["scope_label"])
                except GHError:
                    pass
        open_nums.add(n)
        ctx._labels[(project, n)] = labels
        parent = parents[n]
        item = led.item(project, n)
        plan_note = ""
        try:
            iss = {**iss, "body": repair_verify_selfdep(ctx, project, n, iss.get("body") or "")}
        except GHError as exc:
            ctx.say(f"{project}#{n}: verify self-dependency repair failed — {exc}")
            poll_etag = None
        if item is None or (item["state"] in ("inbox", "ready") and led.lease(project, n) is None):
            try:
                body, _, plan_note = prepare_plan(ctx, project, n, iss.get("body") or "", open_nums)
                iss = {**iss, "body": body}
            except GHError as exc:
                plan_note = "Plan admission failed; retry sorting after GitHub access recovers."
                ctx.say(f"{project}#{n}: plan admission failed — {exc}")
                poll_etag = None
                plan_failed = True
                led.set_kv(etag_key, None)
            led.set_kv(f"plan-note:{project}#{n}", plan_note)
        deps = depends_of(iss.get("body"))
        for blocker in ci_blockers.recorded(led, project, n):
            if blocker not in deps:
                deps.append(blocker)
        native_deps = gh.blocked_by_of(n)
        if not ctx.dry_run:
            led.set_kv(f"native-deps:{project}#{n}", json.dumps(native_deps))
        for blocker in native_deps:
            if blocker not in deps:
                deps.append(blocker)
        bot_pr = _DEPENDENCY_PR.search(iss.get("body") or "")
        if bot_pr:
            target = (project, int(bot_pr[1]))
            deps = [dep for dep in deps
                    if dependency_target(dep, project, config.enabled_projects(ctx.cfg)) != target]
        deps = _satisfiable_depends(ctx, project, n, parent, deps, parents)
        fields = dict(title=iss["title"], issue_body=iss.get("body") or "",
                      labels=json.dumps(labels), priority=priority_of(labels),
                      depends=json.dumps(deps), pin=pin_of(labels),
                      parent=parent,
                      files=json.dumps(files_of(iss.get("body"))))
        if item is None:
            state = _state_from_labels(labels)
            planned = not plan_note and state is None and planned_child(iss, labels, led, project)
            if state is None:
                state = "ready" if planned else "inbox"
            if plan_note and state == "ready":
                state = "inbox"
            extra = {"sorted_at": iso(led.now())} if state == "ready" else {}
            led.upsert_item(project, n, created_at=iss["createdAt"], **fields, **extra)
            if planned:
                _born_ready(ctx, project, n, iss)
            else:
                led.set_state(project, n, state, "new issue")
            ctx.say(f"{project}#{n}: new — {iss['title']}")
            item = led.item(project, n)
        else:
            led.upsert_item(project, n, **fields)
            hold_key = f"intake_hold:{project}#{n}"
            if led.get_kv(hold_key):
                state = _state_from_labels(labels)
                planned = not plan_note and state is None and planned_child(iss, labels, led, project)
                if state is None:
                    state = "ready" if planned else "inbox"
                if plan_note and state == "ready":
                    state = "inbox"
                led.set_state(
                    project, n, state, "trusted issue intake resumed",
                    sorted_at=iso(led.now()) if state == "ready" else None)
                led.set_kv(hold_key, "")
                item = led.item(project, n)
            if (not plan_note and item["state"] == "inbox" and led.lease(project, n) is None
                    and not plan_check.awaiting_revision(led, project, n)
                    and planned_child(iss, labels, led, project)):
                _born_ready(ctx, project, n, iss)
                item = led.item(project, n)
            if (item["state"] == "done" and (project, n) in unbuilt and not ctx.dry_run):
                if not _reopen_unbuilt(ctx, project, item):
                    led.set_kv(etag_key, "")
                    poll_etag = None
                    continue              # its comments wait for the confirmed reopen too
                item = led.item(project, n)
            if comments_available:
                try:
                    _reconcile_open_completion(ctx, project, item, iss)
                except (GHError, ValueError):
                    led.set_kv(etag_key, "")
                    raise
            item = led.item(project, n)
            _note_source_reopen(ctx, project, item)
            _adopt_label_edits(ctx, project, item, labels)
        if plan_note and led.item(project, n)["state"] == "ready":
            led.set_state(project, n, "inbox", plan_note, sorted_at=None)
        if comments_available:
            _process_comments(ctx, project, led.item(project, n), iss.get("comments") or [])
        item_now = led.item(project, n)
        if item_now and item_now["pr"]:
            if not _process_pr_comments(ctx, project, item_now):
                # The PR's comments aren't covered by the issues collection
                # ETag. Force a fresh collection poll so this command is retried.
                led.set_kv(etag_key, "")
                poll_etag = None

    for item in led.items(project):
        if item["number"] in open_nums or item["state"] in ("done", "shipped"):
            continue
        try:
            state = gh.issue_state(item["number"])
        except GHError:
            continue
        if state == "CLOSED" and ctx.dry_run:
            # Settling it here would use up its one-time pings unsent (mahler#2446).
            ctx.say(f"{project}#{item['number']}: closed on GitHub — left for a real tick")
        elif state == "CLOSED":
            running = [r for r in led.active_runs(project) if r["number"] == item["number"]]
            # A run whose own merge closed the issue is usually still writing its
            # summary: give it the normal grace period; finalize marks it done.
            for run in running:
                if not run["yield_at"]:
                    request_stop(ctx, run, "closed")
            if not running:
                # The issue closed without ship.py's own watch catching the
                # merge first — a by-hand merge (CLAUDE.md's protocol) or a
                # same-tick race where sync() (which runs first) sees the
                # closed issue before ship() gets to it. Either way, the
                # merged PR's 'Needs a human to check' list must still reach
                # the UAT queue, or it's lost for good (mahler#285).
                view = None
                if item["pr"]:
                    try:
                        view = gh.pr_view(item["pr"])
                    except (GHError, ValueError):
                        led.set_kv(etag_key, "")
                        poll_etag = None
                        continue  # Retry rather than lose a possible shipment.
                    else:
                        if pr_merged(view):
                            _shipped(ctx, project, item["number"], item["pr"], item, view, merged=False)
                            led.release(project, item["number"])
                            continue
                try:
                    close = read_close(ctx, project, item, view)
                except (GHError, ValueError) as exc:
                    ctx.say(f"{project}#{item['number']}: close reason lookup failed — {exc}")
                    led.set_kv(etag_key, "")
                    poll_etag = None
                    continue              # Unread is not completed: ask again next tick.
                led.release(project, item["number"])
                why = "closed on GitHub" + (f" as {close_words(close[0])}" if close[0] else "")
                with led._tx():
                    left_open = record_close(led, project, item["number"], close)
                    led.set_state(project, item["number"], "done", why)
                if left_open:
                    ctx.ping(*left_open, project, item["number"], tags="warning")

    # Ingest this poll's linked bugs and reopen signals before evaluating the
    # quiet window. A failed fetch must never complete from stale evidence.
    reconcile_shipped(ctx, project)
    _recheck_unbuilt_closes(ctx, project)
    _resume_dependency_waits(ctx, project)
    if poll_etag and not ctx.dry_run:       # a dry run leaves closes and reopens to a real tick
        led.set_kv(etag_key, poll_etag)
    if not ctx.dry_run:
        led.set_kv(depends_key, DEPENDS_FORMAT)
        led.set_kv(repair_key, "1")
        if not trust_resolution_failed:
            led.set_kv(intake_trust_key, "1")
        if not plan_failed:
            led.set_kv(plan_key, "2")


def read_close(ctx, project, item, view=None):
    """(reason, open PR numbers) of an issue GitHub has just confirmed closed.

    `reason` is one of UNBUILT_CLOSES, or None when the close counts as built:
    completed, or with a merged PR whatever GitHub's reason says. Only an unbuilt
    close lists the PRs it leaves open. GitHub reads only, so finalize can call it
    before taking the write lock. `view` is the item's own PR, if already read."""
    gh, n = ctx.gh(project), item["number"]
    reason = gh.issue_close_reason(n)
    if reason not in UNBUILT_CLOSES:
        return None, []
    repo = ctx.cfg["projects"][project]["repo"]
    prs = {}
    for row in gh.closing_prs(n, include_cross_repo=True):
        pr_repo = row.get("repository", {}).get("nameWithOwner", repo)
        ref = row["number"] if pr_repo.lower() == repo.lower() else f"{pr_repo}#{row['number']}"
        prs[ref] = row
    if item["pr"]:
        prs[item["pr"]] = view or gh.pr_view(item["pr"])
    if any(pr_merged(pr) for pr in prs.values()):
        return None, []
    open_prs = [ref for ref, pr in prs.items() if pr.get("state") == "OPEN"]
    return reason, sorted(open_prs, key=lambda ref: (isinstance(ref, str), ref))


def record_close(led, project, number, close):
    """Store a `read_close` result; ledger writes only. Returns the (title, message)
    to send once committed when the close leaves a PR open, or None."""
    reason, open_prs = close
    led.record_close_reason(project, number, reason)
    key = f"closed_open_pr:{project}:{number}"
    if not open_prs or led.get_kv(key):
        return None
    led.event("closed_open_pr", project, number, {"reason": reason, "prs": open_prs})
    led.set_kv(key, json.dumps(open_prs))
    refs = ", ".join(f"PR #{pr}" if isinstance(pr, int) else f"PR {pr}" for pr in open_prs)
    return (f"{project} #{number} closed, but {refs} still open",
            f"{project}#{number} was closed as {close_words(reason)}, so nothing will ship {refs}. "
            "Close it, or reopen the issue to finish the work.")


CLOSE_RECHECK = timedelta(minutes=30)
CLOSE_RECHECK_BATCH = 5


def _recheck_unbuilt_closes(ctx, project):
    """Read an unbuilt close again while something still waits for it (mahler#2446).

    The closed check never revisits a `done` item, yet the owner can finish one
    afterwards: merge the PR it left open, or reopen it and close it as completed
    between two polls. Runs on unchanged polls too, because a PR merged in another
    repository doesn't change this one's issues."""
    if ctx.dry_run:
        return
    led, gh = ctx.led, ctx.gh(project)
    waited_on = {n for p, n in ci_blockers.unbuilt_dependents(ctx.cfg, led) if p == project}
    hold = ci_blockers.active(led, project, clear=False) or {}
    tracker = hold.get("number") or hold.get("parked_number")
    if (project, tracker) in led.closed_unbuilt():
        waited_on.add(tracker)
    due = []
    for n in waited_on:
        checked = led.get_kv(f"closed_checked:{project}:{n}") or ""
        if not checked or led.now() >= parse(checked) + CLOSE_RECHECK:
            due.append((checked, n))
    for _, n in sorted(due)[:CLOSE_RECHECK_BATCH]:
        led.set_kv(f"closed_checked:{project}:{n}", iso(led.now()))   # a failed read waits its turn
        try:
            if gh.issue_state(n) != "CLOSED":
                continue                  # reopened: a full poll takes it out of `done`
            close = read_close(ctx, project, led.item(project, n))
        except (GHError, ValueError) as exc:
            ctx.say(f"{project}#{n}: close reason re-check failed — {exc}")
            continue
        with led._tx():
            left_open = record_close(led, project, n, close)
        if close[0] is None:
            ctx.say(f"{project}#{n}: finished after its close — its dependents are free")
        if left_open:
            ctx.ping(*left_open, project, n, tags="warning")


def _reopen_unbuilt(ctx, project, item):
    """Take an item closed as not planned or duplicate back out of `done` once its
    issue is open again. Its dependents stay held until it really finishes.

    False means GitHub did not confirm the reopen (a stale listing or a failed
    read): the item stays `done` and keeps its reason, and the next tick asks
    again. Leaving `done` is what drops the reason (`Ledger.set_state`)."""
    led, gh, n = ctx.led, ctx.gh(project), item["number"]
    try:
        if gh.issue_state(n) != "OPEN":
            return False
        view = gh.pr_view(item["pr"]) if item["pr"] else {}
    except (GHError, ValueError) as exc:
        ctx.say(f"{project}#{n}: reopen check failed — {exc}")
        return False
    why = "issue reopened"
    with led._tx():
        if view.get("state") == "OPEN" or pr_merged(view):
            resume_item(led, project, n, why=why)      # verifying: shipping takes the PR from here
        else:
            # Rebuilding must not reuse the abandoned PR branch.
            led.upsert_item(project, n, pr=None, branch=None, mirror=None)
            if item["sorted_at"]:
                resume_item(led, project, n, why=why)
            else:
                led.set_state(project, n, "inbox", why, sorted_at=None)
    ctx.say(f"{project}#{n}: {why} — {led.item(project, n)['state']}")
    return True


def _reconcile_open_completion(ctx, project, item, issue):
    """Repair legacy closed-unmerged completions, using positive PR evidence."""
    if ctx.dry_run or item["state"] not in ("done", "shipped"):
        return
    led, gh, n = ctx.led, ctx.gh(project), item["number"]
    pr = item["pr"]
    if not pr:
        key = f"completion_missing_pr:{project}:{n}"
        if led.get_kv(key) != "1":
            ctx.say(f"{project}#{n}: open completed item has no recorded PR; leaving unchanged")
            led.event("completion_missing_pr", project, n, {"state": item["state"]})
            led.set_kv(key, "1")
        return
    view = gh.pr_view(pr)
    if pr_merged(view) or view.get("state") != "CLOSED":
        return
    # A replacement may have shipped the work even though the stored PR did not.
    if any(pr_merged(other) for other in gh.closing_prs(n)):
        return
    reason = f"not shipped: PR #{pr} closed without merging"
    marker = f"<!-- mahler:unmerged-completion:{pr} -->"
    if not any(marker in (c.get("body") or "") for c in issue.get("comments") or []):
        gh.comment(n, f"{AGENT_MARK}\n{marker}\n{reason}. Returning to ready.")
    # Reset the source as well: rebuilding must not reuse the abandoned PR branch.
    led.upsert_item(project, n, pr=None, branch=None, mirror=None)
    resume_item(led, project, n, why=reason)
    led.event("completion_unmerged", project, n, {"pr": pr, "previous_state": item["state"]})
    ctx.say(f"{project}#{n}: {reason} — ready")


def _resume_dependency_waits(ctx, project):
    """A completed Mahler dependency releases a parked technical blocker."""
    if ctx.dry_run:
        return
    enabled = config.enabled_projects(ctx.cfg)
    if not any(p["name"] == "mahler" for p in enabled):
        return
    unbuilt = ctx.led.closed_unbuilt()
    for item in ctx.led.items(project, ["needs_you"]):
        for dep in json.loads(item["depends"] or "[]"):
            target = dependency_target(dep, project, enabled)
            if not target or target[0] != "mahler":
                continue
            blocker = ctx.led.item(*target)
            if (blocker is None or blocker["state"] not in ("shipped", "done")
                    or target in unbuilt):
                continue
            wait_started = parse(item["state_changed_at"])
            completed_at = _completion_started_at(ctx.led, *target, blocker)
            # The dependency must have completed during this particular wait.
            # A later run can ask an unrelated owner question while retaining
            # the issue body's dependency, which must not answer that question.
            if not wait_started or not completed_at or completed_at <= wait_started:
                continue
            reason = f"dependency {dependency_ref(dep, project)} {blocker['state']}"
            resume_item(ctx.led, project, item["number"], why=reason)
            ctx.say(f"{project}#{item['number']}: resuming — {reason}")
            break


def _completion_started_at(led, project, number, blocker):
    """Start of the blocker's current contiguous shipped/done interval."""
    completed_at = parse(blocker["state_changed_at"])
    current = blocker["state"]
    events = led.q("SELECT at, detail FROM events WHERE kind='state' "
                   "AND project=? AND number=? ORDER BY id DESC", (project, number))
    for event in events:
        before, arrow, rest = (event["detail"] or "").partition(" -> ")
        after = rest.split(" (", 1)[0]
        if not arrow or after != current:
            return None  # Ambiguous history must not answer an owner question.
        completed_at = parse(event["at"]) or completed_at
        if before not in ("shipped", "done"):
            return completed_at
        current = before
    return completed_at


QUIET_BATCH = 25   # legacy rows migrate in bounded ticks


def _note_source_reopen(ctx, project, item):
    """An open shipment is reopen evidence only after confirmed closure."""
    led = ctx.led
    n = item["number"]
    closed = (item["mirror"] == "mahler:shipped"
              or led.get_kv(f"shipped_closed:{project}:{n}") == "1")
    shipped = item["state"] == "shipped"
    early = (item["state"] == "done" and led.q1(
        "SELECT 1 FROM completion_evidence WHERE project=? AND number=? AND kind='smoke'",
        (project, n)))
    key = f"source_reopened:{project}:{n}"
    if closed and (shipped or early) and led.get_kv(key) != "1":
        row = led.uat(project, n)
        if row is None:
            return
        # Fetch before advancing the cursor: failures must retry and must not
        # allow quiet completion from an incomplete poll.
        reopens = ctx.gh(project).issue_reopens(n)
        current = [at for at in reopens if parse(at) >= parse(row["shipped_at"])]
        if not current:
            raise GHError("open shipment has no confirmed reopen event yet")
        for at in current:
            led.event("source_reopened", project, n, {}, at=at)
        led.set_kv(key, "1")


def adverse_evidence(led, row):
    """Why this shipment cannot complete quietly, or None. Looks only at
    evidence created inside [merge, merge + 14 days] (D33's window)."""
    project, n = row["project"], row["number"]
    merged = parse(row["shipped_at"])
    end = merged + DEFECT_WINDOW
    inside = lambda at: bool(at) and merged <= parse(at) <= end   # noqa: E731
    for e in led.q("SELECT at, kind FROM events WHERE project=? AND number=? "
                   "AND kind IN ('revert_requested','source_reopened')", (project, n)):
        if inside(e["at"]):
            return "revert" if e["kind"] == "revert_requested" else "source reopened"
    for a in led.q("SELECT done_at, created_at FROM console_actions "
                   "WHERE kind='revert' AND status='done' AND project=? AND number=?",
                   (project, n)):
        if inside(a["done_at"] or a["created_at"]):
            return "revert"
    if row["verdict"] == "fail" and inside(row["verdict_at"]):
        return "UAT fail"
    item = led.item(project, n)
    refs = {n, row["pr"], item["pr"] if item else None}
    bugs = []
    for b in led.items(project):
        if (b["state"] not in ("shipped", "done")
                and "type:bug" in json.loads(b["labels"] or "[]")):
            bugs.append(dict(b))
    filed = led.item(project, row["bug"]) if row["bug"] else None
    if filed and filed["state"] in ("shipped", "done"):
        filed = None
    if linked_bug(bugs, dict(filed) if filed else None, row["bug"], refs, merged):
        return "linked bug"
    return None


def reconcile_shipped(ctx, project):
    """Closed shipments need their own poll, independent of the open-list ETag."""
    if ctx.dry_run:
        return
    led = ctx.led
    quiet_budget = QUIET_BATCH
    # Only consider completions that existed before this reconciliation pass.
    completed = led.items(project, ["done"])
    # Persist attempts, including failures, so a bad item cannot monopolize the
    # batch. Quiet-window checks have a separate bounded budget and bypass the
    # ordinary six-hour cooldown once when the boundary is crossed.
    candidates, due = [], []
    for item in led.items(project, ["shipped"]):
        row = led.uat(project, item["number"])
        key = f"shipped_poll:{project}:{item['number']}"
        last = parse(led.get_kv(key))
        merged = parse(row["shipped_at"]) if row else None
        boundary = merged + timedelta(days=QUIET_DAYS) if merged else None
        entry = (last or led.now() - timedelta(days=36500), item, key)
        if boundary and led.now() >= boundary and (last is None or last < boundary):
            due.append(entry)
        elif last is None or (merged and last < merged) or led.now() >= last + timedelta(hours=6):
            candidates.append(entry)
    selected = (sorted(due, key=lambda e: (e[0], e[1]["number"]))[:QUIET_BATCH]
                + sorted(candidates, key=lambda e: (e[0], e[1]["number"]))[:5])
    logins = None  # resolved once, on the first item actually polled
    for _, item, poll_key in selected:
        led.set_kv(poll_key, iso(led.now()))
        n = item["number"]
        try:
            row = led.uat(project, n)
            if row is None and item["pr"]:
                record_uat_if_needed(ctx, project, n, item["pr"], item,
                                     ctx.gh(project).pr_view(item["pr"]))
                row = led.uat(project, n)
            if row is None:
                continue
            found_evidence = False
            if logins is None:
                logins = evidence_logins(ctx.gh(project), ctx.policy(project)["repo"])
            for comment in ctx.gh(project).issue_comments(n):
                evidence = completion_evidence(comment, row["shipped_at"], logins)
                if evidence:
                    led.accept_evidence(project, n, evidence)
                    found_evidence = True
                    break
            if found_evidence:
                continue
            if (quiet_budget > 0 and parse(row["shipped_at"])
                    and led.now() >= parse(row["shipped_at"]) + timedelta(days=QUIET_DAYS)
                    and adverse_evidence(led, row) is None):
                if led.complete_quiet(project, n, row["shipped_at"]):
                    quiet_budget -= 1
                continue
        except (GHError, ValueError) as exc:
            ctx.say(f"{project}#{n}: evidence lookup failed — {exc}")
    # An early automated completion is undone, once, by adverse evidence that
    # falls inside its observation window; quiet completions never are.
    for item in completed:
        row = led.uat(project, item["number"])
        if (row is None or not row["shipped_at"]
                or led.now() >= parse(row["shipped_at"]) + DEFECT_WINDOW):
            continue
        if not led.q1("SELECT 1 FROM completion_evidence WHERE project=? AND number=? "
                      "AND kind='smoke'", (project, item["number"])):
            continue
        reason = adverse_evidence(led, row)
        # A linked bug owns its fix; rebuilding the source duplicates that work.
        if reason and reason != "linked bug":
            led.reopen_shipment(project, item["number"], reason)
    for key in [r["key"] for r in led.q("SELECT key FROM kv WHERE key LIKE ? AND value='pending'",
                                        (f"reopen_mirror:{project}:%",))]:
        mirror_reopen(ctx, project, int(key.rsplit(":", 1)[1]))
    reconcile_done_labels(ctx, project)


DONE_LABEL_BATCH = 20


def reconcile_done_labels(ctx, project):
    """Repair each completion once, including legacy null mirrors, on 304 polls.

    A durable cursor rotates failures out of the next batch so a broken issue
    cannot starve the backlog. The success marker belongs to this done epoch;
    reopening and finishing later makes it eligible again.
    """
    if ctx.dry_run:
        return
    led = ctx.led
    cursor_key = f"done-label-cursor:{project}"
    cursor = int(led.get_kv(cursor_key) or 0)
    pending = [item for item in led.items(project, ["done"])
               if led.get_kv(f"done-labels:{project}:{item['number']}")
               != (item["state_changed_at"] or "legacy")]
    pending.sort(key=lambda item: (item["number"] <= cursor, item["number"]))
    for item in pending[:DONE_LABEL_BATCH]:
        led.set_kv(cursor_key, str(item["number"]))
        mirror_done(ctx, project, item["number"])


def mirror_reopen(ctx, project, number):
    try:
        gh = ctx.gh(project)
        if gh.issue_state(number) == "CLOSED":
            gh.reopen_issue(number)
        current = gh.issue_labels(number)
        gh.set_state_label(number, "ready", current)
        gh.set_priority_label(number, 1, current)
        ctx.led.upsert_item(project, number, mirror=STATE_LABELS["ready"])
        ctx.led.set_kv(f"reopen_mirror:{project}:{number}", "done")
        ctx._labels.pop((project, number), None)
    except GHError as exc:
        ctx.say(f"{project}#{number}: reopen label update failed — {exc}")


def mirror_done(ctx, project, number):
    try:
        gh = ctx.gh(project)
        current = gh.issue_labels(number)
        gh.set_state_label(number, "done", current)
        labels = [label for label in current if label not in LABEL_STATES]
        item = ctx.led.upsert_item(project, number, mirror=None, labels=json.dumps(labels))
        ctx.led.set_kv(f"done-labels:{project}:{number}", item["state_changed_at"] or "legacy")
        ctx._labels.pop((project, number), None)
    except GHError as exc:
        if is_missing_issue_error(exc):
            relocation = None
            try:
                if hasattr(gh, "issue_relocation"):
                    relocation = gh.issue_relocation(number)
            except Exception:
                relocation = None
            item = ctx.led.upsert_item(project, number, mirror=None)
            ctx.led.set_kv(f"done-labels:{project}:{number}", item["state_changed_at"] or "legacy")
            loc = (relocation.get("html_url") or relocation.get("url")) if relocation else None
            detail = {"reason": "transferred", "location": loc, "relocation": loc} if loc else {"reason": "missing"}
            if loc and isinstance(relocation, dict):
                detail.update({k: v for k, v in relocation.items() if k not in detail})
            ctx.led.event("item_retired", project, number, detail)
            ctx._labels.pop((project, number), None)
            if loc:
                ctx.say(f"{project}#{number}: retired — issue transferred to {loc}")
            else:
                ctx.say(f"{project}#{number}: retired — issue no longer exists in repository")
        else:
            ctx.say(f"{project}#{number}: completion label update failed — {exc}")


def _bootstrap_release_baseline(ctx, project, gh):
    """Adopt an existing GitHub release before Mahler proposes a first version.

    Imported history is a baseline only: passing an explicit empty item list is
    essential, because the project's current rolling draft must remain unsealed.
    GitHub absence and unsupported legacy tags are harmless and remembered so a
    quiet project does not spend API quota every minute. Transient lookup
    failures are not marked checked and are retried on a later tick.
    """
    led = ctx.led
    checked_key = f"release_baseline_checked:{project}"
    if led.latest_release(project) is not None or led.get_kv(checked_key) == "1":
        return
    try:
        remote = gh.latest_release()
    except Exception as exc:  # noqa: BLE001 — GitHub failure must never stop issue sync
        ctx.say(f"{project}: release baseline lookup skipped — {exc}")
        return
    if not remote:
        led.set_kv(checked_key, "1")
        return
    try:
        version = releases.normalize_semver(remote.get("tagName", ""))
    except ValueError as exc:
        led.set_kv(checked_key, "1")
        ctx.say(f"{project}: release baseline lookup skipped — {exc}")
        return
    try:
        checkpoint_sha = remote.get("checkpointSha")
        if not checkpoint_sha:
            led.set_kv(checked_key, "1")
            return
        if led.latest_release(project) is not None:
            return
        led.create_release(
            project,
            version=version,
            checkpoint_sha=checkpoint_sha,
            notes=remote.get("body") or "",
            state="published",
            published_at=remote.get("publishedAt"),
            remote_url=remote.get("url"),
            item_numbers=[],
        )
        led.set_kv(checked_key, "1")
        ctx.say(f"{project}: adopted existing GitHub release v{version} as version baseline")
    except Exception as exc:  # noqa: BLE001 — release discovery must never stop issue sync
        ctx.say(f"{project}: release baseline lookup skipped — {exc}")


def _satisfiable_depends(ctx, project, number, parent, deps, parents):
    """Remove proven self/ancestor waits; keep unknown and external targets."""
    reasons = {number: "the item itself"}
    ancestor = parent
    for _ in range(100):
        if ancestor is None or ancestor in reasons:
            break
        reasons[ancestor] = ("this item's own parent" if ancestor == parent
                             else "an ancestor of this item")
        if ancestor in parents:
            ancestor = parents[ancestor]
        else:
            item = ctx.led.item(project, ancestor)
            ancestor = item["parent"] if item is not None else None

    enabled = config.enabled_projects(ctx.cfg)
    kept, dropped = [], {}
    for dep in deps:
        target = dependency_target(dep, project, enabled)
        if target and target[0] == project and target[1] in reasons:
            dropped[dependency_ref(dep, project)] = reasons[target[1]]
        else:
            kept.append(dep)

    # Report each correction once, until the body or ancestry changes it again.
    key = f"dropped_depends:{project}:{number}"
    previous = json.loads(ctx.led.get_kv(key) or "{}")
    for ref, reason in dropped.items():
        if previous.get(ref) != reason:
            ctx.say(f"{project}#{number}: dropped depends on {ref} — it is {reason}")
    if dropped != previous:
        ctx.led.set_kv(key, json.dumps(dropped))
    return kept


def _born_ready(ctx, project, number, iss):
    led = ctx.led
    state = plan_check.sorted_state(ctx, project, number)
    led.set_state(project, number, state,
                  f"born ready (planned under #{part_of(iss.get('body'))})",
                  sorted_at=iso(led.now()))


def planned_child(iss, labels, led, project):
    """Whether a sub-issue was fully planned by its parent."""
    parent_n = part_of(iss.get("body"))
    if parent_n is None:
        return False
    parent = led.item(project, parent_n)
    if parent is None or parent["state"] != "parent":
        return False
    sizes = {label.split(":", 1)[1] for label in labels
             if label.startswith("size:")}
    return (("s" in sizes or "m" in sizes)
            and has_sections(iss.get("body"), "## Plan", "## Done when"))


def _state_from_labels(labels):
    states = [LABEL_STATES[l] for l in labels if l in LABEL_STATES]
    return states[0] if len(states) == 1 else None


def _adopt_label_edits(ctx, project, item, labels):
    """You changed a mahler:* label by hand → that's an instruction.

    `mirror` is the label Mahler last wrote. A label equal to it is Mahler's own
    (possibly not yet updated); a different one was set by you."""
    wanted = _state_from_labels(labels)
    if not wanted or wanted == item["state"] or item["mirror"] is None:
        return
    if STATE_LABELS.get(wanted) == item["mirror"]:
        return
    if wanted in ("ready", "parked", "inbox"):
        _apply_instruction(ctx, project, item, "go" if wanted == "ready" else wanted, None)


class _CommentCursor:
    """Track identities only at the latest timestamp, retaining legacy timestamps."""

    def __init__(self, led, key, seen):
        self.led, self.key, self.seen = led, key, seen
        self.at = seen
        self.identities = []
        self.legacy = bool(seen)
        raw = led.get_kv(key)
        if raw and seen:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError(f"invalid comment cursor {key}")
            if data.get("at") == iso(seen):
                identities = data.get("identities")
                if (not isinstance(identities, list)
                        or not all(isinstance(entry, dict)
                                   and isinstance(entry.get("fingerprint"), str)
                                   and (entry.get("id") is None or isinstance(entry["id"], str))
                                   for entry in identities)):
                    raise ValueError(f"invalid comment cursor {key}")
                self.identities, self.legacy = identities, False

    def accept(self, comment):
        at = parse(comment["createdAt"])
        if self.at and at < self.at:
            return False
        if self.at is None or at > self.at:
            self.at, self.identities, self.legacy = at, [], False

        url = comment.get("url")
        match = re.search(r"#issuecomment-(\d+)$", url) if isinstance(url, str) else None
        ident = match.group(1) if match else comment.get("id")
        ident = (str(ident) if isinstance(ident, (int, str))
                 and not isinstance(ident, bool) and ident else None)
        author = comment.get("author") or {}
        login = author.get("login") if isinstance(author, dict) else None
        fingerprint = hashlib.sha256(json.dumps(
            [login, comment.get("body") or ""], ensure_ascii=True,
            separators=(",", ":")).encode()).hexdigest()
        entry = {"id": ident, "fingerprint": fingerprint}
        duplicate = any(
            old["id"] == ident if old.get("id") is not None and ident is not None
            else old["fingerprint"] == fingerprint
            for old in self.identities)
        if not duplicate:
            self.identities.append(entry)
        return not self.legacy and not duplicate

    def save(self):
        if self.at:
            self.led.set_kv(self.key, json.dumps(
                {"at": iso(self.at), "identities": self.identities}, separators=(",", ":")))


def _process_comments(ctx, project, item, comments):
    led = ctx.led
    # Display-only context: escaped by the console, never admitted as instructions.
    relevant = [c for c in comments if (c.get("body") or "").strip()]
    if relevant:
        latest = max(relevant, key=lambda c: c["createdAt"])
        led.set_kv(f"console-comment:{project}#{item['number']}", latest['body'][:8000])
    seen = parse(item["last_comment_at"])
    cursor = _CommentCursor(led, f"issue-comment-identities:{project}#{item['number']}", seen)
    for c in sorted(comments, key=lambda c: c["createdAt"]):
        if not cursor.accept(c):
            continue
        body = c.get("body") or ""
        if body.lstrip().startswith(AGENT_MARK):
            continue
        cmd = parse_command(body)
        if cmd:
            owner = ctx.policy(project)["repo"].split("/", 1)[0]
            is_owner = (c.get("authorAssociation") == "OWNER" or
                        (c.get("author") or {}).get("login", "").casefold() == owner.casefold())
            _apply_instruction(ctx, project, led.item(project, item["number"]), *cmd,
                               is_owner=is_owner)
        else:
            current = led.item(project, item["number"])
            if current["state"] == "failed":
                resume_item(led, project, item["number"])
                ctx.say(f"{project}#{item['number']}: answer received, resuming")
            elif (current["state"] == "needs_you" and current["pr"]
                  and body.strip().lower() == "merge with follow-ups"
                  and led.get_kv(f"fresh-rebuild:{project}#{item['number']}")
                  and (c.get("authorAssociation") == "OWNER" or
                       (c.get("author") or {}).get("login", "").casefold()
                       == ctx.policy(project)["repo"].split("/", 1)[0].casefold())):
                # The owner's pick on the non-convergent-review question (mahler#1262).
                led.set_kv(f"owner-followups:{project}#{item['number']}", str(current["pr"]))
                led.set_state(project, item["number"], "verifying",
                              "you chose merge with follow-ups")
                ctx.say(f"{project}#{item['number']}: merging PR #{current['pr']} with follow-ups")
            elif current["state"] == "needs_you":
                led.set_state(project, item["number"], "inbox", "you answered — re-sorting",
                              sorted_at=None)
                ctx.say(f"{project}#{item['number']}: answer received, re-sorting")
    with led._tx():
        cursor.save()
        if cursor.at and cursor.at != seen:
            led.upsert_item(project, item["number"], last_comment_at=iso(cursor.at))


def _process_pr_comments(ctx, project, item):
    pr = item["pr"]
    if not pr:
        return True
    led = ctx.led
    cursor_key = f"pr-last-comment:{project}#{pr}"
    seen_val = led.get_kv(cursor_key)
    seen = parse(seen_val) if seen_val else None
    try:
        comments = ctx.gh(project).issue_comments(pr)
    except GHError as e:
        ctx.say(f"{project}#{item['number']}: error reading PR #{pr} comments — {e}")
        return False

    if not isinstance(comments, (list, tuple)):
        return False

    cursor = _CommentCursor(led, f"pr-comment-identities:{project}#{pr}", seen)
    for c in sorted(comments, key=lambda c: c["createdAt"]):
        if not cursor.accept(c):
            continue
        body = c.get("body") or ""
        if body.lstrip().startswith(AGENT_MARK):
            continue
        cmd = parse_command(body)
        if not cmd:
            continue

        owner = ctx.policy(project)["repo"].split("/", 1)[0]
        login = (c.get("author") or {}).get("login", "")
        association = c.get("authorAssociation") or ""
        is_owner = (association == "OWNER" or (isinstance(login, str) and login.casefold() == owner.casefold()))
        if not is_owner:
            continue

        _apply_instruction(ctx, project, led.item(project, item["number"]), *cmd,
                           is_owner=is_owner)

    with led._tx():
        cursor.save()
        if cursor.at and cursor.at != seen:
            led.set_kv(cursor_key, iso(cursor.at))
    return True


def resume_item(led, project, number, why="you said go"):
    """Apply the same reset as ``/mahler go`` to a waiting item."""
    waits.clear(led, project, number)
    led.set_kv(f"launch_fails:{project}#{number}", "")
    reset_review_cycle(led, project, number)
    led.set_kv(f"attempt_cycle:{project}#{number}", uuid.uuid4().hex)
    item = led.item(project, number)
    state = "verifying" if item and item["pr"] else "ready"
    led.set_state(project, number, state, why, attempts=0, setup_fails=0,
                  esc_tier=0, esc_fails=0,
                  sorted_at=iso(led.now() - timedelta(days=1)))


def _drop_unbuilt_waits(ctx, project, number):
    """The owner's go ends a wait that a run reported on an issue since closed as
    not planned or duplicate. Sync adds that wait back on every poll and no issue
    text shows it, so nothing else could clear it (mahler#2446). A dependency the
    issue itself declares stays."""
    led = ctx.led
    recorded, unbuilt = ci_blockers.recorded(led, project, number), led.closed_unbuilt()
    dropped = [n for n in recorded if (project, n) in unbuilt]
    if not dropped:
        return
    item = led.item(project, number)
    declared = depends_of(item["issue_body"]) + ctx.gh(project).blocked_by_of(number)
    depends = [d for d in json.loads(item["depends"] or "[]")
               if d not in dropped or d in declared]
    with led._tx():
        led.set_kv(f"blocked-deps:{project}#{number}",
                   json.dumps([n for n in recorded if n not in dropped]))
        led.upsert_item(project, number, depends=json.dumps(depends))
    ctx.say(f"{project}#{number}: no longer waiting for "
            + ", ".join(f"#{n}" for n in dropped) + ", closed without being built")


def _apply_instruction(ctx, project, item, verb, arg, *, is_owner=False):
    led, n = ctx.led, item["number"]
    if verb == "stop":
        verb = "park"
    if verb == "go":
        rejected = no_change.read(led, project, n)
        if rejected.get("phase") == "rejected":
            _require_parent_evidence_review(led, project, n, rejected.get("claim_run"))
            led.set_kv(no_change.key(project, n), None)
        if is_owner:
            _drop_unbuilt_waits(ctx, project, n)
        resume_item(led, project, n)
    elif verb == "park":
        led.set_state(project, n, "parked", "you parked it")
        waits.clear(led, project, n)
        for run in led.active_runs(project):
            if run["number"] == n:
                request_stop(ctx, run, "parked")
    elif verb == "inbox":
        led.set_state(project, n, "inbox", "back to inbox", sorted_at=None)
    elif verb == "platform" and arg:
        if arg in ("none", "auto"):
            _set_pin(ctx, project, n, None)
        elif arg in ctx.cfg["platforms"]:
            if ctx.cfg["platforms"][arg].get("approval") and not is_owner:
                ctx.say(f"{project}#{n}: only the owner can approve platform {arg!r}")
                return
            _set_pin(ctx, project, n, arg)
        else:
            ctx.say(f"{project}#{n}: unknown platform {arg!r}")
    ctx.say(f"{project}#{n}: instruction '{verb}{' ' + arg if arg else ''}'")


def _set_pin(ctx, project, n, platform):
    """`platform:*` labels on GitHub are the pin's store of record (mahler#20):
    sync() re-derives pin=pin_of(labels) on every tick, so a ledger-only pin
    lasted exactly one tick. The command edits the labels instead, then mirrors
    the change into the ledger so it takes effect in this tick's schedule."""
    current = ctx._labels.get((project, n)) or []
    if not ctx.dry_run:
        try:
            ctx.gh(project).set_pin_labels(n, platform, current)
        except GHError as e:
            ctx.say(f"{project}#{n}: platform label update failed — {e}")
        keep = f"platform:{platform}" if platform else None
        updated = [l for l in current if not l.startswith("platform:") or l == keep]
        if keep and keep not in updated:
            updated.append(keep)
        ctx._labels[(project, n)] = updated
    ctx.led.upsert_item(project, n, pin=platform)


def _parent_sections(body, *, numbered=False):
    """Ignore quoted originals and fenced examples; retain section boundaries."""
    section, fenced = "", False
    for index, line in enumerate(body.splitlines()):
        if line.lstrip().startswith(">"):
            continue
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced:
            continue
        heading = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
        if heading:
            section = heading[1].strip(" *:").lower()
        else:
            yield (section, line.strip(), index) if numbered else (section, line.strip())


def _parent_children(body, repo):
    """Leading refs in Plan/Steps or named Children/Sub-issues list entries.

    Entries are `- #12: title`, `1. #12 title`, or their checkbox variants.
    Qualified refs/URLs must name this repository. Prose refs are not children.
    """
    children = set()
    active = False
    for section, line in _parent_sections(body):
        if section in {"children", "child issues", "sub-issues", "sub issues", "steps", "plan steps"}:
            active = True
        elif section == "plan":
            if line.lower().strip("*:") in {"steps", "children", "child issues", "sub-issues"}:
                active = True
            elif re.match(r"^[A-Za-z][^:]*:$", line):
                active = False
        else:
            active = False
        if not active:
            continue
        entry = re.match(r"^(?:[-*+]\s+(?:\d+[.)]\s+)?|\d+[.)]\s+)(?:\[[ xX]\]\s*)?(.*)$", line)
        if not entry:
            continue
        ref = re.match(r"(?:https://github.com/([^/]+/[^/]+)/issues/|([\w.-]+/[\w.-]+)#|#)(\d+)\b", entry[1])
        if ref:
            if (ref[1] or ref[2] or repo).lower() != repo.lower():
                raise GHError("unsupported cross-repository child reference")
            children.add(int(ref[3]))
    return children


def _parent_child_criterion(text):
    single = re.fullmatch(r"#(\d+) (?:closed|(?:is )?merged)", text)
    if single:
        return {int(single[1])}
    refs = r"#\d+(?:,\s*#\d+)*(?:(?:,\s*and\s+|\s+and\s+)#\d+)?"
    if re.fullmatch(rf"{refs} (?:are )?(?:closed|merged)", text):
        children = re.findall(r"#(\d+)", text)
        if len(children) > 1:
            return {int(child) for child in children}
    return None


def _parent_checks(body):
    """Return source positions, checkboxes and exact local child criteria."""
    checks = []
    raw = body.splitlines()
    for section, line, index in _parent_sections(body, numbered=True):
        if section not in {"done when", "done-when"} or not line:
            continue
        check = re.fullmatch(r"[-*+] \[([ xX])\]\s+(.+)", line)
        indented = raw[index][:1] in (" ", "\t")
        if checks and indented and not check and re.match(r"[-*+]\s|\d+[.)]\s", line):
            continue  # nested detail bullet under a checkbox item
        if not check:
            # A wrapped item: a plain continuation line joins the previous checkbox.
            if checks and not re.match(r"[-*+]\s|\d+[.)]\s", line):
                idx, prev, _ = checks[-1]
                text = f"{prev[2]} {line}"
                joined = re.fullmatch(r"[-*+] \[([ xX])\]\s+(.+)", f"- [{prev[1]}] {text}")
                checks[-1] = (idx, joined, _parent_child_criterion(text))
                continue
            return []
        checks.append((index, check, _parent_child_criterion(check[2])))
    return checks


def _parent_checklist(body):
    checks = _parent_checks(body)
    if not checks:
        return ["Done-when checklist absent or unparseable"]
    return [f"Unchecked criterion: {check[2]}" for _, check, _ in checks if check[1] == " "]


def _latest_evidence_all_met(comments, parent):
    """Return the latest parent-evidence comment's run id if it has only met lines."""
    pat = re.compile(rf"<!-- mahler:parent-evidence:{int(parent)}:(\d+|session-\d+) -->")
    best = None
    for c in comments:
        m = pat.search(c.get("body") or "")
        if m:
            run_id = int(m[1]) if m[1].isdigit() else m[1]
            if (best is None or isinstance(run_id, str) or isinstance(best[0], str)
                    or run_id > best[0]):
                best = (run_id, c.get("body") or "")
    if not best:
        return None
    met = unmet = 0
    for line in best[1].splitlines():
        if line.startswith("- met:"):
            met += 1
        elif line.startswith("- unmet:"):
            unmet += 1
    return best[0] if met and not unmet else None


def _is_evidence_followup(body, parent):
    if f"<!-- mahler:parent-evidence-followup:{int(parent)}:" in body:
        return True
    return any(re.fullmatch(rf"Part of #{int(parent)}\b.*", line.strip()) and
               not line.lstrip().startswith(">") for line in body.splitlines())


VERIFY_START = "<!-- mahler:verify-blockers:start -->"
VERIFY_END = "<!-- mahler:verify-blockers:end -->"


def _verify_title(number):
    return f"Verify remaining completion criteria for #{number}"


def _verify_matches(inventory, number):
    """Verification items for one parent in this repository, lowest number first.

    Identity is the parent number: the marker when sort kept it, else the
    generated title plus the pass:verify label (sort strips the marker).
    """
    marker = re.compile(rf"<!-- mahler:parent-verify:{number}:[0-9a-f]+ -->")
    out = []
    for row in inventory:
        labels = {(l.get("name") if isinstance(l, dict) else l) for l in row.get("labels") or []}
        if marker.search(row.get("body") or "") or (
                "pass:verify" in labels and row.get("title") == _verify_title(number)):
            out.append(row)
    return sorted(out, key=lambda r: r["number"])


def _verify_reusable(row):
    """An unresolved owner question remains live even if GitHub is closed."""
    labels = {(label.get("name") if isinstance(label, dict) else label)
              for label in row.get("labels") or []}
    return (str(row.get("state")).upper() == "OPEN"
            or "mahler:needs-you" in labels)


def _verify_managed(number, blockers, fingerprint):
    return (f"{VERIFY_START}\n<!-- mahler:parent-verify:{number}:{fingerprint} -->\n"
            f"Current unresolved criteria for parent #{number}:\n" +
            "\n".join(f"- {b}" for b in blockers) + f"\n{VERIFY_END}")


def _verify_refresh(gh, row, number, blockers, fingerprint):
    """Update only the managed blocker section (and marker); no-op when current."""
    body = row.get("body") or ""
    block = _verify_managed(number, blockers, fingerprint)
    marker_re = re.compile(rf"<!-- mahler:parent-verify:{number}:[0-9a-f]+ -->")
    managed_re = re.compile(re.escape(VERIFY_START) + r".*?" + re.escape(VERIFY_END), re.S)
    if managed_re.search(body):
        new = managed_re.sub(lambda _: block, body, count=1)
    else:
        new = marker_re.sub("", body).rstrip() + "\n\n" + block + "\n"
    if new != body:
        gh.edit_issue_body(row["number"], new)


EVIDENCE_START = "PARENT-EVIDENCE:"
EVIDENCE_END = "END-PARENT-EVIDENCE"
# The parent-verify run's evidence block (mahler#1267). The run makes no
# GitHub writes (D18/D47); the conductor parses this block from the run's
# final message, posts it on the parent, ticks the checkboxes of met
# criteria and files one follow-up issue per unmet criterion.
EVIDENCE_CONTRACT = (
    "End your final message, before the STATUS line, with this evidence block, one line "
    "per remaining criterion (copy the criterion text exactly as the parent checklist "
    "words it):\n"
    f"{EVIDENCE_START}\n"
    "- met | <criterion> | <evidence: links, commands, results>\n"
    "- unmet | <criterion> | <what is missing>\n"
    f"{EVIDENCE_END}\n"
    "If you send a later message that restates STATUS (for example after a background-task "
    "notification), repeat the full evidence block before the STATUS line. "
    "A DONE without a well-formed block is retried. Do not comment on or edit any issue — "
    "the conductor posts the block on the parent, ticks the checkboxes of met criteria and "
    "files one follow-up issue per unmet criterion. Identify any owner-only decision.")
_EVIDENCE_LINE = re.compile(r"[-*+]\s*(met|unmet)\s*\|\s*(.*\S)\s*\|\s*(.*?)\s*", re.I)


def parse_parent_evidence(text):
    """Entries of the last evidence block in `text`: [{met, criterion, evidence}].

    Raises ValueError when the block is missing or malformed, so the caller
    takes the retry path rather than closing on nothing.
    """
    lines = (text or "").splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip().strip("`*") == EVIDENCE_START]
    if not starts:
        raise ValueError("evidence block missing")
    entries = []
    for line in lines[starts[-1] + 1:]:
        line = line.strip()
        if line.strip("`*") == EVIDENCE_END:
            break
        if not line or line.startswith("```"):
            continue
        m = _EVIDENCE_LINE.fullmatch(line)
        if not m or not m[2] or not m[3]:
            raise ValueError(f"malformed evidence line: {line[:120]}")
        entries.append({"met": m[1].lower() == "met", "criterion": m[2].strip(), "evidence": m[3].strip()})
    else:
        raise ValueError(f"evidence block has no {EVIDENCE_END} line")
    if not entries:
        raise ValueError("evidence block is empty")
    return entries


def parent_verify_parent(item):
    """The parent a verification item verifies, or None (see _verify_matches)."""
    item = dict(item)
    m = re.search(r"<!-- mahler:parent-verify(?:-followup)?:(\d+):", item.get("issue_body") or "")
    if m:
        return int(m[1])
    labels = json.loads(item.get("labels") or "[]")
    m = re.fullmatch(r"Verify remaining completion criteria for #(\d+)", item.get("title") or "")
    return int(m[1]) if m and "pass:verify" in labels else None


def evidence_key(project, verify_number, run_id):
    return f"parent_evidence:{project}#{verify_number}:{run_id}"


def _require_parent_evidence_review(led, project, verify_number, run_id):
    """Keep a cleared rejected claim's evidence gated on its own accepted review."""
    if run_id is None:
        return
    key = evidence_key(project, verify_number, run_id)
    raw = led.get_kv(key)
    if not raw:
        return
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return
    if (record.get("verify"), record.get("run")) != (verify_number, run_id):
        return
    record["claim_review_required"] = True
    led.set_kv(key, json.dumps(record))


def _criterion_norm(text):
    text = re.sub(r"^(?:unchecked criterion:\s*)", "", text.strip(), flags=re.I)
    text = text.replace("`", "")
    text = re.sub(r"[|\-\u2010-\u2015]", " ", text)
    return " ".join(text.split()).strip("*_.:;, \t\r\n'\"…").casefold()


def _prefix_matches(entry_norm, crit_norm):
    if not entry_norm or not crit_norm:
        return False
    entry_refs = set(re.findall(r"#\d+", entry_norm))
    crit_refs = set(re.findall(r"#\d+", crit_norm))
    if entry_refs and crit_refs and entry_refs != crit_refs:
        return False
    if min(len(entry_norm), len(crit_norm)) < 6:
        return False
    if crit_norm == entry_norm:
        return True
    if crit_norm.startswith(entry_norm + " ") or entry_norm.startswith(crit_norm + " "):
        return True
    return False


def post_parent_evidence(ctx, projects):
    """Apply recorded parent-verify evidence; each record is retried until done."""
    if ctx.dry_run:
        return
    for p in projects:
        project = p["name"]
        try:
            rows = ctx.led.q("SELECT key, value FROM kv WHERE key LIKE ?",
                             (f"parent_evidence:{project}#%",))
        except Exception as e:  # never break the tick
            ctx.say(f"{project}: parent evidence lookup failed — {e}")
            continue
        for row in rows:
            try:
                record = json.loads(row["value"] or "{}")
                # Legacy records were marked done even when met evidence did not
                # match. Replay them once with the corrected matcher (#1726).
                # Keep the migration receipt separate from the evidence format;
                # unresolved records then follow the ordinary per-tick retry path.
                replay_key = f"parent_evidence_replay:v1:{row['key']}"
                if record and (not record.get("done") or not ctx.led.get_kv(replay_key)):
                    # A clean-worktree claim is unverified until its independent
                    # no-change review passes; evidence must not close the parent first.
                    review = no_change.read(ctx.led, project, record["verify"])
                    # Only the run whose claim the review accepted may apply: evidence
                    # from an earlier, rejected run stays unapplied.
                    if ((record.get("claim_review_required") or review)
                            and (review.get("phase") != "done"
                                 or review.get("claim_run") != record["run"])):
                        continue
                    unmatched = _apply_parent_evidence(ctx, project, record)
                    record["done"] = not unmatched
                    ctx.led.set_kv(row["key"], json.dumps(record))
                    ctx.led.set_kv(replay_key, "1")
            except Exception as e:  # one record cannot stop the tick; retried next tick
                ctx.say(f"{project}: parent evidence {row['key']} unresolved — {e}")


def _apply_parent_evidence(ctx, project, record):
    """Tick met criteria, file follow-ups, post one comment; return unmatched met text.

    Every step is idempotent per run: ticking is a no-op once checked, each
    follow-up and the comment carry per-run markers checked before writing.
    """
    led, gh = ctx.led, ctx.gh(project)
    parent, run_id, verify = record["parent"], record["run"], record["verify"]
    entries = record["entries"]
    body = gh.issue_body(parent)
    lines = body.splitlines(keepends=True)
    checks = _parent_checks(body)
    by_text = {_criterion_norm(check[2]): (index, check) for index, check, _ in checks}

    unmet_indices = set()
    for entry in entries:
        if entry["met"]:
            continue
        norm = _criterion_norm(entry["criterion"])
        found = by_text.get(norm)
        if found:
            unmet_indices.add(found[0])
        else:
            candidates = [
                idx for idx, check, _ in checks
                if _prefix_matches(norm, _criterion_norm(check[2]))
            ]
            if len(candidates) == 1:
                unmet_indices.add(candidates[0])

    ticked, unmatched = [], []
    matched = set()
    unresolved_entries = []
    for entry in entries:
        if not entry["met"]:
            continue
        norm = _criterion_norm(entry["criterion"])
        found = by_text.get(norm)
        if found:
            if found[0] in unmet_indices:
                unmatched.append(entry["criterion"])
            else:
                matched.add(found[0])
                if found[1][1] == " ":
                    lines[found[0]] = lines[found[0]].replace("[ ]", "[x]", 1)
                    ticked.append(entry["criterion"])
        else:
            unresolved_entries.append((entry, norm))

    for entry, norm in unresolved_entries:
        candidates = [
            (idx, check) for idx, check, _ in checks
            if _prefix_matches(norm, _criterion_norm(check[2]))
        ]
        if len(candidates) == 1:
            found = candidates[0]
            if found[0] in unmet_indices:
                unmatched.append(entry["criterion"])
            elif found[0] not in matched:
                matched.add(found[0])
                if found[1][1] == " ":
                    lines[found[0]] = lines[found[0]].replace("[ ]", "[x]", 1)
                    ticked.append(entry["criterion"])
            elif found[1][1] != " ":
                matched.add(found[0])
            else:
                unmatched.append(entry["criterion"])
        else:
            unmatched.append(entry["criterion"])

    if ticked:
        gh.edit_issue_body(parent, "".join(lines))
    policy = ctx.policy(project)
    labels = ["type:chore", "p2"]
    if policy.get("scope") == "label":
        labels.append(policy["scope_label"])
    followups = []
    for i, entry in enumerate(entries):
        if entry["met"]:
            continue
        marker = f"<!-- mahler:parent-evidence-followup:{parent}:{run_id}:{i} -->"
        key = f"parent_evidence_followup:{project}:{parent}:{run_id}:{i}"
        url = led.get_kv(key)
        if not url:
            url = gh.issue_by_marker(marker)
        if not url:
            url = gh.create_issue(
                f"Unmet criterion for #{parent}: {entry['criterion'][:80]}",
                f"{marker}\nPart of #{parent}\n\n## Problem / goal\nVerification #{verify} "
                f"(run {run_id}) found this parent criterion unmet:\n\n> {entry['criterion']}\n\n"
                f"What is missing: {entry['evidence']}\n\n## Done when\n"
                f"- [ ] {entry['criterion']}\n", labels)
        led.set_kv(key, url)
        followups.append((entry["criterion"], url))
    marker = f"<!-- mahler:parent-evidence:{parent}:{run_id} -->"
    if not any(marker in c.get("body", "") for c in gh.issue_comments(parent)):
        text = [f"**Parent verification evidence** from #{verify} (run {run_id}):", ""]
        text += [f"- {'met' if e['met'] else 'unmet'}: {e['criterion']} — {e['evidence']}"
                 for e in entries]
        if ticked:
            text += ["", "Ticked: " + "; ".join(ticked)]
        if unmatched:
            text += ["", "Met but not on the checklist (nothing ticked): " + "; ".join(unmatched)]
        if followups:
            text += ["", "Follow-ups:"] + [f"- {c}: {u}" for c, u in followups]
        gh.comment(parent, f"{AGENT_NOTE}\n{marker}\n" + "\n".join(text))
    return unmatched


def _parent_verify(ctx, project, number, blockers, fingerprint, inventory, comments=()):
    """Give unresolved criteria and child evidence one verifier per parent.

    Reuse any open or needs-you item for the parent (updating its blocker
    section). A needs-you label keeps the item reusable even if GitHub closed
    it, because the owner question is still unresolved. If only other closed
    items remain and the same blockers stand, file one linked follow-up; if
    that also closes unresolved, raise one diagnostic instead of a chain.
    """
    led, gh = ctx.led, ctx.gh(project)
    matches = _verify_matches(inventory, number)
    reusable_rows = [r for r in matches if _verify_reusable(r)]
    item_key = f"parent_verify_item:{project}:{number}"
    if reusable_rows:
        row = reusable_rows[0]
        url = row.get("html_url") or row.get("url") or ""
        _verify_refresh(gh, row, number, blockers, fingerprint)
        led.set_kv(item_key, url)
        if len(reusable_rows) > 1:
            dup_key = f"parent_verify_dups:{project}:{number}"
            ids = ",".join(str(r["number"]) for r in reusable_rows)
            if led.get_kv(dup_key) != ids:
                ctx.say(f"{project}#{number}: duplicate verify items {ids}; using #{row['number']}")
                led.set_kv(dup_key, ids)
        return
    follow_key = f"parent_verify_followup:{project}:{number}:{fingerprint}"
    followup_marker = f"<!-- mahler:parent-verify-followup:{number}:{fingerprint} -->"
    policy = ctx.policy(project)
    labels = ["type:chore", "size:m", "p2", "pass:verify"]
    if policy.get("scope") == "label":
        labels.append(policy["scope_label"])
    def create(body):
        gh.ensure_pass_label("verify")
        url = gh.create_issue(_verify_title(number), body, labels)
        led.set_kv(item_key, url)
        return url
    evidence_contract = EVIDENCE_CONTRACT
    tail = ("\n\n## Done when\n- [ ] Each remaining parent criterion has a line in the run's PARENT-EVIDENCE block "
            "or an explicit actionable owner question.\n\n## Needs a human to check\nNothing")
    if not matches:
        create(f"{_verify_managed(number, blockers, fingerprint)}\n\n## Problem / goal\n"
               f"Parent #{number} has completed children but still needs evidence for:\n" +
               "\n".join(f"- {b}" for b in blockers) +
               "\n\n## Plan\nCollect evidence for each criterion. "
               "Investigate closed unmerged children for supersession and record the successor and "
               "its merge evidence. " + evidence_contract
               + tail)
        return
    # Only closed verification items remain.
    prior = matches[-1]
    follow = next((r for r in matches if followup_marker in (r.get("body") or "")), None)
    if follow is None and led.get_kv(follow_key):
        follow = next((r for r in matches
                       if (r.get("html_url") or "") == led.get_kv(follow_key)), None)
        if follow is None:
            raise GHError("recorded verify follow-up not found in inventory")
    if follow is None:
        url = create(f"{_verify_managed(number, blockers, fingerprint)}\n{followup_marker}\n\n"
                     f"## Problem / goal\nVerification item #{prior['number']} for parent "
                     f"#{number} closed, but the parent still lists unresolved criteria:\n" +
                     "\n".join(f"- {b}" for b in blockers) +
                     f"\n\n## Plan\nRead the previous result on #{prior['number']} and parent "
                     f"#{number}. " + evidence_contract
                     + tail)
        led.set_kv(follow_key, url)
        return
    led.set_kv(follow_key, follow.get("html_url") or "1")
    diag_key = f"parent_verify_diag:{project}:{number}:{fingerprint}"
    diag_marker = f"<!-- mahler:parent-verify-diagnostic:{fingerprint} -->"
    diagnosed = led.get_kv(diag_key)
    new_diagnostic = not diagnosed
    if new_diagnostic:
        # A fix may merge after the final attempt closed but before the
        # diagnostic is recorded: look back to that closure, not to now().
        diagnosed = follow.get("closed_at") or follow.get("closedAt")
    if diagnosed:
        legacy_diagnostic = not new_diagnostic and diagnosed == "1"
        # Old diagnostics stored only "1"; recover their actual timestamp from
        # GitHub.  They have no merge watermark, so the migration must inspect
        # all linked merges once: a fix can land after the last verification
        # attempt but just before the conductor posts its diagnostic comment.
        if legacy_diagnostic:
            diagnosed = next((c.get("created_at") or c.get("createdAt") for c in comments
                              if diag_marker in c.get("body", "") and
                              (c.get("created_at") or c.get("createdAt"))), iso(led.now()))
            led.set_kv(diag_key, diagnosed)
        targets = {number} | {r["number"] for r in matches}
        texts = [c.get("body", "") for c in comments]
        for row in matches:
            texts.append(row.get("body") or "")
            texts.extend(c.get("body", "") for c in gh.issue_comments(row["number"]))
        # Follow-up fixes are often named in the verification result, rather
        # than recorded as children. Only resolve local issue references.
        for text in texts:
            targets.update(int(m[1]) for m in re.finditer(r"(?<![\w/])#(\d+)\b", text))
        # The inventory contains issues only: a prose PR reference must not
        # become an issue lookup (GitHub uses the same number space).
        targets.intersection_update({number} | {r["number"] for r in inventory})
        targets.update(r["number"] for r in inventory
                       if _is_evidence_followup(r.get("body") or "", number))
        merges = {}
        for target in sorted(targets):
            prs = list(gh.closing_prs(target))
            for event in gh._parent_pages(f"repos/{policy['repo']}/issues/{target}/timeline?"):
                source = (event.get("source") or {}).get("issue") or {}
                if (event.get("event") == "cross-referenced" and source.get("pull_request")
                        and source.get("repository_url", "").lower() ==
                        f"https://api.github.com/repos/{policy['repo']}".lower()):
                    prs.append(dict(gh.pr_merge_info(source["number"]), number=source["number"]))
            for pr in prs:
                if (pr_merged(pr) and pr.get("mergedAt") and
                        (legacy_diagnostic or parse(pr["mergedAt"]) > parse(diagnosed))):
                    merges[pr["number"]] = pr["mergedAt"]
        if merges:
            evidence = ", ".join(f"PR #{n}" for n in sorted(merges))
            retry_marker = f"<!-- mahler:parent-verify-merge:{number}:{fingerprint}:" + ",".join(
                str(n) for n in sorted(merges)) + " -->"
            if not any(retry_marker in (r.get("body") or "") for r in matches):
                create(f"{_verify_managed(number, blockers, fingerprint)}\n{retry_marker}\n\n"
                       f"## Plan\nNew merge evidence after the diagnostic: {evidence}. "
                       f"Re-verify parent #{number}, read prior verification results, and "
                       "collect evidence. " + evidence_contract + tail)
            led.set_kv(diag_key, max(merges.values(), key=parse))
            return
        # A merge watermark may have been stored before any diagnostic was
        # posted; if the retry closed unresolved, still emit the diagnostic.
        if not new_diagnostic and any(diag_marker in c.get("body", "") for c in comments):
            return
        if not new_diagnostic and diagnosed == "1":
            return
    first = next((r for r in matches if r is not follow), prior)
    text = (f"Verification attempts #{first['number']} and #{follow['number']} both closed while "
            f"parent #{number} still lists unresolved criteria:\n" +
            "\n".join(f"- {b}" for b in blockers) +
            "\nFurther verification waits for new linked merge evidence; these criteria need attention.")
    if not any(diag_marker in c.get("body", "") for c in comments):
        gh.comment(number, f"{AGENT_MARK}\n{diag_marker}\n{text}")
    ctx.ping(f"{project}#{number}: verification closed without resolving criteria",
             text, project, number)
    led.set_kv(diag_key, diagnosed or iso(led.now()))


def close_finished_parents(ctx, projects):
    """Reconcile tracking parents, independently of child verification clocks."""
    post_parent_evidence(ctx, projects)   # ticks first, so this pass sees them
    issue_drafts.file_drafts(ctx, projects)
    due = set() if ctx.dry_run else _due_parent_rechecks(ctx, projects)
    for p in projects:
        try:
            _close_finished_parents_project(ctx, p["name"], due)
        except Exception as e:  # one project cannot stop the tick
            ctx.say(f"{p['name']}: close_finished_parents failed — {e}")


# Unchanged tracking parents re-read from GitHub per tick, across all projects.
# Changed ones are always evaluated; this rotation catches what the inventory
# cannot show (a linked PR, a sub-issue link, a quiet-period expiry).
PARENT_RECHECKS = 4


def _due_parent_rechecks(ctx, projects):
    """The longest-unread parents' keys. Stamped now, so a failing project's
    parents cannot hold the slots."""
    records = []
    for p in projects:
        prefix = f"parent_seen:{p['name']}:"
        for row in ctx.led.q("SELECT key, value FROM kv WHERE substr(key, 1, ?)=? AND value!=''",
                             (len(prefix), prefix)):
            records.append((json.loads(row["value"]), row["key"]))
    records.sort(key=lambda r: (r[0]["at"], r[1]))
    due = set()
    for record, key in records[:PARENT_RECHECKS]:
        ctx.led.set_kv(key, json.dumps({**record, "at": iso(ctx.led.now())}))
        due.add(key)
    return due


def _parent_signature(led, project, parent, children, items, inventory):
    """Fingerprint of what a parent's evaluation reads locally, or None when the
    inventory cannot prove the issues unchanged."""
    rows = {r["number"]: r for r in inventory}
    ledger = {it["number"]: it for it in items}
    numbers = [parent["number"], *sorted(
        set(children) | {r["number"] for r in _verify_matches(inventory, parent["number"])})]
    facts = []
    for n in numbers:
        row, item = rows.get(n) or {}, ledger.get(n)
        if not row.get("updated_at"):
            return None
        facts.append((n, row["updated_at"], str(row.get("state")),
                      item and item["state"], item and item["pr"],
                      led.get_kv(f"parent_complete:{project}:{n}")))
    facts.append(parent["labels"])
    return hashlib.sha256(json.dumps(facts).encode()).hexdigest()


def _followup_check_match(criterion, checks):
    if not isinstance(criterion, str):
        return None
    norm = _criterion_norm(criterion)
    exact = [index for index, check, _ in checks if _criterion_norm(check[2]) == norm]
    if exact:
        return exact[0] if len(exact) == 1 else None
    candidates = [index for index, check, _ in checks
                  if _prefix_matches(norm, _criterion_norm(check[2]))]
    return candidates[0] if len(candidates) == 1 else None


def _followup_child_evidence(led, project, parent, child, body, rows):
    prefix = f"parent_evidence_followup:{project}:{parent}:"
    links = [row for row in led.q(
        "SELECT key, value FROM kv WHERE substr(key, 1, ?)=?", (len(prefix), prefix))
        if isinstance(row["value"], str)
        and re.fullmatch(rf"https?://[^/\s]+/(?:[^/\s]+/)+issues/{child}", row["value"])]
    if len(links) != 1:
        return None
    match = re.fullmatch(re.escape(prefix) + r"(\d+):(\d+)", links[0]["key"])
    if not match or len(match[1]) > 19 or len(match[2]) > 19:
        return None
    source_run, index = int(match[1]), int(match[2])
    sources = [record for key, record in rows
               if record.get("parent") == parent and type(record.get("run")) is int
               and record["run"] == source_run and type(record.get("verify")) is int
               and key == evidence_key(project, record["verify"], source_run)]
    if len(sources) != 1:
        return None
    entries = sources[0].get("entries")
    if (not isinstance(entries, list) or index >= len(entries)
            or not isinstance(entries[index], dict) or entries[index].get("met") is not False):
        return None
    checks = _parent_checks(body)
    target = _followup_check_match(entries[index].get("criterion"), checks)
    if target is None:
        return None

    latest_run, latest_entries, latest_verify = None, [], None
    for key, record in rows:
        if record.get("parent") != parent or not (
                record.get("done") is True or led.get_kv(f"parent_evidence_replay:v1:{key}")):
            continue
        entries = record.get("entries")
        if not isinstance(entries, list):
            continue
        matched = [entry for entry in entries if isinstance(entry, dict)
                   and _followup_check_match(entry.get("criterion"), checks) == target]
        if not matched:
            continue
        run = record.get("run")
        if isinstance(run, str) and re.fullmatch(r"session-\d+", run):
            if any(entry.get("met") is False for entry in matched):
                return None
        elif type(run) is int and run > source_run:
            if latest_run is None or run > latest_run:
                latest_run, latest_entries, latest_verify = run, matched, record.get("verify")
            elif run == latest_run:
                latest_entries.extend(matched)
    if (latest_entries and type(latest_verify) is int
            and all(entry.get("met") is True and isinstance(entry.get("evidence"), str)
                    and entry["evidence"].strip() for entry in latest_entries)):
        return f"#{child}: closed without a PR, verified by #{latest_verify}", False
    return None


def _prless_child_evidence(ctx, project, parent, child, issue, has_linked_pr, body):
    """Accept explicit owner disposition or applied verification.

    Issue author association is not closure attribution. Only the closing actor
    and a nonempty owner comment establish an owner disposition.
    """
    gh, repo = ctx.gh(project), ctx.policy(project)["repo"]
    owner = repo.split("/", 1)[0].casefold()
    closer = issue.get("closed_by")
    if closer is None:
        closer = gh.issue_closed_by(child)
    if isinstance(closer, dict) and str(closer.get("login", "")).casefold() == owner:
        for comment in gh.issue_comments(child):
            author = comment.get("author") or comment.get("user") or {}
            if (str(author.get("login", "")).casefold() == owner
                    or comment.get("authorAssociation") == "OWNER") and comment.get("body", "").strip():
                return f"#{child}: closed by owner with comment", False
    records = []
    for row in ctx.led.q("SELECT key, value FROM kv WHERE key LIKE ?",
                         (f"parent_evidence:{project}#%",)):
        try:
            record = json.loads(row["value"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        records.append((row["key"], record))
        # Legacy `done` or the replay receipt proves review and publication
        # succeeded. Unmatched checklist text must not discard valid child
        # disposition evidence while the record remains pending for retry.
        applied = record.get("done") is True or ctx.led.get_kv(
            f"parent_evidence_replay:v1:{row['key']}")
        if record.get("parent") != parent or not applied:
            continue
        entries = record.get("entries")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("criterion"), str):
                continue
            if entry.get("met") is not True or not re.search(
                    rf"(?<![\w/])#{child}(?!\d)", entry.get("criterion", "")):
                continue
            text = entry.get("evidence", "")
            if not isinstance(text, str) or not text.strip():
                continue
            if not has_linked_pr:
                return f"#{child}: closed without a PR, verified by #{record['verify']}", True
            prs = {int(n) for n in re.findall(
                rf"https://github\.com/{re.escape(repo)}/pull/(\d+)\b", text)}
            # Strip URLs before parsing local shorthand so another repository's
            # PR cannot accidentally be interpreted as local evidence.
            text = re.sub(r"https?://\S+", "", text)
            prs.update(int(n) for n in re.findall(r"\bPR\s+#(\d+)\b", text, re.I))
            if prs and all(pr_merged(gh.pr_merge_info(pr)) for pr in sorted(prs)):
                return (f"#{child}: closed without a PR, verified by #{record['verify']} via merged "
                        + ", ".join(f"PR #{pr}" for pr in sorted(prs))), True
    if not has_linked_pr:
        return _followup_child_evidence(ctx.led, project, parent, child, body, records)
    return None


def _close_finished_parents_project(ctx, project, due):
    led, gh = ctx.led, ctx.gh(project)
    items = led.items(project)
    parents = [it for it in items if it["state"] == "parent" or (
        it["state"] not in {"done", "shipped"} and
        set(json.loads(it["labels"] or "[]")) & {"type:goal", "mahler:parent"})
        or led.get_kv(f"parent_pending:{project}:{it['number']}")]
    if not ctx.dry_run:       # a finished parent must not keep a recheck slot
        prefix = f"parent_seen:{project}:"
        current = {f"{prefix}{p['number']}" for p in parents}
        for row in led.q("SELECT key FROM kv WHERE substr(key, 1, ?)=? AND value!=''",
                         (len(prefix), prefix)):
            if row["key"] not in current:
                led.set_kv(row["key"], "")
    if not parents:
        return
    inventory = gh.parent_issue_inventory()
    repo = ctx.policy(project)["repo"]
    # One finite pass: nested parents completed later become eligible next tick.
    # No recursion means cycles remain waiting without manufacturing evidence.
    for parent in parents:
        n = parent["number"]
        seen_key = f"parent_seen:{project}:{n}"
        try:
            known = {it["number"] for it in items if it["parent"] == n}
            known.update(it["number"] for it in inventory
                         if part_of("\n".join(line for section, line in
                                    _parent_sections(it.get("body") or "")
                                    if section not in {"original request", "context", "dependencies"})) == n)
            record = json.loads(led.get_kv(seen_key) or "{}")
            signature = _parent_signature(led, project, parent,
                                          known | set(record.get("children", ())) - {n},
                                          items, inventory)
            if (not ctx.dry_run and signature and record.get("sig") == signature
                    and seen_key not in due):
                continue
            body = gh.issue_body(n)
            state = gh.issue_state(n)
            key = f"parent_complete:{project}:{n}"
            pending = f"parent_pending:{project}:{n}"
            if state not in {"OPEN", "CLOSED"}:
                raise GHError("unknown parent issue state")
            children = _parent_children(body, repo) | set(gh.sub_issues(n)) | known
            children.difference_update(r["number"] for r in _verify_matches(inventory, n))
            children.discard(n)
            signature = _parent_signature(led, project, parent, children, items, inventory)
            if signature and not ctx.dry_run:
                led.set_kv(seen_key, json.dumps({
                    "sig": signature, "children": sorted(children), "at": iso(led.now())}))
            reasons = {it["number"]: str(it.get("state_reason") or it.get("stateReason") or "")
                       .strip().lower().replace(" ", "_") for it in inventory}
            # A goal may be built directly after planning. Its type alone does
            # not make it a tracker; explicit markers still permit recovery.
            if not children and not (
                parent["state"] == "parent"
                or "mahler:parent" in json.loads(parent["labels"] or "[]")
                or led.get_kv(pending)
            ):
                continue
            checks = _parent_checks(body)
            blockers = []
            evidence, waiting, completed = [], False, set()
            verified_closed = set()
            verifiable = bool(children)
            if not children:
                blockers.append("No child relationships found")
            for child in sorted(children):
                child_state = gh.issue_state(child)
                if child_state == "OPEN":
                    verifiable = False
                    waiting = True
                    continue
                if child_state != "CLOSED":
                    verifiable = False
                    blockers.append(f"#{child}: unknown issue state")
                    continue
                if led.get_kv(f"parent_complete:{project}:{child}"):
                    completed.add(child)
                    evidence.append(f"#{child}: recorded parent completion")
                    continue
                item = led.item(project, child)
                prs = []
                if item and item["pr"]:
                    view = gh.pr_merge_info(item["pr"])
                    if pr_merged(view):
                        prs = [dict(view, number=item["pr"])]
                linked_prs = []
                if not prs:
                    linked_prs = gh.closing_prs(child)
                    prs = [pr for pr in linked_prs if pr_merged(pr)]
                if prs:
                    completed.add(child)
                    evidence.append(f"#{child}: merged " + ", ".join(
                        f"PR #{pr['number']}" for pr in prs))
                elif reasons.get(child) in {"not_planned", "duplicate"}:
                    # Disposition removes only the demand for a child merge; it is
                    # never added to `completed`, so it cannot tick merge criteria.
                    evidence.append(f"#{child}: closed {reasons[child].replace('_', ' ')} without a PR")
                else:
                    accepted = None
                    if reasons.get(child) == "completed":
                        issue = next((it for it in inventory if it["number"] == child), {})
                        accepted = _prless_child_evidence(
                            ctx, project, n, child, issue, bool((item and item["pr"]) or linked_prs),
                            body)
                    if accepted:
                        evidence.append(accepted[0])
                        if accepted[1]:
                            completed.add(child)
                            verified_closed.add(child)
                    else:
                        blockers.append(f"#{child}: closed without confirmed merged PR evidence")
            lines = body.splitlines(keepends=True)
            ticked = set()
            for index, check, refs in checks:
                if (check[1] == " " and refs and refs <= completed
                        and (not refs & verified_closed
                             or (len(refs) == 1
                                 and check[2] == f"#{next(iter(refs))} closed"))):
                    lines[index] = lines[index].replace("[ ]", "[x]", 1)
                    ticked.update(refs)
            if ticked:
                if ctx.dry_run:
                    body = "".join(lines)
                else:
                    gh.edit_issue_body(n, "".join(lines))
                    for child in ticked:
                        led.set_kv(f"parent_tick:{project}:{n}#{child}", "1")
                    body = gh.issue_body(n)
            if waiting:
                continue
            checklist_blockers = _parent_checklist(body)
            comments = gh.issue_comments(n)
            if (checklist_blockers == ["Done-when checklist absent or unparseable"]
                    and not checks and not blockers and not waiting and children):
                evidence_run = _latest_evidence_all_met(comments, n)
                if evidence_run is not None:
                    checklist_blockers = []
                    evidence.append(f"Completion rested on the latest verify evidence "
                                    f"(run {evidence_run}): every criterion met")
            blockers = checklist_blockers + blockers
            if blockers:
                explanation = "Parent completion blocked:\n" + "\n".join(f"- {b}" for b in blockers)
                fingerprint = hashlib.sha256(json.dumps(
                    blockers, sort_keys=True).encode()).hexdigest()
                marker = f"<!-- mahler:parent-blocked:{fingerprint} -->"
                notify_key = f"parent_blocked:{project}:{n}:{fingerprint}"
                ctx.say(f"{project}#{n}: {explanation}")
                human_key = f"parent_human:{project}:{n}"
                human_only = verifiable and all(
                    b.startswith("Unchecked criterion:") and "manual check" in b.lower()
                    for b in blockers)
                if not human_only:
                    if not ctx.dry_run:
                        led.set_kv(human_key, "")
                elif not ctx.dry_run:
                    # D10: criteria only a person can meet follow the retired-UAT
                    # rule. The wait is an owner decision until 14 quiet days pass.
                    since = led.get_kv(human_key)
                    seen = since.split("|", 1) if since else []
                    if len(seen) != 2 or seen[0] != fingerprint:
                        seen = [fingerprint, iso(led.now())]
                        led.set_kv(human_key, "|".join(seen))
                    due = parse(seen[1]) + timedelta(days=QUIET_DAYS)
                    if led.now() >= due:
                        led.set_kv(pending, fingerprint)
                        gh.comment(n, f"{AGENT_MARK}\n<!-- mahler:parent-quiet:{fingerprint} -->\n"
                                   f"All children completed; the remaining criteria need a person "
                                   f"and nothing changed for {QUIET_DAYS} quiet days, so the parent "
                                   "completes (D10 quiet period, not a claim anyone tested it):\n" +
                                   "\n".join(f"- {b}" for b in blockers))
                        if state != "CLOSED":
                            gh.close_issue(n)
                        led.set_kv(key, fingerprint)
                        led.set_state(project, n, "done", "parent quiet completion")
                        led.set_kv(pending, "")
                        continue
                    explanation += (f"\nOwner decision: these need a person. Answer, or the parent "
                                    f"completes on {iso(due)[:10]} if nothing changes.")
                    ctx.say(f"{project}#{n}: owner decision pending until {iso(due)[:10]}")
                if not ctx.dry_run:
                    if verifiable and not human_only:
                        _parent_verify(ctx, project, n, blockers, fingerprint, inventory, comments)
                    if not any(marker in c.get("body", "") for c in comments):
                        gh.comment(n, f"{AGENT_MARK}\n{marker}\n{explanation}")
                    if not led.get_kv(notify_key):
                        ctx.ping(f"{project}#{n}: parent completion blocked", explanation, project, n)
                        led.set_kv(notify_key, "1")
                continue
            fingerprint = hashlib.sha256(json.dumps([body, evidence]).encode()).hexdigest()
            marker = f"<!-- mahler:parent-complete:{fingerprint} -->"
            ctx.say(f"{project}#{n}: would close — verified children" if ctx.dry_run
                    else f"{project}#{n}: closing — verified children")
            if ctx.dry_run:
                continue
            led.set_kv(pending, fingerprint)
            if not any(marker in c.get("body", "") for c in comments):
                gh.comment(n, f"{AGENT_MARK}\n{marker}\n"
                           "Parent checklist checked; all children completed:\n" +
                           "\n".join(f"- {line}" for line in evidence))
            if state != "CLOSED":
                gh.close_issue(n)
            led.set_kv(key, fingerprint)
            led.set_state(project, n, "done", "verified parent completion")
            led.set_kv(pending, "")
        except Exception as e:  # reads and partially successful writes retry next tick
            ctx.say(f"{project}#{n}: parent completion unresolved — {e}")
            if not ctx.dry_run:
                led.set_kv(seen_key, "")


def mirror_labels(ctx, project):
    if ctx.dry_run:
        return
    led, gh = ctx.led, ctx.gh(project)
    for item in led.items(project):
        if item["state"] == "done":
            continue
        if item["state"] == "shipped":
            if item["mirror"] != "mahler:shipped":
                mirror_shipped(ctx, project, item)
            continue
        want = STATE_LABELS.get(item["state"])
        current = ctx._labels.get((project, item["number"]))
        if current is None:
            continue
        if want in current and not [l for l in current if l in LABEL_STATES and l != want]:
            if item["mirror"] != want:
                led.upsert_item(project, item["number"], mirror=want)
            continue
        try:
            gh.set_state_label(item["number"], item["state"], current)
            led.upsert_item(project, item["number"], mirror=want)
        except GHError as e:
            ctx.say(f"{project}#{item['number']}: label update failed — {e}")
