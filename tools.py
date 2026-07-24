"""Pathfinder SWAIG tools — the model's entire world.

Eight tools; select_option is registered INACTIVE and only exists (from the
model's perspective) when the menu_complete handler activates it for one
decision. Every handler returns a FunctionResult whose actions — DTMF, speech,
transfer, hangup — are the only consequential surface on the call.
"""

from __future__ import annotations

import functools
import json
import logging
from typing import TYPE_CHECKING

from signalwire import FunctionResult

from nav_engine import (
    bare_service_greeting,
    classify_verify_response,
    field_channel_from_request,
    looks_automated,
    match_field,
    menu_signature,
    next_move,
    option_shaped_instruction,
    pace_digits,
    parse_options,
    reached_target,
    record_press,
    speak_value,
    valid_dtmf,
    wants_pound,
)
from nav_engine import _normalize_text as _norm_text
from ids import job_tag
from verbal_policy import validate_reply

if TYPE_CHECKING:
    from signalwire import AgentBase

logger = logging.getLogger(__name__)


def _trace(event: str, gd: dict, **fields) -> None:
    """One greppable line per decision: what was caught, how we reacted.

    Format: [PF] <event> {json fields}. No sensitive data flows through
    Pathfinder, so args are logged verbatim — they ARE the debug value.
    """
    fields["job"] = job_tag(gd.get("job_id"))
    logger.info(
        "[PF] %s %s",
        event,
        json.dumps(fields, default=str, sort_keys=True, ensure_ascii=False),
    )


def _verbose(fn):
    """Verbose mode (PATHFINDER_LOG_LEVEL=DEBUG): full audit of every handler.

    Logs the raw model-provided args on the way in ([PF] >>) and the complete
    FunctionResult — response text plus every platform action we return — on
    the way out ([PF] <<). Together with the INFO _trace lines this is the
    everything-we-heard / everything-we-did stream.
    """

    @functools.wraps(fn)
    def wrapper(args, raw_data):
        logger.debug(
            "[PF] >> %s args=%s",
            fn.__name__,
            json.dumps(args or {}, default=str, ensure_ascii=False),
        )
        result = fn(args, raw_data)
        try:
            logger.debug(
                "[PF] << %s result=%s",
                fn.__name__,
                json.dumps(result.to_dict(), default=str, ensure_ascii=False),
            )
        except Exception:  # a log line must never break a live call
            logger.debug("[PF] << %s result=<unserializable>", fn.__name__)
        return result

    return wrapper

STEP_FUNCTIONS = [
    "ivr_wait",
    "menu_complete",
    "press_digit",
    "select_option",  # inactive until the scorer fails (toggle_functions)
    "provide_field",  # supplies vault values; model handles labels only
    "answer_verbally",
    "human_answered",
    "voicemail_detected",
    "dead_end",
]


def _gd(raw_data) -> dict:
    return (raw_data or {}).get("global_data") or {}


def _nav(gd: dict) -> dict:
    nav = gd.get("nav")
    return dict(nav) if isinstance(nav, dict) else {"path": [], "visited": {}, "presses": 0}


def _send_digits_swml(digits: str) -> dict:
    return {
        "version": "1.0.0",
        "sections": {"main": [{"send_digits": {"digits": digits}}]},
    }


