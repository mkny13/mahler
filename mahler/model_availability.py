"""Durable, selection-specific model rejections, independent of quota clocks."""

import hashlib
import json
import re

from .config import account_of, variant_name, _variant_spec

from .platforms import credit_model, effort_value
from .redact import redact

GUIDANCE = "CLI rejected its model; model configuration needs repair (change model or effort)"


def selection(pconf, run=None):
    run = dict(run or {})
    role = run.get("role") or "build"
    # A credits platform picks its model by role (plan_model for plan/design).
    default = credit_model(pconf, role) if pconf.get("api_credits") else None
    role = "sort" if role in ("design", "plan") else role
    model = run.get("configured_model")
    if model is None:
        model = run.get("model")
    if model is None:
        model = default or pconf.get("sort_model" if role == "sort" else "build_model") or pconf.get("model") or ""
    return {"kind": pconf.get("kind"),
            "model": model,
            "effort": run.get("effort") or effort_value(pconf, role) or "default",
            "role": role}


def fingerprint(selected):
    return hashlib.sha256(json.dumps({k: selected[k] for k in ("kind", "model", "effort")},
                                    sort_keys=True).encode()).hexdigest()


def reject(led, name, pconf, run, log):
    selected = selection(pconf, run)
    key = f"model_rejection:{name}:{fingerprint(selected)}"
    previous = led.get_kv(key)
    record = dict(selected, platform=name, account=account_of(pconf),
                  diagnostic=redact(log.get("model_diagnostic") or log.get("last_error") or "")[:4096],
                  available_models=redact(log.get("available_models") or "unavailable")[:4096])
    led.set_kv(key, json.dumps(record))
    # Keep all rejected fingerprints, including a late finalizer's old selection.
    index = json.loads(led.get_kv(f"model_rejections:{name}") or "[]")
    if key not in index:
        index.append(key)
        led.set_kv(f"model_rejections:{name}", json.dumps(index))
    if pconf.get("kind") == "agy" and pconf.get("slot"):
        slot_key = f"model_rejections:{pconf['slot']}"
        slot_index = json.loads(led.get_kv(slot_key) or "[]")
        if key not in slot_index:
            led.set_kv(slot_key, json.dumps(slot_index + [key]))
    return record, not previous


def blocked(led, name, pconf, role=None, *, migrate=True):
    # Old releases only wrote a timed hold. Recover identity from the latest
    # rejected run; without metadata retire the hold once and allow ordinary
    # routing to classify the next launch. A rejection then persists normally.
    if led.get_kv(f"hold_reason:{name}") == "model_unavailable":
        run = led.q1("SELECT * FROM runs WHERE platform=? AND stop_reason='model_unavailable' "
                     "ORDER BY id DESC LIMIT 1", (name,))
        if run and (run["configured_model"] is not None or run["model"]):
            if migrate:
                reject(led, name, pconf, run, {})
            else:
                selected = selection(pconf, run)
                current = selection(pconf, {"role": role or selected["role"]})
                if fingerprint(selected) == fingerprint(current):
                    return dict(selected, platform=name)
        if migrate:
            # No identity to recover: allow one classification launch, then
            # keep the platform busy until that launch ends (probe_pending).
            last = led.q1("SELECT MAX(id) AS n FROM runs WHERE platform=?", (name,))
            led.set_kv(f"model_probe:{name}", str((last and last["n"]) or 0))
            led.clear_usage(name, ["hold"])
            led.set_kv(f"hold_reason:{name}", None)
    names = [name]
    if pconf.get("kind") == "agy" and pconf.get("slot"):
        names.append(pconf["slot"])
    keys = [key for source in names
            for key in json.loads(led.get_kv(f"model_rejections:{source}") or "[]")]
    for key in dict.fromkeys(keys):
        record = json.loads(led.get_kv(key))
        if record.get("account", account_of(pconf)) != account_of(pconf):
            continue
        current = selection(pconf, {"role": role or record["role"]})
        if fingerprint(current) == fingerprint(record):
            return record
    return None


def probe_pending(led, name):
    """True while a legacy-migration classification launch is unresolved."""
    baseline = led.get_kv(f"model_probe:{name}")
    if baseline is None:
        return False
    if led.q1("SELECT 1 FROM runs WHERE platform=? AND id>? AND status='ended'",
              (name, int(baseline))):
        led.set_kv(f"model_probe:{name}", None)
        return False
    return True


# Exact known display/ID pairs, not a general display-name slug generator.
_AGY_DISPLAY = {
    f"Gemini 4 {family}": {("XHigh" if effort == "xhigh" else effort.title()): f"gemini-4-{family.lower()}-{effort}"
                          for effort in efforts}
    for family, efforts in (
        ("Hydrogen", ("low", "medium", "high", "xhigh")),
        ("Neon", ("low", "medium", "high", "xhigh")),
        ("Carbon", ("low", "medium", "high")))
}
_AGY_DISPLAY["Orchestrator"] = {
    "Neon": "gemini-pro-orchestrator-neon", "Carbon": "gemini-pro-orchestrator"}


def advertised_agy_models(text):
    """Bounded, complete display-list evidence; ambiguous families authorize nothing."""
    if not isinstance(text, str) or not text or len(text) > 4096:
        return set()
    entries = text.strip().split(",")
    seen, models = set(), set()
    for entry in entries:
        match = re.fullmatch(r"\s*([A-Za-z0-9 .-]+)\s*\(([^()]+)\)\s*", entry)
        if not match:
            return set()
        family, raw = match[1].strip(), match[2]
        if family in seen:
            return set()
        seen.add(family)
        efforts = raw.split("/")
        if any(not re.fullmatch(r"[A-Za-z]+|…|\.\.\.", e) for e in efforts):
            return set()
        if len(set(efforts)) != len(efforts):
            return set()
        mapping = _AGY_DISPLAY.get(family, {})
        allowed = set(mapping) | ({"Argon"} if family == "Orchestrator" else set())
        if mapping and not set(efforts) <= allowed:
            return set()
        models.update(mapping[e] for e in efforts if e in mapping)
    return models


def recovery_candidates(cfg, led, name, role):
    """Configured siblings advertised by this account's rejected base selection."""
    base = cfg["platforms"][name]
    if base.get("kind") != "agy" or base.get("slot") or not base.get("enabled"):
        return []
    record = blocked(led, name, base, role)
    if not record:
        return []
    advertised = advertised_agy_models(record.get("available_models"))
    result = []
    for spec in base.get("variants", []):
        if not isinstance(spec, str):
            continue
        model, effort = _variant_spec(spec)
        sibling = variant_name(name, model, effort)
        pc = cfg["platforms"].get(sibling, {})
        if (model in advertised and pc.get("slot") == name
                and pc.get("kind") == "agy" and pc.get("enabled")
                and account_of(pc) == account_of(base)
                and pc.get("pool") == base.get("pool")
                and pc.get("quota_group", name) == base.get("quota_group", name)
                and selection(pc, {"role": role})["model"] == model
                and not blocked(led, sibling, pc, role)):
            result.append(sibling)
    return list(dict.fromkeys(result))
