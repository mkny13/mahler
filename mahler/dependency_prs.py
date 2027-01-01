"""Dependency and bot pull requests (split out of ship.py, mahler#1902).

Adopts Dependabot/Renovate PRs into the backlog, asks bots to rebase, and
closes major-update bot PRs once their tracked item ships (mahler#979).
ship.py re-exports these names, so callers and tests keep using ship.*.
"""

import json
import re
from datetime import timedelta

from .gh import GHError, GHRateLimit, checks_state, failing_check_urls
from .ledger import iso, parse

_BOT_BRANCHES = ("dependabot/", "renovate/")


def _ship():
    """ship.py, looked up at call time: no import cycle, and patch.object(ship, ...)
    in tests still reaches the helpers this module borrows from it."""
    from . import ship
    return ship


_VERSION = r"v?\d+\.\d+(?:\.\d+)?"


def _version_pair(before, after):
    """Return comparable (old, new) tuples, or (None, None) without safe evidence.

    Accepts exact x.y.z versions, and pip lower-bound ranges (`>=A[,<U]`) whose
    upper bound is identical on both sides, so the bound is never read as a
    released version. Anything else (other operators, changed caps) is unsafe.
    """
    def parts(v):
        core, _, tail = v.lstrip("v").partition("-")
        nums = tuple(map(int, core.split(".")))
        return nums + (0,) * (3 - len(nums)) + tuple(map(int, tail.split(".")) if tail else ())
    if all(re.fullmatch(r"v?\d+\.\d+(?:\.\d+)?(?:-\d+(?:\.\d+)*)?", v) for v in (before, after)):
        return parts(before), parts(after)
    def bounds(v):
        specs = [x.strip() for x in v.split(",")]
        lows = [re.fullmatch(rf">=\s*({_VERSION})", x) for x in specs]
        caps = [re.fullmatch(r"<\s*(\d+(?:\.\d+)*)", x) for x in specs]
        if len(specs) not in (1, 2) or sum(map(bool, lows)) != 1 \
                or sum(map(bool, lows)) + sum(map(bool, caps)) != len(specs):
            return None
        return next(m.group(1) for m in lows if m), next((m.group(1) for m in caps if m), None)
    ranges = [bounds(v) for v in (before, after)]
    if all(ranges) and ranges[0][1] == ranges[1][1]:
        return parts(ranges[0][0]), parts(ranges[1][0])
    return None, None


def _grouped_dependabot_updates(opening, body, title=""):
    """Collect (dep, from, to, None) from a grouped/range Dependabot body.

    Reads the `| Package | From | To |` table and `Updates X from A to B` lines.
    Incomplete (fewer than the announced N updates, or a package with no
    from/to) or conflicting evidence returns [] so the PR stays unmerged.
    """
    if not re.match(r"(Bumps the .+ group|Updates the requirements on )", opening):
        return []
    found = {}
    names = set()
    rows = lines = 0

    def add(dep, before, after):
        if found.setdefault(dep, (before, after)) != (before, after):
            raise ValueError(dep)

    unwrap = lambda v: v.strip().strip("`").strip().rstrip(".")
    link = lambda v: (re.fullmatch(r"\[([^\]\n]+)\]\([^\s)]+\)", v.strip()) or [None, v.strip().strip("`")])[1]
    try:
        table = re.search(r"(?m)^\| Package \| From \| To \|[^\n]*\n\|[- :|]+\n((?:\|[^\n]+\n?)+)", body)
        if table:
            for line in table.group(1).splitlines():
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if len(cells) != 3 or not all(cells):
                    return []
                dep = link(cells[0])
                rows += 1
                names.add(dep)
                add(dep, unwrap(cells[1]), unwrap(cells[2]))
        for m in re.finditer(r"(?m)^Updates `([^`\n]+)` from (.+?) to (.+?)\s*$", body):
            names.add(m.group(1))
            lines += 1
            add(m.group(1), unwrap(m.group(2)), unwrap(m.group(3)))
        for m in re.finditer(r"(?m)^Updates `([^`\n]+)` to \S.*$", body):
            names.add(m.group(1))
    except ValueError:
        return []
    tm = re.fullmatch(r"(?:Bump|Update)s? (\S+) requirement from (.+?) to (.+)", title.strip())
    if tm and opening.startswith("Updates the requirements on"):
        try:
            names.add(tm.group(1))
            add(tm.group(1), unwrap(tm.group(2)), unwrap(tm.group(3)))
        except ValueError:
            return []
    count = re.search(r"with (\d+) updates?\b", opening)
    if (not found or names != set(found) or "" in names
            or (count and max(len(found), rows, lines) < int(count.group(1)))):
        return []
    return [(dep, before, after, None) for dep, (before, after) in found.items()]


