"""Verbal reply policy — the only gate through which speech can happen.

The model proposes; this validates; the platform speaks. The model's own
spoken channel stays empty on every turn of the call.

Two live lessons baked in (Ford Motor Credit call, 2026-07-24):
- The QUESTION feeds the vocabulary. When the IVR says "you can say things
  like make a phone payment", echoing its own suggested phrase is the safest
  possible speech — rejecting it forced the model to hunt for anything that
  passed.
- Bare yes/no must be RESPONSIVE. "Yes." always passed the old vocabulary
  check, so the model used it to answer an open-ended "tell me the reason
  for your call" — a non-answer spoken aloud. Yes/no is now allowed only
  when the question is actually a yes/no question.
"""

from __future__ import annotations

import re

_YES_NO = {"yes", "no", "yeah", "correct", "nope", "yep"}

# Question shapes that a bare yes/no genuinely answers.
_YES_NO_QUESTION_MARKERS = (
    "are you",
    "is this",
    "is that",
    "is it",
    "am i",
    "do you",
    "did you",
    "does",
    "would you",
    "could you",
    "can you",
    "will you",
    "have you",
    "was that",
    "right",
    "correct",
)

# Open-ended shapes where yes/no is a non-answer even if other markers match
# ("can you tell me the reason..." contains "can you" but wants substance).
_OPEN_QUESTION_MARKERS = (
    "what",
    "which",
    "why",
    "tell me",
    "reason for",
    "describe",
    "you can say",
    "say things like",
    "how can i help",
    "how may i help",
    "help you with",
)


def _tokens(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9 ]", " ", str(text).lower()).split()


def yes_no_appropriate(question: str) -> bool:
    """True when a bare yes/no answers the question asked.

    Empty question → allow (no information to judge against). Open-ended
    markers veto; otherwise a yes/no interrogative shape must be present.
    """
    q = " ".join(_tokens(question))
    if not q:
        return True
    if any(m in q for m in _OPEN_QUESTION_MARKERS):
        return False
    return any(m in q for m in _YES_NO_QUESTION_MARKERS)


def build_vocabulary(
    goal: dict, current_menu_labels: list[str], question: str = ""
) -> set[str]:
    """Allowed words: the question's own words ∪ heard menu words ∪ goal
    keywords ∪ identity phrases ∪ yes/no ∪ connective glue."""
    vp = goal.get("verbal_policy", {})
    vocab: set[str] = set()
    vocab.update(_tokens(question))  # echoing the system's own words is safe
    for label in current_menu_labels:
        vocab.update(_tokens(label))
    for group in goal.get("target_keywords", []):
        for kw in group:
            vocab.update(_tokens(kw))
    vocab.update(_tokens(vp.get("company_name", "")))
    vocab.update(_tokens(vp.get("purpose_phrase", "")))
    if vp.get("may_answer_yes_no", True):
        vocab.update(_YES_NO)
    # Connective glue so natural phrases pass ("I'd like to make a payment")
    vocab.update({
        "i", "im", "id", "am", "a", "an", "the", "to", "for", "about",
        "calling", "please", "would", "like", "need", "want", "my", "me",
        "with", "speak", "talk",
    })
    return vocab


def validate_reply(
    proposal: str, goal: dict, current_menu_labels: list[str], question: str = ""
) -> tuple[bool, str]:
    """Return (approved, reason). Deterministic, unit-testable.

    Rejects: empty, over length, digit strings (numbers travel by DTMF or
    not at all), bare yes/no to an open question, words outside the allowed
    vocabulary.
    """
    words = _tokens(proposal)
    if not words:
        return False, "empty"
    vp = goal.get("verbal_policy", {})
    if len(words) > vp.get("max_words", 12):
        return False, "too_long"
    if re.search(r"\d", proposal):
        return False, "digits_forbidden"
    if all(w in _YES_NO for w in words) and not yes_no_appropriate(question):
        return False, "not_responsive_yes_no"
    vocab = build_vocabulary(goal, current_menu_labels, question)
    off = [w for w in words if w not in vocab]
    if off:
        return False, f"off_vocabulary:{','.join(off[:3])}"
    return True, "ok"
