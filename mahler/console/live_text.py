"""Owner-facing console sentences written by a model, never during a render.

Five finite kinds of text (running/capacity headlines, what/why on a Needs-you
card, a bottleneck entry). Every one has a deterministic template. A render
only calls `apply`, which reads ledger-KV cache entries keyed by a hash of the
redacted facts the console already shows; a miss uses the template. A
`Worker`, owned by `mahler serve`, fills the cache in the background through
the metered work-credits gateway (api_credits), so spend is reserved and
counted. It does nothing when the pool is spent, the key is missing, or a call
fails — the template is the normal copy then (mahler#2047, DESIGN D27/D43).
"""
import hashlib
import json
import re
import threading
import time

from .. import redact

RUNNING_HEADLINE = "running_headline"
CAPACITY_HEADLINE = "capacity_headline"
NEEDS_WHAT = "needs_what"
NEEDS_WHY = "needs_why"
BOTTLENECK = "bottleneck"
KINDS = (RUNNING_HEADLINE, CAPACITY_HEADLINE, NEEDS_WHAT, NEEDS_WHY, BOTTLENECK)

FACT_LIMIT = 280          # per string fact: titles/questions, never transcripts
MAX_TEXT = 240
MAX_PER_PASS = 8          # texts stored per pass
MAX_CALLS_PER_PASS = 8    # provider calls per pass, failures included (mahler#2115)
FAIL_BACKOFF_SECONDS = 6 * 3600
FAIL_PREFIX = "console-text-fail:"
INTERVAL_SECONDS = 60
INITIAL_DELAY_SECONDS = 5
MAX_TOKENS = 120

INSTRUCTIONS = {
    RUNNING_HEADLINE: "One plain sentence saying what the system is doing right now.",
    CAPACITY_HEADLINE: "One plain sentence saying how much capacity is available.",
    NEEDS_WHAT: "One plain sentence saying what happened to this item.",
    NEEDS_WHY: "One plain sentence saying why this item needs the owner.",
    BOTTLENECK: "One plain sentence explaining this thing holding work back.",
}


def _clean(value):
    if isinstance(value, str):
        return redact.redact(value)[:FACT_LIMIT]
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return redact.redact(str(value))[:FACT_LIMIT]


_DUR = r"\d+\s*(?:days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b"
_VOLATILE = re.compile(rf"(?:\bin\s+)?{_DUR}(?:\s+(?:in\s+)?{_DUR})*(?:\s+ago\b)?"
                       r"|\b\d{1,2}:\d{2}(?:\s*[ap]m\b)?", re.I)
VOLATILE_FACTS = ("line", "idle", "meta", "what_t", "why_t", "text")


def stable_text(text):
    """Drop countdowns, elapsed times and clock times so a hash survives the minute."""
    if not isinstance(text, str):
        return text
    return " ".join(_VOLATILE.sub(" ", text).split())


def canonical(kind, facts):
    """The redacted, key-sorted JSON that is both hashed and sent to the model.
    Volatile time text is stripped here only; templates keep the displayed text."""
    if kind not in KINDS:
        raise ValueError(f"unknown text kind {kind!r}")
    cleaned = _clean(facts)
    if isinstance(cleaned, dict):
        for k in VOLATILE_FACTS:
            if k in cleaned:
                cleaned[k] = stable_text(cleaned[k])
    return json.dumps({"kind": kind, "facts": cleaned}, sort_keys=True,
                      separators=(",", ":"))


def input_hash(kind, facts):
    return hashlib.sha256(canonical(kind, facts).encode()).hexdigest()[:32]


def cache_key(kind, digest):
    return f"console-text:{kind}:{digest}"


def template(kind, facts):
    """Deterministic fallback copy; same facts -> same text."""
    f = facts or {}
    if kind == RUNNING_HEADLINE:
        if f.get("runs"):
            n = len(f["runs"])
            return f"{n} run{'s are' if n != 1 else ' is'} in progress."
        return f.get("idle") or "Nothing is running."
    if kind == CAPACITY_HEADLINE:
        return f.get("line") or "No capacity reading yet."
    if kind == NEEDS_WHAT:
        return f.get("what_t") or f.get("title") or f.get("ref") or "An item needs you."
    if kind == NEEDS_WHY:
        return f.get("why_t") or f.get("question") or "It is waiting on you."
    if kind == BOTTLENECK:
        return f.get("text") or "Something is holding work back."
    raise ValueError(f"unknown text kind {kind!r}")


def valid_text(text):
    """-> cleaned one-line plain text, or None when the model's output is unusable."""
    if not isinstance(text, str):
        return None
    text = " ".join(text.split())
    if not text or len(text) > MAX_TEXT:
        return None
    if any(c in text for c in "<>`*#[]{}|") or redact.redact(text) != text:
        return None
    return text