def _with(update, with_versions, versions):
    return {**update, "versions": versions} if with_versions else update


def _dependency_update(view):
    return _dependency_update_full(view, with_versions=False)


def _dependency_identity(view):
    """Stable (classification, package/version pairs) identity; survives rebases."""
    update = _dependency_update_full(view, with_versions=True)
    return json.dumps([update["classification"], update["versions"]]) if update else None


def _dependency_update_full(view, with_versions):
    """Recognize complete, single Dependabot bumps or Renovate update tables.

    Titles and labels are not version evidence. Unknown/grouped body formats
    deliberately wait for manual handling rather than guessing their risk.
    """
    branch = view.get("headRefName", "")
    login = (view.get("author") or {}).get("login")
    if view.get("isCrossRepository") is not False or not (
            branch.startswith("dependabot/") and login in ("dependabot[bot]", "app/dependabot")
            or branch.startswith("renovate/") and login in ("renovate[bot]", "app/renovate")):
        return None
    body = view.get("body") or ""
    files = [f.get("path", "") for f in view.get("files", [])]
    actions_only = bool(files) and all(
        re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", f) for f in files)
    updates = []
    if branch.startswith("dependabot/"):
        opening = ""
        for line in body.splitlines():
            line = line.strip()
            if not line or line.startswith("<!--") or line.startswith("[//]:"):
                continue
            opening = line
            break
        match = re.fullmatch(r"Bumps (\[[^\]\n]+\]\([^\s]+\)|[^\s]+) from `?([^`\s]+)`? to `?([^`\s]+?)`?\.?", opening)
        if not match:
            updates = _grouped_dependabot_updates(opening, body, view.get("title") or "")
            if not updates:
                return None
        else:
            dep, before, after = match.groups()
            updates.append((dep, before, after, None))
        if branch.startswith("dependabot/github_actions/") and actions_only:
            return _with(
                {"classification": "github-actions", "dependencies": [u[0] for u in updates]},
                with_versions, [[u[0], u[1], u[2]] for u in updates])
    else:
        # The first markdown table is Renovate's complete package/update table.
        table = re.search(r"(?m)^\| Package \|[^\n]*\n\|[- :|]+\n((?:\|[^\n]+\n?)+)", body)
        if not table:
            return None
        headers = [c.strip() for c in table.group(0).splitlines()[0].strip('|').split('|')]
        if not {"Package", "Update", "Change"}.issubset(headers):
            return None
        for line in table.group(1).splitlines():
            cells = [c.strip() for c in line.strip('|').split('|')]
            if len(cells) != len(headers):
                return None
            row = dict(zip(headers, cells))
            if row.get("Type") == "action" and actions_only:
                revs = re.fullmatch(r"`([^`\n]+)` → `([^`\n]+)`", row["Change"])
                before, after = revs.groups() if revs else (None, None)
                updates.append((row["Package"], before, after, "github-actions"))
                continue
            versions = re.fullmatch(r"`(v?\d+\.\d+\.\d+)` → `(v?\d+\.\d+\.\d+)`", row["Change"])
            if not versions:
                return None
            updates.append((row["Package"], *versions.groups(), row["Update"]))
    kinds = []
    for dep, before, after, declared in updates:
        if declared == "github-actions":
            kinds.append(declared)
            continue
        old, new = _version_pair(before, after)
        if old is None:
            return None
        if new <= old:
            if len(updates) > 1:
                continue
            return None
        kind = "major" if new[0] != old[0] else "minor" if new[1] != old[1] else "patch"
        if declared and declared != kind:
            return None
        kinds.append(kind)
    if not kinds:
        return None
    kind = next((k for k in ("major", "minor", "patch", "github-actions") if k in kinds))
    return _with({"classification": kind, "dependencies": [u[0] for u in updates]},
                 with_versions, [[u[0], u[1], u[2]] for u in updates])


def _dependency_ready(view, required=None):
    return (view.get("state") == "OPEN" and view.get("isDraft") is False
            and view.get("mergeable") == "MERGEABLE"
            and bool(view.get("headRefOid")) and bool(view.get("baseRefName"))
            and checks_state(view.get("statusCheckRollup"), required=required) == "green")



DEPENDENCY_REBASE_TIMEOUT_MINUTES = 60


def _dependency_rebase_waits(ctx, project, gh):
    """Reconcile before admission gates; rebase waits reserve no capacity."""
    led = ctx.led
    prefix = f"dependency-rebase:{project}:"
    for row in led.q("SELECT key, value FROM kv WHERE substr(key, 1, ?)=?",
                     (len(prefix), prefix)):
        try:
            request = json.loads(row["value"])
            if request.get("resolved_at") or request.get("escalated_at"):
                continue
            view = gh.dependency_pr_view(request["pr"])
            if (view.get("state") in ("CLOSED", "MERGED")
                    or (view.get("headRefOid") and view["headRefOid"] != request["sha"])):
                request["resolved_at"] = iso(led.now())
                led.set_kv(row["key"], json.dumps(request))
                continue
            if view.get("mergeStateStatus") == "CLEAN" and _dependency_ready(view):
                # Green and CLEAN: adoption below ships it without a rebase,
                # so there is no stall to retry, recreate or escalate.
                continue
            now = led.now()
            elapsed = now - parse(request["requested_at"])
            if (view.get("state") != "OPEN" or view.get("headRefOid") != request["sha"]
                    or elapsed < timedelta(minutes=DEPENDENCY_REBASE_TIMEOUT_MINUTES)):
                continue
            if not request.get("alerted_at"):
                # First stall: all bots get one alert.  Only Dependabot enters
                # the recovery state machine; Renovate's label-based flow is
                # intentionally unaffected by these retries.
                request["alerted_at"] = iso(now)
                if request.get("bot") == "dependabot":
                    request.update(
                        attempts=1,
                        next_at=iso(now + timedelta(
                            minutes=2 * DEPENDENCY_REBASE_TIMEOUT_MINUTES)))
                led.set_kv(row["key"], json.dumps(request))
                led.event("dependency_rebase_stalled", project, None, request)
                ctx.ping(f"Dependency rebase stalled — {project} PR #{request['pr']}",
                         f"{request['url']} remains on {request['sha']} after "
                         f"{int(elapsed.total_seconds() // 60)} minutes. "
                         f"Request outcome: {request['outcome']}. "
                         f"{request.get('error', '')}", tags="hourglass")
                if request.get("bot") == "dependabot":
                    gh.request_dependency_rebase(request["pr"], request["bot"])
                continue
            if not request.get("next_at") or now < parse(request["next_at"]):
                continue
            attempts = int(request.get("attempts", 1))
            if attempts == 1 and request["bot"] == "dependabot":
                # Second stall: Dependabot ignores rebase; make it recreate the PR.
                request.update(attempts=2, next_at=iso(now + timedelta(
                    minutes=4 * DEPENDENCY_REBASE_TIMEOUT_MINUTES)))
                led.set_kv(row["key"], json.dumps(request))
                led.event("dependency_rebase_recreate", project, None, request)
                gh.request_dependency_recreate(request["pr"])
                continue
            # Final stall: make it visible as a fix item; never sit open forever.
            # Escalate before recording escalated_at: a transient GitHub failure
            # must leave the request retryable on the next tick, not suppress
            # the fix item forever (mahler#2144 review).
            _escalate_stalled_dependency(ctx, project, gh, request)
            request["escalated_at"] = iso(now)
            led.set_kv(row["key"], json.dumps(request))
            led.event("dependency_rebase_escalated", project, None, request)
        except GHRateLimit:
            raise
        except Exception as exc:
            ctx.say(f"{project}: dependency rebase reconciliation failed — {exc}")


def _escalate_stalled_dependency(ctx, project, gh, request):
    n, url = request["pr"], request["url"]
    marker = f"<!-- mahler:dependency-stalled:{n} -->"
    if not gh.issue_by_marker(marker):
        gh.create_issue(
            f"Dependency PR #{n} ignored rebase and recreate requests",
            f"{marker}\n\n## Problem / goal\n"
            f"Dependabot never acted on rebase or recreate requests for {url} "
            f"(stuck on {request['sha']}). Unstick it.\n\n"
            "## Done when\n- The update is applied and verified, then shipped through review "
            "(or the PR is merged if it is already green and mergeable).\n"
            f"- The original PR {url} is merged, superseded or closed.\n\n"
            "## Needs a human to check\nNothing\n", ["type:chore", "size:m", "p2"])
    ctx.ping(f"Dependency PR needs a fix — {project} PR #{n}",
             f"{url} ignored rebase and recreate requests; filed a fix item.", tags="warning")


def _request_dependency_rebase(ctx, project, gh, view):
    led = ctx.led
    n, sha = view["number"], view["headRefOid"]
    key = f"dependency-rebase:{project}:{n}:{sha}"
    if led.get_kv(key):
        return
    request = dict(pr=n, sha=sha, bot=view["headRefName"].split("/")[0],
                   target=view["baseRefName"], url=view["url"],
                   requested_at=iso(led.now()), outcome="uncertain")
    # Intent survives a crash or uncertain response; never retry this head.
    led.set_kv(key, json.dumps(request))
    try:
        gh.request_dependency_rebase(n, request["bot"])
        request["outcome"] = "accepted"
    except GHRateLimit:
        raise
    except Exception as exc:
        request.update(outcome="failed", error=str(exc))
        ctx.say(f"{project}: dependency PR #{n} rebase request failed — {exc}")
    led.set_kv(key, json.dumps(request))
    led.event("dependency_rebase_requested", project, None, request)


def _is_bot_pr(view):
    branch, login = view.get("headRefName", ""), (view.get("author") or {}).get("login")
    return view.get("isCrossRepository") is False and (
        branch.startswith("dependabot/") and login in ("dependabot[bot]", "app/dependabot")
        or branch.startswith("renovate/") and login in ("renovate[bot]", "app/renovate"))


def _adopt_ambiguous_dependency(ctx, project, gh, pol, n, view):
    """Hand a bot PR whose version evidence is ambiguous (e.g. pre-release to
    stable) to an adoption issue, like a major bump (mahler#1499). Never merged."""
    led = ctx.led
    issue_key = f"dependency-issue:{project}:{n}"
    if led.get_kv(issue_key):
        return
    marker = f"<!-- mahler:dependency-pr:{n} -->"
    issue = gh.issue_by_marker(marker)
    if not issue:
        labels = ["type:chore", "size:m", "p2"]
        if pol.get("scope") == "label":
            labels.append(pol["scope_label"])
        url = view.get("url", "")
        issue = gh.create_issue(
            f"Check dependency update with unclear version: {view.get('title', '')}",
            f"{marker}\n\n## Problem / goal\n"
            f"Mahler could not tell from {url} how large the version change is "
            "(for example a pre-release to stable bump), so it will not merge it. "
            "Validate and adopt it.\n\n"
            "## Done when\n- Inspect the dependency migration requirements and resolve breakage.\n"
            "- Apply the update, run the project's full verification, and ship through independent review.\n"
            f"- Supersede or close the original bot PR {url} after shipping.\n\n"
            "## Needs a human to check\nNothing\n", labels)
    led.set_kv(issue_key, issue)


def _note_ambiguous_dependency(ctx, project, n, view):
    """One ping per PR head for unparseable bot metadata; never merged."""
    key = f"dependency-ambiguous:{project}:{n}"
    sha = view.get("headRefOid") or ""
    if ctx.led.get_kv(key) == sha:
        return
    ctx.led.set_kv(key, sha)
    ctx.ping(f"Dependency PR needs a look — {project}#{n}",
             f"{view.get('title', '')}: version evidence is ambiguous, so Mahler "
             f"will not merge it. {view.get('url', '')}", tags="warning")


def _list_open_prs(ctx, project, gh):
    """gh.open_prs(), listed once per project within one ship pass (mahler#2333)."""
    cache = getattr(ctx, "_open_prs_cache", None)
    if not isinstance(cache, dict):
        return gh.open_prs()
    if project not in cache:
        cache[project] = gh.open_prs()
    return cache[project]


def _dependency_prs(ctx, project):
    """Adopt low-risk bot PRs after ordinary work, with durable queue recovery.
    Returns False when the pass is skipped (dry run or disabled)."""
    pol, led = ctx.policy(project), ctx.led
    if ctx.dry_run or not pol.get("dependency_prs", True):
        return False
    gh = ctx.gh(project)
    _dependency_rebase_waits(ctx, project, gh)
    _close_superseded_dependency_groups(ctx, project, gh)
    key = f"dependency-pending:{project}"
    pending = _ship()._kv_json(led, key)
    # A single durable outstanding request reserves the project until resolved.
    if pending:
        view = gh.dependency_pr_view(pending["pr"])
        if view.get("state") == "MERGED" and view.get("headRefOid") == pending["sha"]:
            existing = led.q("SELECT detail FROM events WHERE project=? AND kind=?",
                             (project, "dependency_adopted"))
            if not any(json.loads(r["detail"])["pr"] == pending["pr"] for r in existing):
                led.event("dependency_adopted", project, None, {
                    **pending, "result": "merged", "merged_at": view.get("mergedAt") or iso(led.now())})
            led.set_kv(key, None)
            ctx.say(f"{project}: adopted dependency PR #{pending['pr']}")
        elif view.get("state") == "CLOSED" or view.get("headRefOid") != pending["sha"]:
            led.set_kv(key, None)
        elif (view.get("state") == "OPEN" and pending.get("requested_at")
              and led.now() - parse(pending["requested_at"]) > timedelta(
                  minutes=pol["verify_timeout_minutes"])):
            # A rejected/lost request or ejected queue entry is retryable, but
            # only through all fresh metadata, CI, cap and ancestry gates below.
            led.set_kv(key, None)
        else:
            ctx.say(f"{project}: dependency PR #{pending['pr']} merge request pending")
            return
        if view.get("state") != "OPEN":
            return
    if ctx.merge_requested or led.items(project, ["verifying"]):
        return
    occupied = led.q("SELECT number FROM leases WHERE project=? AND capacity=1 AND expires_at>?",
                     (project, iso(led.now())))
    active = {r["number"] for r in occupied}
    active.update(r["number"] for r in led.active_runs() if r["project"] == project and r["role"] != "sort")
    if len(active) >= pol["max_parallel"]:
        return
    today = led.now().astimezone().date()
    adopted = [json.loads(r["detail"]) for r in led.q(
        "SELECT detail FROM events WHERE project=? AND kind=?", (project, "dependency_adopted"))]
    count = sum(parse(e["merged_at"]).astimezone().date() == today for e in adopted)
    tracked = {it["pr"] for it in led.items(project) if it["pr"]}
    for pr in _list_open_prs(ctx, project, gh):
        n = pr["number"]
        if n in tracked or not (pr.get("headRefName") or "").startswith(_BOT_BRANCHES):
            continue
        try:
            view = gh.dependency_pr_view(n)
            update = _dependency_update(view)
            if not update:
                if _is_bot_pr(view) and view.get("state") == "OPEN" \
                        and view.get("isDraft") is False:
                    _adopt_ambiguous_dependency(ctx, project, gh, pol, n, view)
                else:
                    _note_ambiguous_dependency(ctx, project, n, view)
                continue
            if view.get("state") != "OPEN" or view.get("isDraft") is not False:
                continue
            marker = f"<!-- mahler:dependency-pr:{n} -->"
            issue_key = f"dependency-issue:{project}:{n}"
            identity_key = f"dependency-identity:{project}:{n}"
            base = view.get("baseRefName") or pol.get("base", "main")
            try:
                req = _ship()._required_checks(ctx, project, base)
            except GHRateLimit:
                raise
            except (GHError, ValueError, TypeError) as exc:
                ctx.say(f"{project}: dependency PR #{n} — required check discovery "
                        f"failed; deferring: {exc}")
                continue
            identity = _dependency_identity(view)
            is_red = checks_state(view.get("statusCheckRollup"), required=req) == "red"
            if led.get_kv(issue_key):
                stored = led.get_kv(identity_key)
                if stored == identity:
                    continue
                if stored is None:
                    # Marker predates identity tracking: the original update is unknown.
                    # Keep suppressing only while the PR still needs an issue; a
                    # now-adoptable update (e.g. rewritten to a patch) is reclassified.
                    if update["classification"] == "major" or is_red:
                        led.set_kv(identity_key, identity)
                        continue
                # Dependabot rewrote this PR to a different update: reclassify it.
                led.set_kv(issue_key, None)
            if update["classification"] == "major":
                issue = gh.issue_by_marker(marker)
                if not issue:
                    labels = ["type:chore", "size:m", "p2"]
                    if pol.get("scope") == "label":
                        labels.append(pol["scope_label"])
                    url = view["url"]
                    issue = gh.create_issue(
                        f"Check major dependency update: {view['title']}",
                        f"{marker}\n\n## Problem / goal\n"
                        f"Validate and adopt {url}.\n\n"
                        "## Done when\n- Inspect the dependency migration requirements and resolve breakage.\n"
                        "- Apply the update, run the project's full verification, and ship through independent review.\n"
                        f"- Supersede or close the original bot PR {url} after shipping.\n\n"
                        "## Needs a human to check\nNothing\n", labels)
                led.set_kv(issue_key, issue)
                led.set_kv(identity_key, identity)
                continue
            if is_red:
                sha = view.get("headRefOid")
                base_ref = view.get("baseRefName")
                if not sha or not base_ref:
                    continue
                ancestry = gh.base_in_head(pol["path"], base_ref, sha)
                if ancestry is False:
                    _request_dependency_rebase(ctx, project, gh, {**view, "number": n})
                    continue
                if ancestry is not True:
                    continue
                # CI that billing never started is no failing update (mahler#2442). The
                # rebase above gets it fresh CI after the next change to the base. A
                # finished job never changes, so the same jobs are looked up once.
                jobs = json.dumps(sorted(failing_check_urls(
                    view.get("statusCheckRollup"), req).values()))
                billing_key = f"dependency-billing:{project}:{n}"
                if led.get_kv(billing_key) == jobs:
                    continue
                if _ship().billing_stop(gh, view.get("statusCheckRollup"), req):
                    led.set_kv(billing_key, jobs)
                    ctx.say(f"{project}: dependency PR #{n} — Actions billing blocked its CI; "
                            "not a failing update")
                    continue
                issue = gh.issue_by_marker(marker)
                if not issue:
                    labels = ["type:chore", "size:m", "p2"]
                    if pol.get("scope") == "label":
                        labels.append(pol["scope_label"])
                    url = view["url"]
                    title = (f"Fix failing GitHub Actions update: {view['title']}"
                             if update["classification"] == "github-actions"
                             else f"Fix failing dependency update: {view['title']}")
                    issue = gh.create_issue(
                        title,
                        f"{marker}\n\n## Problem / goal\n"
                        f"Fix the failing checks on {url}.\n\n"
                        "## Done when\n- Inspect the dependency migration requirements and resolve breakage.\n"
                        "- Apply the update, run the project's full verification, and ship through independent review.\n"
                        f"- Supersede or close the original bot PR {url} after shipping.\n\n"
                        "## Needs a human to check\nNothing\n", labels)
                led.set_kv(issue_key, issue)
                led.set_kv(identity_key, identity)
                continue
            if count >= pol.get("dependency_prs_daily_cap", 3) or not _dependency_ready(view, required=req):
                continue
            fresh = gh.dependency_pr_view(n)
            if (not _dependency_ready(fresh, required=req) or _dependency_update(fresh) != update
                    or any(fresh.get(k) != view.get(k) for k in
                           ("headRefOid", "baseRefName", "headRefName"))):
                continue
            sha = fresh["headRefOid"]
            # A green, CLEAN PR ships without a rebase (mahler#2144): GitHub
            # has already proven it mergeable with passing checks against the
            # base, even when the head does not contain the base tip.
            if fresh.get("mergeStateStatus") != "CLEAN":
                ancestry = gh.base_in_head(pol["path"], fresh["baseRefName"], sha)
                if ancestry is not True:
                    if ancestry is False:
                        _request_dependency_rebase(ctx, project, gh, {**fresh, "number": n})
                    continue
            # Persist before the request: an uncertain API response must not allow
            # another adoption or lose a merge that succeeded before a crash.
            led.set_kv(key, json.dumps({"pr": n, "sha": sha,
                                         "requested_at": iso(led.now()), **update}))
            ctx.merge_requested = True
            gh.pr_merge(n, sha)
            _dependency_prs(ctx, project)  # confirm synchronous merges, or retain queue state
            return
        except GHRateLimit:
            raise
        except Exception as exc:  # isolate bot metadata/API failures
            ctx.say(f"{project}: dependency PR #{n} adoption failed — {exc}")
            if ctx.merge_requested:
                return


def _close_superseded_bot_prs(ctx, project):
    """Close a major-update bot PR once its tracked item shipped with a merged
    PR (mahler#979). Idempotent: a durable marker records each closure.
    Returns False when the pass is skipped (dry run)."""
    if ctx.dry_run:
        return False
    led = ctx.led
    prefix = f"dependency-issue:{project}:"
    rows = led.q("SELECT key, value FROM kv WHERE key LIKE ?", (prefix + "%",))
    gh = None
    for row in rows:
        try:
            bot = int(row["key"][len(prefix):])
            issue = int(str(row["value"]).rstrip("/").rsplit("/", 1)[-1])
        except (ValueError, TypeError):
            continue
        done_key = f"dependency-closed:{project}:{bot}"
        if led.get_kv(done_key):
            continue
        item = led.item(project, issue)
        if not item or item["state"] != "shipped" or not item["pr"]:
            continue
        try:
            gh = gh or ctx.gh(project)
            if not _ship().pr_merged(gh.pr_merge_info(item["pr"])):
                continue
            if gh.dependency_pr_view(bot).get("state") == "OPEN":
                gh.pr_close(bot, f"Superseded by #{item['pr']}, which shipped the tracked "
                                 f"update ({project}#{issue}). Closing this bot PR.")
            led.set_kv(done_key, iso(led.now()))
            led.event("dependency_pr_closed", project, issue, {"bot_pr": bot, "pr": item["pr"]})
            ctx.say(f"{project}: closed superseded bot PR #{bot} (shipped via #{item['pr']})")
        except GHRateLimit:
            raise
        except Exception as exc:  # isolate per-PR API failures; retried next tick
            ctx.say(f"{project}: closing bot PR #{bot} failed — {exc}")


_GROUP_OPENING = re.compile(r"Bumps the (.+?) group\b")


def _dependabot_group(view):
    """(ecosystem, base, group name) of an open Dependabot group PR, else None."""
    branch = view.get("headRefName", "")
    if not branch.startswith("dependabot/") or not _is_bot_pr(view):
        return None
    for line in (view.get("body") or "").splitlines():
        line = line.strip()
        if not line or line.startswith("<!--") or line.startswith("[//]:"):
            continue
        m = _GROUP_OPENING.match(line)
        parts = branch.split("/")
        return (parts[1] if len(parts) > 2 else "", view.get("baseRefName"), m.group(1)) if m else None
    return None


def _close_superseded_dependency_groups(ctx, project, gh):
    """When a newer Dependabot group PR exists for the same ecosystem and group, close
    the older one and its unshipped tracking issue (mahler#1979)."""
    led = ctx.led
    try:
        groups = {}
        bots = [pr for pr in _list_open_prs(ctx, project, gh)
                if (pr.get("headRefName") or "").startswith("dependabot/")]
        for pr in bots if len(bots) > 1 else ():     # one PR cannot be superseded
            view = gh.dependency_pr_view(pr["number"])
            if view.get("state") != "OPEN":
                continue
            group = _dependabot_group(view)
            if group:
                groups.setdefault(group, []).append(pr["number"])
        for numbers in groups.values():
            newest = max(numbers)
            for old in sorted(numbers):
                if old == newest:
                    continue
                gh.pr_close(old, f"Superseded by #{newest}, a newer Dependabot PR for the "
                                 "same group. Closing this one.")
                cache = getattr(ctx, "_open_prs_cache", None)
                if isinstance(cache, dict) and project in cache:
                    cache[project] = [p for p in cache[project] if p["number"] != old]
                issue_url = led.get_kv(f"dependency-issue:{project}:{old}")
                led.event("dependency_pr_closed", project, None, {"bot_pr": old, "pr": newest})
                ctx.say(f"{project}: closed superseded bot PR #{old} (newer group PR #{newest})")
                if not issue_url:
                    continue
                issue = int(str(issue_url).rstrip("/").rsplit("/", 1)[-1])
                item = led.item(project, issue)
                if item and item["state"] in ("shipped", "done"):
                    continue
                gh.close_issue(issue, f"Superseded by #{newest}; the older Dependabot PR #{old} was closed.")
                led.set_kv(f"dependency-issue:{project}:{old}", None)
    except GHRateLimit:
        raise
    except Exception as exc:  # isolate API failures; retried next tick
        ctx.say(f"{project}: superseded dependency group check failed — {exc}")