def _terminal(gd: dict, nav: dict, policy: dict, status: str, detail: str) -> FunctionResult:
    """Build the terminal FunctionResult for an outcome policy.

    Every terminal persists final_outcome + breadcrumbs first, then acts:
      transfer → swml_transfer (SWML/agent dest) or connect (tel/sip dest)
      report   → user_event + hangup (optional voicemail drop script spoken first)
    """
    outcome = {
        "status": status,
        "detail": detail,
        "path": nav.get("path", []),
        "presses": nav.get("presses", 0),
    }
    result = FunctionResult(response="", post_process=False).update_global_data(
        {"nav": nav, "final_outcome": outcome}
    )
    ptype = (policy or {}).get("type", "report")
    dest = (policy or {}).get("dest", "")
    effective = "transfer" if (ptype == "transfer" and dest) else "report"
    trace_fields = {
        "status": status,
        "detail": detail,
        "policy": ptype,
        "effective": effective,
        "presses": nav.get("presses", 0),
        "path": " > ".join(p.get("pressed", "?") for p in nav.get("path", [])) or "(none)",
    }
    if dest:
        trace_fields["dest"] = dest
    if ptype == "transfer" and not dest:
        trace_fields["warning"] = "transfer requested but dest empty — reporting instead"
    _trace("terminal", gd, **trace_fields)
    if ptype == "transfer" and dest:
        summary = f"Pathfinder outcome: {status}. Path: " + " > ".join(
            p["pressed"] for p in nav.get("path", [])
        )
        if dest.startswith(("tel:", "sip:", "+")):
            return result.connect(dest, final=True)
        return result.swml_transfer(dest, ai_response=summary, final=True)
    result.swml_user_event({"pathfinder": outcome})
    goal = gd.get("goal") or {}
    if status == "VOICEMAIL" and goal.get("voicemail_drop_script"):
        result.say(goal["voicemail_drop_script"])
    return result.hangup()