def lookup(led, kind, facts):
    """Cached generated text or None. Reads only; never calls a provider."""
    try:
        raw = led.get_kv(cache_key(kind, input_hash(kind, facts)))
        entry = json.loads(raw) if raw else None
    except (ValueError, TypeError):
        return None
    if isinstance(entry, dict) and entry.get("kind") == kind:
        return valid_text(entry.get("text"))
    return None


def text_for(led, kind, facts):
    return lookup(led, kind, facts) or template(kind, facts)


def store(led, kind, facts, text):
    text = valid_text(text)
    if text is None:
        return False
    digest = input_hash(kind, facts)
    led.set_kv(cache_key(kind, digest),
               json.dumps({"kind": kind, "hash": digest, "text": text}))
    return True


# -- facts, taken only from console state that is already built --

def _needs_facts(need):
    return {k: need.get(k) for k in ("ref", "title", "question", "state", "meta",
                                     "what_t", "why_t", "tag")}


def collect(s):
    """-> [(kind, facts, setter)] for every text slot in this state."""
    slots = []
    runs = [{"ref": r.get("ref"), "role": r.get("role"), "platform": r.get("platform")}
            for r in s.get("runs") or []]
    idle = s.get("idle") or {}
    slots.append((RUNNING_HEADLINE, {"runs": runs, "idle": (s.get("running_view") or {}).get("idle") or idle.get("headline")},
                  lambda t: s.__setitem__("running_headline", t)))
    quota = [{"name": q.get("name"), "available": q.get("available"), "state": q.get("state")}
             for q in s.get("quota") or []]
    slots.append((CAPACITY_HEADLINE, {"line": (s.get("capacity_view") or {}).get("line") or s.get("capacity"),
                            "platforms": quota},
                  lambda t: s.__setitem__("capacity_headline", t)))
    for need in s.get("needs") or []:
        facts = _needs_facts(need)
        slots.append((NEEDS_WHAT, facts, lambda t, n=need: n.__setitem__("what", t)))
        slots.append((NEEDS_WHY, facts, lambda t, n=need: n.__setitem__("why", t)))
    bottlenecks = []
    s["bottlenecks"] = bottlenecks
    for reason in idle.get("reasons") or []:
        entry = {"text": template(BOTTLENECK, {"text": reason.get("text")})}
        bottlenecks.append(entry)
        slots.append((BOTTLENECK, {"text": reason.get("text")},
                      lambda t, e=entry: e.__setitem__("text", t)))
    for row in s.get("bottleneck_rows") or []:
        slots.append((BOTTLENECK, {"text": row["template"]},
                      lambda t, r=row: r.__setitem__("text", t)))
    return slots


def apply(s, led):
    """Fill the owner-facing text slots from cache or template. Pure reads."""
    for kind, facts, setter in collect(s):
        setter(text_for(led, kind, facts))
    return s


# valid_text rejects "#", so the model must never be handed a ref to repeat.
_PR_REF = re.compile(r"\b(PRs?|pull requests?)\s+(?:[\w./-]*)#\d+", re.I)
_ISSUE_REF = re.compile(r"(?:\bthe\s+)?\bissue\s+(?:[\w./-]*)#\d+", re.I)
_REF = re.compile(r"(?:[\w.-]+/)?(?:[\w.-]+)?#\d+")


def _without_refs(value):
    """Prompt-only copy of the facts: no `ref` keys, and refs in sentences
    rewritten so they still read. Cache identity keeps the originals."""
    if isinstance(value, str):
        value = _PR_REF.sub(r"\1", value)
        value = _ISSUE_REF.sub("the issue", value)
        return _REF.sub("an item", value).replace("#", "")   # e.g. a truncated ref
    if isinstance(value, dict):
        return {k: _without_refs(v) for k, v in value.items() if k != "ref"}
    if isinstance(value, list):
        return [_without_refs(v) for v in value]
    return value


class Unavailable(Exception):
    """No key, spent pool or gateway refusal: stop this pass, keep templates."""


def prompt(kind, facts):
    data = _without_refs(json.loads(canonical(kind, facts)))
    return (f"{INSTRUCTIONS[kind]} Plain text only, under {MAX_TEXT} characters, "
            "no markdown, no quotes. Do not write issue or pull request numbers. "
            "Use only these facts:\n"
            + json.dumps(data, sort_keys=True, separators=(",", ":")))


