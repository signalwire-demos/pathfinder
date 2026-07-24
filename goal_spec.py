"""Goal spec: the mission — and the field vault — as data.

The model never sees this structure. Handlers read it from global_data["goal"];
the only fragment ever surfaced to the model is goal_label, and only when the
deterministic scorer fails (the contained-inference gate).

Expansion is compile-time inference: if a spec arrives with only goal_label,
the synonym table below builds target_keywords BEFORE the call. An LLM may do
richer expansion at dispatch time; what rides into the call is always a static
list a handler can match against.
"""

from __future__ import annotations

import re

# Synonym floor for common destinations. Ordered groups: first group that
# matches wins, so specific departments outrank generic staff lines.
_SYNONYMS: dict[str, list[list[str]]] = {
    "pharmacy": [["pharmacy", "prescription", "refill"]],
    "medical records": [["medical records", "records", "chart", "documents", "fax"]],
    "billing": [["billing", "payments", "account balance"]],
    "scheduling": [["scheduling", "appointment"]],
    "dme": [
        ["dme", "durable medical", "medical equipment", "supplies", "devices"],
        ["medical records", "records", "documents", "chart", "fax"],
        ["physician", "doctor", "provider", "clinical staff"],
    ],
    "human": [
        ["operator", "representative", "front desk", "receptionist", "staff"],
    ],
}

_DEFAULT_AVOID = [
    "survey",
    "espanol",
    "spanish",
    "directory",
    "hours and location",
    "privacy policy",
    "terms and conditions",
    "our website",
]

_DEFAULT_VERIFY_CHALLENGE = "Hi, am I speaking with a live person?"

# Field vault: canonical labels with default request-matching keywords and
# permitted delivery channels. The model only ever handles these LABELS —
# values are handler-side data emitted directly as platform actions.
CANONICAL_FIELDS: dict[str, dict] = {
    "account_number": {"keywords": ["account number", "account"], "channels": ["dtmf", "speech"]},
    "member_id": {"keywords": ["member id", "member number"], "channels": ["dtmf", "speech"]},
    "reference_number": {"keywords": ["reference number", "reference", "confirmation number"], "channels": ["dtmf", "speech"]},
    "order_number": {"keywords": ["order number"], "channels": ["dtmf", "speech"]},
    "claim_number": {"keywords": ["claim number", "claim id"], "channels": ["dtmf", "speech"]},
    "zip_code": {"keywords": ["zip", "postal code"], "channels": ["dtmf", "speech"]},
    "phone_number": {"keywords": ["phone number", "callback number", "number on the account", "telephone number"], "channels": ["dtmf", "speech"]},
    "date_of_birth": {"keywords": ["date of birth", "birth date", "birthday"], "channels": ["dtmf", "speech"]},
    "ssn_last4": {"keywords": ["last four of your social", "last four digits", "last four of your social security"], "channels": ["dtmf"]},
    "pin": {"keywords": ["pin", "passcode"], "channels": ["dtmf"]},
    "extension": {"keywords": ["extension"], "channels": ["dtmf"]},
}

_DTMF_VALUE_RE = re.compile(r"[0-9*#A-Da-d]+")


def _normalize_fields(raw_fields: dict, allow_full_ssn: bool) -> dict:
    """Validate and default the field vault. Raises ValueError at store time
    so a bad vault fails the dispatch, never a live call."""
    fields: dict[str, dict] = {}
    for label, spec in (raw_fields or {}).items():
        label = str(label).lower().strip()
        if label == "ssn" and not allow_full_ssn:
            raise ValueError(
                "full SSN is refused by default; set allow_full_ssn=true to override"
            )
        spec = dict(spec) if isinstance(spec, dict) else {"value": spec}
        value = re.sub(r"[\s().\-]", "", str(spec.get("value", "")))
        if not value:
            raise ValueError(f"field {label!r} has no value")
        canonical = CANONICAL_FIELDS.get(label, {})
        keywords = spec.get("keywords") or canonical.get("keywords")
        if not keywords:
            raise ValueError(f"custom field {label!r} must declare keywords")
        channels = spec.get("channels") or canonical.get("channels") or ["dtmf", "speech"]
        if "dtmf" in channels and not _DTMF_VALUE_RE.fullmatch(value):
            raise ValueError(f"field {label!r} value is not DTMF-safe")
        terminator = spec.get("terminator", "auto")
        if terminator not in ("auto", "#", "*", "none"):
            terminator = "auto"
        fields[label] = {
            "value": value,
            "keywords": [str(k).lower() for k in keywords],
            "channels": list(channels),
            "terminator": terminator,
            "max_attempts": int(spec.get("max_attempts", 2)),
        }
    return fields