def register_tools(agent: AgentBase) -> None:

    @agent.tool(
        name="ivr_wait",
        description=(
            "Automated audio is still playing (greeting, hold message, menu option, "
            "music). Call this and stay silent. Pass what you just heard, verbatim. "
            "Your spoken text MUST be ''."
        ),
        fillers=[],
        parameters={
            "type": "object",
            "properties": {
                "heard": {
                    "type": "string",
                    "description": "The automated audio you just heard, verbatim (logging only).",
                }
            },
        },
    )
    @_verbose
    def ivr_wait(args, raw_data):
        _trace(
            "ivr_wait",
            _gd(raw_data),
            caught=((args or {}).get("heard") or "")[:300],
            reacted="stay silent, keep listening",
        )
        return FunctionResult(response=None, post_process=False).replace_in_history(True)

    @agent.tool(
        name="menu_complete",
        description=(
            "The menu has finished playing. Report every option you heard as a "
            "'digit:label' string (e.g. '2:medical records'). The system chooses "
            "and presses. Your spoken text MUST be ''."
        ),
        fillers=[],
        parameters={
            "type": "object",
            "properties": {
                "heard_options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Every option heard, each as 'digit:label'.",
                }
            },
            "required": ["heard_options"],
        },
    )
    @_verbose
    def menu_complete(args, raw_data):
        gd = _gd(raw_data)
        goal = gd.get("goal") or {}
        nav = _nav(gd)
        raw_options = (args or {}).get("heard_options") or []
        options = parse_options(raw_options)
        if not options:
            _trace("menu_complete", gd, caught=raw_options, reacted="unparseable — asked model to re-report")
            return FunctionResult(
                response="No usable options parsed. Keep listening and report the menu again as digit:label pairs.",
                post_process=False,
            )
        move = next_move(nav, options, goal)
        _trace(
            "menu_complete",
            gd,
            caught=raw_options,
            parsed=[f"{d}:{l}" for d, l in options],
            sig=move["sig"],
            reacted=move["action"],
            digit=move.get("digit"),
            why=move.get("why") or move.get("reason"),
        )

        if move["action"] == "dead_end":
            return _terminal(gd, nav, goal.get("on_dead_end"), "DEAD_END", move["reason"])

        if move["action"] == "ask_model":
            # Contained-inference gate: reveal the goal label, activate the
            # selection tool for exactly one decision.
            nav["awaiting_selection"] = {
                "sig": move["sig"],
                "digits": [d for d, _ in options],
                "labels": [l for _, l in options],
            }
            return (
                FunctionResult(
                    response=(
                        "No option matched the objective. Objective: reach "
                        f"{goal.get('goal_label', 'a live human')}. Pick the single "
                        "option most likely to lead there and call "
                        "select_option(digit, rationale). Spoken text ''."
                    ),
                    post_process=False,
                )
                .update_global_data({"nav": nav})
                .toggle_functions([{"function": "select_option", "active": True}])
            )

        nav = record_press(nav, move["sig"], options, move["digit"], move["group"], move["why"])
        nav.pop("awaiting_selection", None)
        gap = (goal.get("limits") or {}).get("dtmf_gap", "w")
        paced = pace_digits(move["digit"], gap)
        _trace("dtmf_send", gd, digits=move["digit"], paced=paced, source="menu_complete")
        return (
            FunctionResult(
                response="Option pressed. Keep listening silently.", post_process=False
            )
            .update_global_data({"nav": nav})
            .execute_swml(_send_digits_swml(paced))
        )

    @agent.tool(
        name="press_digit",
        description=(
            "ONLY for single non-choice instructions: 'press 1 to continue', "
            "'press pound to connect'. You never choose between departments — "
            "multi-option menus go to menu_complete. Spoken text MUST be ''."
        ),
        fillers=[],
        parameters={
            "type": "object",
            "properties": {
                "digits": {
                    "type": "string",
                    "description": "The digits the system asked for. Pacing is automatic.",
                },
                "instruction_heard": {
                    "type": "string",
                    "description": "The instruction, verbatim (logging only).",
                },
            },
            "required": ["digits", "instruction_heard"],
        },
    )
    @_verbose
    def press_digit(args, raw_data):
        gd = _gd(raw_data)
        goal = gd.get("goal") or {}
        nav = _nav(gd)
        digits = ((args or {}).get("digits") or "").strip()
        heard = (args or {}).get("instruction_heard") or ""
        if nav.get("awaiting_selection"):
            _trace("press_digit", gd, caught=heard, digits=digits,
                   reacted="blocked — selection pending, redirected to select_option")
            return FunctionResult(
                response="A menu selection is pending — call select_option instead.",
                post_process=False,
            )
        if not valid_dtmf(digits):
            _trace("press_digit", gd, caught=heard, digits=digits, reacted="rejected — invalid DTMF")
            return FunctionResult(
                response="Invalid digits. Use only 0-9, *, #.", post_process=False
            )
        # Data requests are the field vault's job, never a navigation press
        # (the Ford empty-digits fumble: "enter your account number" tried
        # through press_digit with nothing to press).
        if match_field(heard, goal.get("fields") or {}):
            _trace("press_digit", gd, caught=heard, digits=digits,
                   reacted="rejected — data request, routed to provide_field")
            return FunctionResult(
                response="That is a request for data on file — call provide_field instead.",
                post_process=False,
            )
        # Option-shaped instructions are menu choices in disguise — the scorer
        # decides those, not the model. Also refuse goal-avoid detours
        # ("press two for our privacy policy").
        heard_norm = _norm_text(heard)
        if option_shaped_instruction(heard) or any(
            a in heard_norm for a in goal.get("avoid_keywords", [])
        ):
            _trace("press_digit", gd, caught=heard, digits=digits,
                   reacted="rejected — option-shaped/avoid-listed, routed to menu_complete")
            return FunctionResult(
                response=(
                    "That is a menu option, not a standalone instruction. Do not "
                    "press it directly — keep listening, then report ALL options "
                    "with menu_complete(heard_options=[...]) and the system will choose."
                ),
                post_process=False,
            )
        if nav.get("presses", 0) >= (goal.get("limits") or {}).get("max_presses", 10):
            return _terminal(gd, nav, goal.get("on_dead_end"), "DEAD_END", "budget_presses")
        nav["presses"] = nav.get("presses", 0) + 1
        nav["path"] = list(nav.get("path", [])) + [
            {"sig": "instruction", "pressed": digits, "matched_group": None,
             "why": heard[:80]}
        ]
        gap = (goal.get("limits") or {}).get("dtmf_gap", "w")
        paced = pace_digits(digits, gap)
        _trace("press_digit", gd, caught=heard, digits=digits, paced=paced, reacted="pressed")
        return (
            FunctionResult(response="Pressed. Keep listening silently.", post_process=False)
            .update_global_data({"nav": nav})
            .execute_swml(_send_digits_swml(paced))
        )

    @agent.tool(
        name="select_option",
        description=(
            "Choose a menu option when the system has asked you to. Only valid "
            "immediately after the system requests it. Spoken text MUST be ''."
        ),
        fillers=[],
        parameters={
            "type": "object",
            "properties": {
                "digit": {"type": "string", "description": "One digit from the reported menu."},
                "rationale": {"type": "string", "description": "One sentence: why this option."},
            },
            "required": ["digit", "rationale"],
        },
        active=False,  # exists in schema only after menu_complete activates it
    )
    @_verbose
    def select_option(args, raw_data):
        gd = _gd(raw_data)
        goal = gd.get("goal") or {}
        nav = _nav(gd)
        pending = nav.get("awaiting_selection")
        digit = ((args or {}).get("digit") or "").strip()
        off = FunctionResult(response=None, post_process=False).toggle_functions(
            [{"function": "select_option", "active": False}]
        )
        rationale = ((args or {}).get("rationale") or "")[:120]
        if not pending:
            _trace("select_option", gd, caught=digit, rationale=rationale,
                   reacted="stale — no selection pending, gate deactivated")
            return off  # stale call — deactivate and ignore
        if digit not in pending["digits"]:
            _trace("select_option", gd, caught=digit, rationale=rationale,
                   menu=pending["digits"], reacted="rejected — digit not in reported menu")
            # keep the gate open, digit must come from the reported menu
            return FunctionResult(
                response=f"'{digit}' was not in the menu. Choose one of: {', '.join(pending['digits'])}.",
                post_process=False,
            )
        options = list(zip(pending["digits"], pending["labels"]))
        nav = record_press(nav, pending["sig"], options, digit, None, f"model:{rationale}")
        nav.pop("awaiting_selection", None)
        gap = (goal.get("limits") or {}).get("dtmf_gap", "w")
        paced = pace_digits(digit, gap)
        _trace("select_option", gd, caught=digit, rationale=rationale, paced=paced,
               reacted="accepted — pressed and gate deactivated")
        return (
            off.update_global_data({"nav": nav})
            .execute_swml(_send_digits_swml(paced))
        )

    @agent.tool(
        name="provide_field",
        description=(
            "The system asked for caller data (account number, zip code, date "
            "of birth, member ID, ...). Identify WHICH field was requested and "
            "call this — the system enters or speaks the value itself; you "
            "never see or say it. Spoken text MUST be ''."
        ),
        fillers=[],
        parameters={
            "type": "object",
            "properties": {
                "field_label": {
                    "type": "string",
                    "description": (
                        "The field the system asked for. Known labels: "
                        "account_number, member_id, reference_number, "
                        "order_number, claim_number, zip_code, phone_number, "
                        "date_of_birth, ssn_last4, pin, extension."
                    ),
                },
                "request_heard": {
                    "type": "string",
                    "description": "The system's request, verbatim.",
                },
            },
            "required": ["field_label", "request_heard"],
        },
    )
    def provide_field(args, raw_data):
        # NOTE: deliberately NOT @_verbose — the result carries the value in
        # its actions, and verbose result dumps must never leak it to logs.
        gd = _gd(raw_data)
        goal = gd.get("goal") or {}
        nav = _nav(gd)
        label = ((args or {}).get("field_label") or "").lower().strip()
        request = ((args or {}).get("request_heard") or "")[:300]
        fields = goal.get("fields") or {}
        spec = fields.get(label)
        if not spec:
            _trace("provide_field", gd, caught=request, field=label,
                   reacted="refused — no such field on file")
            return FunctionResult(
                response=(
                    "Nothing on file for that. Stay silent with ivr_wait() — "
                    "these systems fall back to a menu or an agent."
                ),
                post_process=False,
            )
        # Cross-check: the heard request must actually ask for THIS field —
        # stops the model pairing the wrong value with a request.
        if request and match_field(request, {label: spec}) != label:
            _trace("provide_field", gd, caught=request, field=label,
                   reacted="refused — request does not match that field")
            return FunctionResult(
                response=(
                    "The request you heard does not match that field. Re-check "
                    "which value the system asked for."
                ),
                post_process=False,
            )
        # Attempt budget: the IVR rejecting the value brings the model back
        # here; past max_attempts the failure policy takes over.
        attempts = dict(nav.get("field_attempts") or {})
        used = int(attempts.get(label, 0))
        if used >= spec.get("max_attempts", 2):
            policy = goal.get("on_field_failure", "operator")
            _trace("provide_field", gd, caught=request, field=label,
                   attempt=used + 1,
                   reacted=f"attempts exhausted — {policy} fallback")
            if policy == "dead_end":
                return _terminal(gd, nav, goal.get("on_dead_end"),
                                 "DEAD_END", f"field_failed:{label}")
            return (
                FunctionResult(
                    response=(
                        "That value keeps being rejected. Pressed 0 for an "
                        "operator — keep listening silently."
                    ),
                    post_process=False,
                )
                .update_global_data({"nav": nav})
                .execute_swml(_send_digits_swml("0"))
            )
        # Channel: what the request asked for, constrained to what the field
        # permits. Ambiguous → DTMF when allowed (universally decoded).
        asked = field_channel_from_request(request)
        channels = spec.get("channels", ["dtmf"])
        if asked in channels:
            channel = asked
        elif "dtmf" in channels:
            channel = "dtmf"
        elif channels:
            channel = channels[0]
        else:
            channel = "dtmf"
        value = spec["value"]
        attempts[label] = used + 1
        nav["field_attempts"] = attempts
        nav["path"] = list(nav.get("path", [])) + [
            {"sig": "field", "options": [request[:120]],
             "pressed": f"field:{label}", "matched_group": None,
             "why": "field-entry"}
        ]
        nav["presses"] = nav.get("presses", 0) + 1
        # Value NEVER appears in the trace — length and channel only.
        gap = (goal.get("limits") or {}).get("dtmf_gap", "w")
        if channel == "dtmf":
            digits = value
            terminator = spec.get("terminator", "auto")
            if terminator == "auto":
                if wants_pound(request):
                    digits += "#"
            elif terminator in ("#", "*"):
                digits += terminator
            paced = pace_digits(digits, gap)
            _trace("provide_field", gd, caught=request, field=label,
                   channel="dtmf", value_len=len(value),
                   terminator=(digits[-1] if digits[-1] in "#*" else "none"),
                   attempt=used + 1, reacted="entered via DTMF (paced)")
            return (
                FunctionResult(
                    response="Value entered. Keep listening silently.",
                    post_process=False,
                )
                .update_global_data({"nav": nav})
                .execute_swml(_send_digits_swml(paced))
            )
        _trace("provide_field", gd, caught=request, field=label,
               channel="speech", value_len=len(value), attempt=used + 1,
               reacted="spoken digit-by-digit by the system")
        return (
            FunctionResult(
                response="Value spoken by the system. Keep listening silently.",
                post_process=False,
            )
            .update_global_data({"nav": nav})
            .say(speak_value(value))
        )

    @agent.tool(
        name="answer_verbally",
        description=(
            "The automated system asked a question that requires a SPOKEN answer "
            "(e.g. 'say billing or sales', 'in a few words, why are you calling'). "
            "Propose the reply — the system validates and speaks it. Your own "
            "spoken text MUST be ''."
        ),
        fillers=[],
        parameters={
            "type": "object",
            "properties": {
                "question_heard": {"type": "string", "description": "The question, verbatim."},
                "proposed_reply": {"type": "string", "description": "Short reply to speak."},
            },
            "required": ["question_heard", "proposed_reply"],
        },
    )
    @_verbose
    def answer_verbally(args, raw_data):
        gd = _gd(raw_data)
        goal = gd.get("goal") or {}
        nav = _nav(gd)
        proposal = (args or {}).get("proposed_reply") or ""
        question = ((args or {}).get("question_heard") or "")[:300]
        last_labels = []
        for p in reversed(nav.get("path", [])):
            if p.get("options"):
                last_labels = [o.split(":", 1)[1] for o in p["options"] if ":" in o]
                break
        pending = nav.get("awaiting_selection") or {}
        last_labels = last_labels or pending.get("labels", [])
        # Depth budget bounds speech navigation too — without it, an AI
        # attendant could chat Pathfinder in circles forever.
        max_depth = (goal.get("limits") or {}).get("max_depth", 5)
        if len(nav.get("path", [])) >= max_depth:
            _trace("answer_verbally", gd, caught=question, proposed=proposal,
                   reacted="dead end — depth budget exhausted in speech navigation")
            return _terminal(gd, nav, goal.get("on_dead_end"), "DEAD_END", "budget_depth")
        ok, reason = validate_reply(proposal, goal, last_labels, question)
        _trace(
            "answer_verbally",
            gd,
            caught=question,
            proposed=proposal,
            reacted="approved — platform speaking it" if ok else f"rejected — {reason}",
        )
        if not ok:
            return FunctionResult(
                response=(
                    f"Reply rejected ({reason}). Echo one of the phrases the "
                    "system itself suggested, name the objective, or use "
                    "menu/goal words. Bare yes/no only answers yes/no questions."
                ),
                post_process=False,
            )
        # Verbal breadcrumb: speech navigation counts toward the path like a
        # DTMF press — reached_target sees goal-matching replies (a spoken
        # "representative" is a matched hop), and depth stays bounded.
        pnorm = _norm_text(proposal)
        matched = None
        for gi, group in enumerate(goal.get("target_keywords", [])):
            if any(kw in pnorm for kw in group):
                matched = gi
                break
        nav["path"] = list(nav.get("path", [])) + [
            {"sig": "verbal", "options": [question[:120]],
             "pressed": f"say:{proposal[:60]}", "matched_group": matched,
             "why": "verbal-reply"}
        ]
        return (
            FunctionResult(response="Reply spoken by system. Keep listening silently.",
                           post_process=False)
            .update_global_data({"nav": nav})
            .say(proposal)
        )

    @agent.tool(
        name="human_answered",
        description=(
            "A live human is speaking — natural greeting, not a recording. "
            "Call immediately. Spoken text MUST be ''."
        ),
        fillers=[],
        parameters={
            "type": "object",
            "properties": {
                "greeting": {"type": "string", "description": "Their first words, verbatim."}
            },
        },
    )
    @_verbose
    def human_answered(args, raw_data):
        gd = _gd(raw_data)
        goal = gd.get("goal") or {}
        nav = _nav(gd)
        greeting = ((args or {}).get("greeting") or "")[:200]
        # Deterministic guard: recorded-greeting markers without a live cue
        # mean this is still the IVR, whatever the model concluded. The wrong
        # classification stays inconsequential — no terminal fires.
        if looks_automated(greeting):
            _trace("human_answered", gd, caught=greeting,
                   reacted="rejected — recorded-greeting markers, still automated")
            return FunctionResult(
                response=(
                    "That is a recorded greeting, not a live person. Keep "
                    "listening: call ivr_wait() for automated audio and report "
                    "menu options with menu_complete()."
                ),
                post_process=False,
            )
        # ── Verification challenge ────────────────────────────────────────
        # Phase 2 of 2: this utterance is the answer to our spoken live-person
        # challenge. Verdict is deterministic; ambiguous defaults to human
        # (mis-transferring to a person is recoverable; hanging up is not).
        if nav.get("verify_pending"):
            nav["verify_pending"] = False
            verdict = classify_verify_response(greeting)
            if verdict == "machine":
                policy = goal.get("on_ai_attendant") or {"type": "continue"}
                if (policy or {}).get("type") == "continue":
                    nav["ai_attendant"] = True
                    _trace("human_answered", gd, caught=greeting,
                           reacted="verify verdict: MACHINE — AI attendant; "
                                   "continuing as a voice-driven menu")
                    return (
                        FunctionResult(
                            response=(
                                "That is the organization's AI attendant, not a "
                                "person. Treat it as a voice-driven menu: state "
                                "what you need with answer_verbally toward the "
                                "objective. If it hands you to a person, call "
                                "human_answered again with their greeting."
                            ),
                            post_process=False,
                        )
                        .update_global_data({"nav": nav})
                    )
                _trace("human_answered", gd, caught=greeting,
                       reacted="verify verdict: MACHINE — terminal AI_ATTENDANT")
                return _terminal(gd, nav, policy, "AI_ATTENDANT", greeting)
            _trace("human_answered", gd, caught=greeting,
                   reacted=f"verify verdict: {verdict.upper()} — accepting as human")
            # fall through to acceptance with the verified greeting
        # Phase 1 of 2: decide whether to challenge before accepting. A BARE
        # service greeting ("How can I help you?" — no org, no name) is how
        # conversational AI attendants open, at ANY depth (live case: USPS's
        # AI after two presses and a hold). Strict mode challenges every
        # candidate. One challenge per call.
        elif not nav.get("verify_done") and (
            bare_service_greeting(greeting) or goal.get("strict_human_verification")
        ):
            nav["verify_pending"] = True
            nav["verify_done"] = True
            challenge = goal.get("verify_challenge_phrase") or "Hi, am I speaking with a live person?"
            _trace("human_answered", gd, caught=greeting,
                   reacted="challenging — bare service greeting may be an AI "
                           "attendant; asking the live-person question")
            return (
                FunctionResult(
                    response=(
                        "Verifying whether that is a live person — the system is "
                        "asking them directly. Report their reply with "
                        "human_answered(greeting=<their exact words>)."
                    ),
                    post_process=False,
                )
                .update_global_data({"nav": nav})
                .say(challenge)
            )
        nav["human_greeting"] = greeting
        on_target = reached_target(nav)
        _trace("human_answered", gd, caught=greeting,
               reacted="GOAL_REACHED — path matched target" if on_target
               else "HUMAN_REACHED — no target match on path")
        if on_target:
            return _terminal(gd, nav, goal.get("on_goal"), "GOAL_REACHED", greeting)
        return _terminal(gd, nav, goal.get("on_human"), "HUMAN_REACHED", greeting)

    @agent.tool(
        name="voicemail_detected",
        description=(
            "Voicemail beep or 'leave a message' heard. Pass what indicated "
            "voicemail, verbatim. Spoken text MUST be ''."
        ),
        fillers=[],
        parameters={
            "type": "object",
            "properties": {
                "heard": {
                    "type": "string",
                    "description": "What you heard that indicated voicemail (logging only).",
                }
            },
        },
    )
    @_verbose
    def voicemail_detected(args, raw_data):
        gd = _gd(raw_data)
        goal = gd.get("goal") or {}
        heard = ((args or {}).get("heard") or "")[:200]
        _trace("voicemail_detected", gd, caught=heard,
               reacted="terminal VOICEMAIL"
               + (" + drop script" if goal.get("voicemail_drop_script") else ""))
        return _terminal(gd, _nav(gd), goal.get("on_voicemail"), "VOICEMAIL", heard)

    @agent.tool(
        name="dead_end",
        description=(
            "The system hung up on you, an error message loops, or no path "
            "forward exists. Spoken text MUST be ''."
        ),
        fillers=[],
        parameters={
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "What you heard."}
            },
            "required": ["reason"],
        },
    )
    @_verbose
    def dead_end(args, raw_data):
        gd = _gd(raw_data)
        goal = gd.get("goal") or {}
        reason = ((args or {}).get("reason") or "")[:120]
        _trace("dead_end", gd, caught=reason, reacted="terminal DEAD_END")
        return _terminal(gd, _nav(gd), goal.get("on_dead_end"), "DEAD_END", reason)