class Worker:
    """Serve-owned background generator. `generate(prompt) -> text` goes through
    the metered gateway and raises when unavailable; failures are remembered per
    hash in the ledger for FAIL_BACKOFF_SECONDS so a broken provider is not hammered."""

    def __init__(self, led, load_cfg, generate, build_state, clock=None, wall=None,
                 interval=INTERVAL_SECONDS, initial_delay=INITIAL_DELAY_SECONDS):
        self.led, self.load_cfg, self.generate = led, load_cfg, generate
        self.build_state = build_state
        self.clock = clock or time.monotonic
        self.wall = wall or time.time
        self.interval, self.initial_delay = interval, initial_delay
        self.stop = threading.Event()
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self._loop, name="console-live-text", daemon=True)
        self.thread.start()

    def close(self, timeout=30):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout)
        closer = getattr(self.generate, "close", None)
        if closer:
            closer()

    def _loop(self):
        delay = self.initial_delay
        while not self.stop.wait(delay):
            delay = self.interval
            try:
                self.run_once()
            except Exception:        # noqa: BLE001 - a text pass must never kill serve
                pass

    def missing(self):
        s = self.build_state(self.load_cfg(), self.led)
        seen, out = set(), []
        for kind, facts, _ in collect(s):
            digest = input_hash(kind, facts)
            if (kind, digest) in seen or lookup(self.led, kind, facts) is not None:
                continue
            seen.add((kind, digest))
            out.append((kind, facts, digest))
        return out

    def _failed_recently(self, kind, digest, now):
        try:
            at = float(self.led.get_kv(f"{FAIL_PREFIX}{kind}:{digest}") or "")
        except (TypeError, ValueError):
            return False
        return 0 <= now - at < FAIL_BACKOFF_SECONDS

    def _mark_failed(self, kind, digest, now):
        self.led.set_kv(f"{FAIL_PREFIX}{kind}:{digest}", repr(now))

    def run_once(self):
        """One pass. -> number of texts newly stored. Every generate() attempt,
        failed or not, counts toward MAX_CALLS_PER_PASS."""
        stored = calls = 0
        now = self.wall()
        for kind, facts, digest in self.missing():
            if self.stop.is_set() or stored >= MAX_PER_PASS or calls >= MAX_CALLS_PER_PASS:
                break
            if self._failed_recently(kind, digest, now):
                continue
            calls += 1
            try:
                text = self.generate(prompt(kind, facts))
            except Unavailable:
                break
            except Exception:        # noqa: BLE001 - provider error
                self._mark_failed(kind, digest, now)
                continue
            if store(self.led, kind, facts, text):
                stored += 1
            else:
                self._mark_failed(kind, digest, now)
        return stored


class GatewayGenerator:
    """Calls the work-credits platform's metered gateway in-process. The real key
    is read only inside the gateway; reservations are settled or released by it."""

    def __init__(self, load_cfg, led_path, clock):
        self.load_cfg, self.led_path, self.clock = load_cfg, led_path, clock
        self._led = self._gateway = None

    def close(self):
        if self._led is not None:
            self._led.close()
            self._led = self._gateway = None

    def _ready(self):
        from .. import api_credits, discuss_credits
        cfg = self.load_cfg()
        try:
            name, pconf = discuss_credits.platform_for(cfg, "work")
        except Exception as e:       # noqa: BLE001 - not configured
            raise Unavailable("no work credits platform") from e
        if self._led is None:
            self._led = api_credits._open_gateway_ledger(self.led_path, self.clock)
        snap = api_credits.snapshot(self._led, name, pconf)
        if snap["state"] not in ("ok", "soft") or not snap["org_fresh"]:
            raise Unavailable("work credits unavailable")
        if self._gateway is None:
            try:
                self._gateway = api_credits._build_gateway(
                    api_credits._SerializedLedger(self._led), name, pconf, lambda *a, **k: None)
            except RuntimeError as e:    # key missing/locked
                raise Unavailable("no API key") from e
        return pconf

    def __call__(self, text):
        from .. import api_credits
        pconf = self._ready()
        gw = self._gateway
        token = gw.tokens.register_console_text(pconf["credit_pool"]["account"])
        try:
            body = json.dumps({"model": pconf["model"], "max_tokens": MAX_TOKENS,
                               "messages": [{"role": "user", "content": text}]}).encode()
            status, _, raw = gw.handle("POST", api_credits.MESSAGES_PATH,
                                       {"x-api-key": token}, body)
        finally:
            gw.tokens.revoke_discussion(token)
        if status in (401, 402):
            raise Unavailable(f"gateway refused ({status})")
        if status != 200:
            raise RuntimeError(f"gateway HTTP {status}")
        parts = json.loads(raw).get("content") or []
        return "".join(p.get("text", "") for p in parts if isinstance(p, dict))