_DEFAULT_LIMITS = {
    "max_depth": 5,
    "max_presses": 10,
    "max_seconds": 300,
    "dtmf_gap": "w",  # 500ms between consecutive tones; "W" (1s) for slow decoders
}

_DEFAULT_VERBAL = {
    "company_name": "",
    "purpose_phrase": "",
    "may_answer_yes_no": True,
    "max_words": 12,
}

_REPORT = {"type": "report"}


def normalize_goal(raw: dict) -> dict:
    """Fill defaults and expand keywords; returns a complete, static goal spec."""
    goal = dict(raw or {})
    label = goal.get("goal_label", "a live human")

    keywords = goal.get("target_keywords")
    if not keywords:
        lowered = label.lower()
        for key, groups in _SYNONYMS.items():
            if key in lowered:
                keywords = [list(g) for g in groups]
                break
        else:
            keywords = [list(_SYNONYMS["human"][0])]
    # Always terminate the priority list with the operator group so "any staff"
    # is the built-in last resort before the digit-0 fallback.
    operator_group = list(_SYNONYMS["human"][0])
    if operator_group not in keywords:
        keywords = list(keywords) + [operator_group]

    limits = {**_DEFAULT_LIMITS, **(goal.get("limits") or {})}
    if limits.get("dtmf_gap") not in ("w", "W"):
        limits["dtmf_gap"] = "w"

    return {
        "goal_label": label,
        "target_keywords": [[k.lower() for k in g] for g in keywords],
        "avoid_keywords": [
            k.lower() for k in (goal.get("avoid_keywords") or _DEFAULT_AVOID)
        ],
        "accept_operator_fallback": goal.get("accept_operator_fallback", True),
        "verbal_policy": {**_DEFAULT_VERBAL, **(goal.get("verbal_policy") or {})},
        "limits": limits,
        "voicemail_drop_script": goal.get("voicemail_drop_script", ""),
        # AI-attendant verification: bare service greetings trigger a spoken
        # live-person challenge; strict mode challenges every candidate.
        "strict_human_verification": bool(goal.get("strict_human_verification", False)),
        "verify_challenge_phrase": goal.get(
            "verify_challenge_phrase", _DEFAULT_VERIFY_CHALLENGE
        ),
        "on_goal": goal.get("on_goal") or _REPORT,
        "on_human": goal.get("on_human") or goal.get("on_goal") or _REPORT,
        "on_voicemail": goal.get("on_voicemail") or _REPORT,
        "on_dead_end": goal.get("on_dead_end") or _REPORT,
        # "continue" treats a confirmed AI attendant as a voice-driven menu:
        # answer_verbally toward the goal (attendants route on request).
        "on_ai_attendant": goal.get("on_ai_attendant") or {"type": "continue"},
        # Field vault: labeled values the handler can supply to the IVR.
        "fields": _normalize_fields(
            goal.get("fields") or {}, bool(goal.get("allow_full_ssn", False))
        ),
        # When a field exhausts max_attempts: press 0 ("operator") or end
        # the call ("dead_end").
        "on_field_failure": (
            goal.get("on_field_failure")
            if goal.get("on_field_failure") in ("operator", "dead_end")
            else "operator"
        ),
    }
