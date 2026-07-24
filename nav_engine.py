"""Pathfinder navigation engine — pure functions, no SDK imports.

Everything consequential about navigation is decided here: menu fingerprints,
goal scoring, loop policy, budgets, DTMF pacing. Handlers call these; the
model never sees any of it.
"""

from __future__ import annotations

import hashlib
import re

_DTMF_TONE_CHARS = set("0123456789*#ABCDabcd")
_DTMF_VALID_RE = re.compile(r"[0-9*#A-Da-dWw]+")


def pace_digits(digits: str, gap: str = "w") -> str:
    """Interleave a pause between consecutive DTMF tones.

    Per the SWML send_digits schema: 'W' is a 1 second delay, 'w' is 500ms.
    Consecutive tones sent back-to-back outrun many IVR decoders, so every
    emission path runs through here. Explicit pauses in the input survive:
    pace_digits('1234') -> '1w2w3w4'; pace_digits('12W34') -> '1w2W3w4'.
    """
    if gap not in ("w", "W"):
        gap = "w"
    out: list[str] = []
    prev_was_tone = False
    for ch in digits:
        is_tone = ch in _DTMF_TONE_CHARS
        if is_tone and prev_was_tone:
            out.append(gap)
        out.append(ch)
        prev_was_tone = is_tone
    return "".join(out)


def valid_dtmf(digits: str) -> bool:
    return bool(digits) and _DTMF_VALID_RE.fullmatch(digits) is not None


def parse_options(heard_options: list) -> list[tuple[str, str]]:
    """Parse 'digit:label' strings into (digit, normalized_label) pairs.

    Malformed entries (no colon, non-DTMF digit) are dropped — never trust
    model-transcribed input into the DTMF channel unvalidated.
    """
    parsed: list[tuple[str, str]] = []
    for opt in heard_options or []:
        parts = str(opt).split(":", 1)
        if len(parts) < 2:
            continue
        digit = parts[0].strip().upper()
        if not re.fullmatch(r"[0-9*#A-D]", digit):
            continue
        label = _normalize_text(parts[1])
        if label:
            parsed.append((digit, label))
    return parsed


