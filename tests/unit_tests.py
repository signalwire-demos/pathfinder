"""Pure-function unit tests for Pathfinder's engine modules.

Run directly: python pathfinder/tests/unit_tests.py — exit code is the failure
count; every line prints PASS/FAIL for the rig tally.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from goal_spec import normalize_goal
from nav_engine import (
    bare_service_greeting,
    classify_verify_response,
    looks_automated,
    menu_signature,
    field_channel_from_request,
    match_field,
    next_move,
    option_shaped_instruction,
    speak_value,
    wants_pound,
    pace_digits,
    parse_options,
    reached_target,
    record_press,
    score_options,
)
from verbal_policy import validate_reply, yes_no_appropriate

failures = 0


def check(desc, got, want=True):
    global failures
    if got == want:
        print(f"  PASS  {desc}")
    else:
        print(f"  FAIL  {desc} (got {got!r}, want {want!r})")
        failures += 1


GOAL = normalize_goal(
    {
        "goal_label": "pharmacy department human",
        "verbal_policy": {
            "company_name": "Appy Medical",
            "purpose_phrase": "calling about a documentation request",
        },
        "limits": {"max_depth": 3, "max_presses": 4},
    }
)

# ── pacing ────────────────────────────────────────────────────────────────
check("pace: consecutive digits get w", pace_digits("1234"), "1w2w3w4")
check("pace: explicit W preserved", pace_digits("12W34"), "1w2W3w4")
check("pace: single digit untouched", pace_digits("2"), "2")
check("pace: slow gap W", pace_digits("12", "W"), "1W2")
check("pace: bad gap falls back to w", pace_digits("12", "x"), "1w2")

# ── goal expansion ────────────────────────────────────────────────────────
check("goal: pharmacy synonyms expanded", GOAL["target_keywords"][0], ["pharmacy", "prescription", "refill"])
check("goal: operator group appended last", "operator" in GOAL["target_keywords"][-1])
check("goal: dtmf_gap default w", GOAL["limits"]["dtmf_gap"], "w")
check(
    "goal: bad dtmf_gap rejected",
    normalize_goal({"limits": {"dtmf_gap": "x"}})["limits"]["dtmf_gap"],
    "w",
)

# ── parsing and scoring ───────────────────────────────────────────────────
OPTS = parse_options(["1:Billing", "2:Medical Records", "3:Pharmacy!", "bad", "9x:oops"])
check("parse: malformed entries dropped", [d for d, _ in OPTS], ["1", "2", "3"])
check("parse: labels normalized", OPTS[2][1], "pharmacy")
check("score: priority group wins", score_options(OPTS, GOAL["target_keywords"], GOAL["avoid_keywords"]), ("3", 0))
check("score: avoid list skips", score_options(OPTS, [["billing"]], ["billing"]), None)
check("score: exclusion honored", score_options(OPTS, GOAL["target_keywords"], [], {"3"}), None)
check("signature: order-insensitive", menu_signature(OPTS), menu_signature(list(reversed(OPTS))))

# ── next_move: match, gate, loop, operator, budgets ───────────────────────
NAV0 = {"path": [], "visited": {}, "presses": 0}
mv = next_move(NAV0, OPTS, GOAL)
check("move: first sight match presses", (mv["action"], mv["digit"]), ("press", "3"))

NOMATCH = parse_options(["1:sales", "2:marketing"])
mv = next_move(NAV0, NOMATCH, GOAL)
check("move: no match gates to model", mv["action"], "ask_model")

sig = menu_signature(NOMATCH)
nav = record_press(NAV0, sig, NOMATCH, "1", None, "model:test")
mv = next_move(nav, NOMATCH, GOAL)
check("move: looped menu falls to operator", (mv["action"], mv["digit"], mv["why"]), ("press", "0", "operator-fallback"))

nav2 = record_press(nav, sig, NOMATCH, "0", None, "operator-fallback")
mv = next_move(nav2, NOMATCH, GOAL)
check("move: loop exhausted dead-ends", (mv["action"], mv["reason"]), ("dead_end", "loop_exhausted"))

busted = {"path": [], "visited": {}, "presses": 4}
check("move: press budget dead-ends", next_move(busted, OPTS, GOAL)["reason"], "budget_presses")
deep = {"path": [{}] * 3, "visited": {}, "presses": 0}
check("move: depth budget dead-ends", next_move(deep, OPTS, GOAL)["reason"], "budget_depth")

check("reached_target: false on model-picked path", reached_target(nav), False)
navt = record_press(NAV0, "s", OPTS, "3", 0, "priority-match")
check("reached_target: true on keyword match", reached_target(navt), True)

# ── automated-greeting guard ──────────────────────────────────────────────
check("guard: IRS-style greeting is automated",
      looks_automated("Thank you for calling the Internal Revenue Service."), True)
check("guard: 'you've reached' is automated",
      looks_automated("You've reached Valley Medical."), True)
check("guard: recording notice is automated",
      looks_automated("Welcome to Valley Medical. Your call may be recorded."), True)
check("guard: personal greeting is live",
      looks_automated("Pharmacy, this is Dana"), False)
check("guard: marker + live cue is live",
      looks_automated("Thank you for calling Valley Medical, this is Sarah"), False)
check("guard: bare hello is live", looks_automated("Hello?"), False)
check("guard: empty greeting passes through", looks_automated(""), False)

# ── bare-service-greeting probe ───────────────────────────────────────────
check("probe: bare 'How can I help you?' flagged",
      bare_service_greeting("How can I help you?"), True)
check("probe: with filler still bare",
      bare_service_greeting("Hi! How may I assist you today?"), True)
check("probe: org named is NOT bare",
      bare_service_greeting("Valley Medical, how can I help?"), False)
check("probe: person named is NOT bare",
      bare_service_greeting("Pharmacy, this is Dana"), False)
check("probe: plain hello is NOT bare",
      bare_service_greeting("Hello?"), False)
check("probe: empty is NOT bare", bare_service_greeting(""), False)

# ── verify-challenge verdicts ─────────────────────────────────────────────
check("verify: explicit AI disclosure is machine",
      classify_verify_response("I'm a virtual assistant, but I can help you today."), "machine")
check("verify: automated-system phrasing is machine",
      classify_verify_response("This is an automated system. You can say things like track a package."), "machine")
check("verify: second bare service phrase is machine",
      classify_verify_response("How can I help you today?"), "machine")
check("verify: plain yes is human", classify_verify_response("Yes?"), "human")
check("verify: 'speaking' is human", classify_verify_response("This is Dana speaking."), "human")
check("verify: confused reply is ambiguous",
      classify_verify_response("uh what do you need"), "ambiguous")
check("verify: empty is ambiguous", classify_verify_response(""), "ambiguous")

# ── option-shaped press_digit guard ───────────────────────────────────────
check("option-shape: privacy-policy press is a choice",
      option_shaped_instruction("To hear our privacy policy, press two."), True)
check("option-shape: 'press 1 to continue' is a non-choice",
      option_shaped_instruction("Press 1 to continue."), False)
check("option-shape: 'for further assistance press one' allowed",
      option_shaped_instruction("For further assistance, please press one."), False)
check("option-shape: 'press 2 for billing' is a choice",
      option_shaped_instruction("Press 2 for billing questions."), True)
check("option-shape: no press keyword passes",
      option_shaped_instruction("Please hold."), False)

# ── verbal policy ─────────────────────────────────────────────────────────
check("verbal: yes approved", validate_reply("yes", GOAL, [])[0], True)
check("verbal: identity phrase approved", validate_reply("Appy Medical calling about a documentation request", GOAL, [])[0], True)
check("verbal: menu vocab approved", validate_reply("pharmacy", GOAL, ["pharmacy", "billing"])[0], True)
check("verbal: digits rejected", validate_reply("extension 12345", GOAL, [])[1], "digits_forbidden")
check("verbal: off-vocabulary rejected", validate_reply("the weather is lovely today", GOAL, [])[0], False)
check("verbal: over-length rejected", validate_reply("yes " * 13, GOAL, [])[1], "too_long")
check("verbal: empty rejected", validate_reply("", GOAL, [])[1], "empty")

# ── question-aware verbal policy (Ford Motor Credit lessons) ──────────────
FORD_Q = "Please tell me the reason for your call today. You can say things like make a phone payment."
check("verbal: echoing the system's suggested phrase approved",
      validate_reply("make a phone payment", GOAL, [], FORD_Q)[0], True)
check("verbal: natural echo with glue approved",
      validate_reply("I would like to make a phone payment", GOAL, [], FORD_Q)[0], True)
check("verbal: bare yes REJECTED for open question",
      validate_reply("Yes.", GOAL, [], FORD_Q)[1], "not_responsive_yes_no")
check("verbal: bare yes fine for yes/no question",
      validate_reply("Yes.", GOAL, [], "Are you a provider?")[0], True)
check("verbal: menu options echo approved",
      validate_reply("give me menu options", GOAL, [],
                     "So what can I help you with? You can also say give me menu options.")[0], True)
check("yes_no: open 'tell me' question inappropriate",
      yes_no_appropriate("Please tell me the reason for your call"), False)
check("yes_no: 'are you' question appropriate",
      yes_no_appropriate("Are you the patient?"), True)
check("yes_no: 'can you tell me what...' still open",
      yes_no_appropriate("Can you tell me what you need?"), False)
check("yes_no: empty question allowed", yes_no_appropriate(""), True)

# ── field vault ───────────────────────────────────────────────────────────
VAULT = normalize_goal({"fields": {"account_number": {"value": "99-887 766.55"},
                                   "zip_code": {"value": "84109"}}})["fields"]
check("vault: separators stripped from value", VAULT["account_number"]["value"], "9988776655")
check("vault: canonical keywords defaulted", "account number" in VAULT["account_number"]["keywords"])
check("field match: account request → account_number",
      match_field("Please enter your account number followed by the pound sign.", VAULT), "account_number")
check("field match: zip request → zip_code", match_field("Say your zip code.", VAULT), "zip_code")
check("field match: unrelated request → None", match_field("Please hold.", VAULT), None)
check("channel: 'enter' means dtmf", field_channel_from_request("Please enter your account number"), "dtmf")
check("channel: 'say' means speech", field_channel_from_request("Please say your zip code"), "speech")
check("channel: ambiguous is None", field_channel_from_request("Your account number please"), None)
check("pound: detected", wants_pound("followed by the pound sign"), True)
check("pound: absent", wants_pound("enter your zip code"), False)
check("speak: digit-by-digit", speak_value("84109"), "8 4 1 0 9")

sys.exit(failures)