def _normalize_text(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", str(text).lower()).strip()


def menu_signature(options: list[tuple[str, str]]) -> str:
    """Stable fingerprint of a menu — the loop-detection currency."""
    canon = "|".join(f"{d}:{l}" for d, l in sorted(options))
    return hashlib.sha1(canon.encode("utf-8")).hexdigest()[:12]


def score_options(
    options: list[tuple[str, str]],
    target_groups: list[list[str]],
    avoid: list[str],
    exclude_digits: set[str] | None = None,
) -> tuple[str, int] | None:
    """Return (digit, priority_group_index) for the best option, or None.

    First option whose label contains a keyword from the highest-priority
    group wins. avoid-listed labels and excluded digits are skipped.
    Deterministic — same menu, same goal, same answer, every call.
    """
    exclude = exclude_digits or set()
    candidates = [
        (d, l)
        for d, l in options
        if d not in exclude and not any(a in l for a in avoid)
    ]
    for gi, group in enumerate(target_groups):
        for digit, label in candidates:
            if any(kw in label for kw in group):
                return (digit, gi)
    return None


def next_move(nav: dict, options: list[tuple[str, str]], goal: dict) -> dict:
    """The whole per-menu decision, as one pure function.

    nav: {"path": [...], "visited": {sig: {"count": n, "pressed": [digits]}},
          "presses": int}
    Returns one of:
      {"action": "press", "digit", "group", "sig", "why"}
      {"action": "ask_model", "sig"}                     # contained-inference gate
      {"action": "dead_end", "reason", "sig"}
    Budgets are checked first; loop policy escalates: revisit -> unexplored
    option -> operator fallback -> dead end.
    """
    limits = goal["limits"]
    sig = menu_signature(options)
    visited = nav.get("visited", {})
    seen = visited.get(sig, {"count": 0, "pressed": []})

    if nav.get("presses", 0) >= limits["max_presses"]:
        return {"action": "dead_end", "reason": "budget_presses", "sig": sig}
    if len(nav.get("path", [])) >= limits["max_depth"]:
        return {"action": "dead_end", "reason": "budget_depth", "sig": sig}

    exclude = set(seen["pressed"]) if seen["count"] > 0 else set()
    hit = score_options(
        options, goal["target_keywords"], goal["avoid_keywords"], exclude
    )
    if hit:
        digit, group = hit
        return {
            "action": "press",
            "digit": digit,
            "group": group,
            "sig": sig,
            "why": "revisit-unexplored" if exclude else "priority-match",
        }

    if seen["count"] == 0:
        # First sight of this menu and nothing matched: hand ONE contained
        # decision to the model rather than pressing blind.
        return {"action": "ask_model", "sig": sig}

    # Looping with no unexplored match left: operator fallback, then give up.
    if goal["accept_operator_fallback"] and "0" not in seen["pressed"]:
        return {
            "action": "press",
            "digit": "0",
            "group": None,
            "sig": sig,
            "why": "operator-fallback",
        }
    return {"action": "dead_end", "reason": "loop_exhausted", "sig": sig}


def record_press(nav: dict, sig: str, options, digit: str, group, why: str) -> dict:
    """Append a breadcrumb and update visit/press state. Returns updated nav."""
    nav = dict(nav)
    visited = {k: dict(v) for k, v in nav.get("visited", {}).items()}
    seen = visited.get(sig, {"count": 0, "pressed": []})
    seen = {"count": seen["count"] + 1, "pressed": list(seen["pressed"]) + [digit]}
    visited[sig] = seen
    nav["visited"] = visited
    nav["path"] = list(nav.get("path", [])) + [
        {
            "sig": sig,
            "options": [f"{d}:{l}" for d, l in options],
            "pressed": digit,
            "matched_group": group,
            "why": why,
        }
    ]
    nav["presses"] = nav.get("presses", 0) + 1
    return nav


def reached_target(nav: dict) -> bool:
    """True when any pressed option matched a target keyword group."""
    return any(p.get("matched_group") is not None for p in nav.get("path", []))


# Recorded-greeting openers. A greeting matching one of these without a live
# cue is an automated system, not a person — the classic false-positive is
# "Thank you for calling the Internal Revenue Service." committed as its own
# turn and classified as a human.
_AUTOMATED_GREETING_MARKERS = (
    "thank you for calling",
    "you have reached",
    "youve reached",
    "welcome to",
    "your call may be",
    "this call may be",
    "your call is important",
    "please listen",
    "para espanol",
)
_LIVE_CUES = (
    "this is",
    "speaking",
    "my name is",
    "how can i help",
    "how may i help",
)


# Bare service greetings: what conversational AI attendants open with. A
# greeting that is ONLY a help phrase (no organization, no name) at the very
# start of a call is as likely an AI attendant as a person — the live false
# positive was USPS's AI saying "How can I help you?" → HUMAN_REACHED at zero
# presses. The remedy is a probe, not a terminal: answer with the goal and
# keep classifying.
_GREETING_FILLERS = (
    "hi", "hello", "hey", "good morning", "good afternoon", "good evening",
    "thanks for calling", "today",
)
_SERVICE_PHRASES = (
    "how can i help you",
    "how may i help you",
    "how can i help",
    "how may i help",
    "how can i assist you",
    "how may i assist you",
    "what can i do for you",
    "what can i help you with",
    "in a few words tell me what youre calling about",
    "tell me what youre calling about",
)


def bare_service_greeting(greeting: str) -> bool:
    """True when the greeting is ONLY a generic help phrase — no identity.

    "How can I help you?"                → True  (probe: maybe an AI attendant)
    "Valley Medical, how can I help?"    → False (org named — real front desk)
    "Pharmacy, this is Dana"             → False (person named)
    "Hello?"                             → False (no service phrase — plain human)
    """
    g = _normalize_text(greeting)
    if not g or not any(p in g for p in _SERVICE_PHRASES):
        return False
    for phrase in _SERVICE_PHRASES:
        g = g.replace(phrase, " ")
    for filler in _GREETING_FILLERS:
        g = g.replace(filler, " ")
    return not g.strip()


def looks_automated(greeting: str) -> bool:
    """True when a claimed human greeting reads like a recorded opener.

    Deterministic guard for the human_answered handler: markers without a
    live cue ("this is", "speaking", ...) mean recorded. A human who answers
    "Thank you for calling Valley Medical, this is Sarah" passes.
    """
    g = _normalize_text(greeting)
    if not g:
        return False
    if any(cue in g for cue in _LIVE_CUES):
        return False
    return any(marker in g for marker in _AUTOMATED_GREETING_MARKERS)


# Verification-challenge verdict tables. Corporate AI attendants are built to
# disclose their nature when asked directly ("am I speaking with a live
# person?"); humans answer affirmatively and reflexively. Machine markers are
# checked first — an explicit disclosure always wins.
_MACHINE_RESPONSE_MARKERS = (
    "virtual assistant",
    "virtual agent",
    "automated assistant",
    "automated system",
    "digital assistant",
    "ai assistant",
    "artificial intelligence",
    "im an ai",
    "i am an ai",
    "im an automated",
    "i am an automated",
    "im a bot",
    "chatbot",
    "not a real person",
    "not a live person",
    "you can say",
    "please say",
    "main menu",
)
_HUMAN_RESPONSE_MARKERS = (
    "yes",
    "yeah",
    "yep",
    "speaking",
    "this is",
    "real person",
    "live person",
    "last time",
    "of course",
    "sure",
    "correct",
    "i am",
    "im a person",
    "who is this",
    "whos calling",
)


def classify_verify_response(text: str) -> str:
    """Classify the reply to the live-person challenge: machine|human|ambiguous.

    Deterministic. A second bare service phrase in response to a direct
    yes/no question is also machine behavior. Ambiguous defaults are the
    caller's policy decision (the handler defaults ambiguous to human —
    mis-transferring to a person is recoverable; hanging up on one is not).
    """
    g = _normalize_text(text)
    if not g:
        return "ambiguous"
    if any(m in g for m in _MACHINE_RESPONSE_MARKERS):
        return "machine"
    if bare_service_greeting(text):
        return "machine"
    if any(m in g for m in _HUMAN_RESPONSE_MARKERS):
        return "human"
    return "ambiguous"


# press_digit is for standalone non-choice instructions ONLY. Option-shaped
# phrasings ("to hear our privacy policy, press two") are menu choices and
# must flow through menu_complete so the scorer — not the model — decides.
# Live failure this guards: USPS's "To hear our privacy policy, press two"
# pressed via press_digit, detouring the call into the privacy recording.
_NON_CHOICE_ACTIONS = (
    "continue",
    "proceed",
    "confirm",
    "accept",
    "connect",
    "repeat",
    "assistance",
    "representative",
    "operator",
    "customer service",
    "agent",
    "speak with someone",
    "stay on the line",
    "remain on the line",
    "english",
)
_OPTION_SHAPE_RE_1 = re.compile(r"\b(?:to|for|if) [a-z0-9 ]+?\bpress\b")
_OPTION_SHAPE_RE_2 = re.compile(r"\bpress \w+ (?:to|for)\b")


def match_field(request_heard: str, fields: dict) -> str | None:
    """Return the label of the field whose keywords match the request, or None."""
    g = _normalize_text(request_heard)
    if not g:
        return None
    for label, spec in (fields or {}).items():
        if any(_normalize_text(kw) in g for kw in spec.get("keywords", [])):
            return label
    return None


_DTMF_REQUEST_MARKERS = ("enter", "press", "keypad", "using your phone", "key in", "type")
_SPEECH_REQUEST_MARKERS = ("say", "tell me", "speak", "what is your", "whats your")


def field_channel_from_request(request_heard: str) -> str | None:
    """Infer the delivery channel the IVR asked for: 'dtmf', 'speech', or None."""
    g = _normalize_text(request_heard)
    if any(m in g for m in _DTMF_REQUEST_MARKERS):
        return "dtmf"
    if any(m in g for m in _SPEECH_REQUEST_MARKERS):
        return "speech"
    return None


def wants_pound(request_heard: str) -> bool:
    """True when the request asks for a pound/hash terminator."""
    g = _normalize_text(request_heard)
    return "pound" in g or "hash" in g


def speak_value(value: str) -> str:
    """Format a field value for TTS: digit-by-digit with spaces."""
    return " ".join(ch for ch in value if ch.isalnum())


def option_shaped_instruction(text: str) -> bool:
    """True when a 'press N' instruction is really a menu option in disguise.

    "Press 1 to continue"                    → False (non-choice action)
    "For further assistance, press one"      → False (toward help/agent)
    "To hear our privacy policy, press two"  → True  (a choice — score it)
    """
    g = _normalize_text(text)
    if "press" not in g:
        return False
    if any(action in g for action in _NON_CHOICE_ACTIONS):
        return False
    return bool(_OPTION_SHAPE_RE_1.search(g) or _OPTION_SHAPE_RE_2.search(g))
