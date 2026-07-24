"""PathfinderAgent — standalone, silent, goal-seeking IVR navigator.

One context ("default"), one step, eight tools (select_option inactive until
code activates it). The model classifies audio; handlers navigate. Silence is
bound by the conscience param and made harmless by structure: the model holds
no speech authority — every audible thing on this call is a platform action.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

# Allow running this file directly (python agent.py) or via swaig-test from
# any cwd: put this file's own directory (the repo root) on sys.path so the
# flat module imports resolve.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv
from signalwire import AgentBase

load_dotenv()

from goal_spec import normalize_goal
from tools import STEP_FUNCTIONS, register_tools
from ids import clean_job_id, job_tag

logger = logging.getLogger(__name__)

_GOAL_TTL_SECONDS = int(os.environ.get("PATHFINDER_GOAL_TTL_SECONDS", "3600"))

_CONSCIENCE = (
    "You are a silent IVR navigator. Your spoken output is ALWAYS the empty "
    "string. You act only by calling tools. You never announce, acknowledge, "
    "or explain. If a reply must be spoken, a tool speaks it — never you."
)

_STEP_TEXT = (
    "You are listening to an outbound call that may reach an automated phone "
    "system, a voicemail, or a live human. Classify what you hear and call the "
    "matching tool. Produce '' (empty) as spoken text on every turn.\n"
    "- Automated audio still playing (greeting, hold music, menu mid-list): "
    "ivr_wait(heard='<what you heard, verbatim>')\n"
    "- A menu finished listing options: menu_complete(heard_options=['digit:label', ...]) "
    "with EVERY option heard. You never pick — the system does.\n"
    "- A single non-choice instruction ('press 1 to continue'): press_digit(digits, instruction_heard)\n"
    "- The system asks a question needing a SPOKEN answer ('say billing or "
    "sales', 'tell me the reason for your call'): answer_verbally(question_heard, "
    "proposed_reply). When the system suggests phrases ('you can say ...'), echo "
    "its own suggested phrase. The system speaks it, not you.\n"
    "- The system asks for caller data (account number, zip code, date of "
    "birth, member ID): provide_field(field_label, request_heard) — the system "
    "enters or speaks the value itself; you never see it. If it says nothing "
    "is on file, stay silent with ivr_wait(); these systems fall back to a "
    "menu or an agent after a few repeats.\n"
    "- A live human speaks a natural greeting: human_answered(greeting) immediately. "
    "Recorded greetings usually open with 'Thank you for calling', 'You have "
    "reached', or 'Welcome to' — those are ivr_wait, NOT a human, however warm "
    "they sound. A live human gives a short personal greeting ('Pharmacy, this "
    "is Dana', 'Hello?') or asks how they can help.\n"
    "- Voicemail beep or 'leave a message': voicemail_detected(heard='<what you heard>')\n"
    "- Hung up on, error loop, no path forward: dead_end(reason)\n"
    "LIVE HUMAN PROTECTION: sustained natural back-and-forth speech is a human "
    "even if they say 'leave a message' — call human_answered(), not voicemail_detected()."
)


class PathfinderAgent(AgentBase):
    """Reusable IVR navigation component. Goal in, terminal outcome out."""

    def __init__(self, route: str = "/pathfind"):
        super().__init__(name="Pathfinder", route=route)
        self._goals: dict = {}
        self._goal_lock = threading.Lock()
        self._default_goal = normalize_goal(self._load_default_goal())
        self._setup()
        self.set_dynamic_config_callback(self._inject_goal)
        logger.info("PathfinderAgent initialized")

    @staticmethod
    def _load_default_goal() -> dict:
        """Standalone-mode goal: used when a call has no stored per-job goal.

        Pathfinder holds no sensitive data — a goal spec is navigation config —
        so an unknown or missing job_id navigates with this default instead of
        failing closed. (Contrast the DME agent, which carries PHI and must
        hang up on an unknown reference.)
        """
        path = os.environ.get("PATHFINDER_DEFAULT_GOAL_FILE", "")
        if path:
            try:
                return json.loads(Path(path).read_text())
            except Exception as exc:
                logger.error("[PATHFINDER] default goal file %r unreadable: %s", path, exc)
        return {"goal_label": os.environ.get("PATHFINDER_GOAL_LABEL", "a live human")}

    # ── goal store (dispatcher-facing) ────────────────────────────────────
    def store_goal(self, job_id: str, goal: dict) -> None:
        now = time.time()
        with self._goal_lock:
            for k in [
                k
                for k, v in self._goals.items()
                if now - v.get("stored_at", now) > _GOAL_TTL_SECONDS
            ]:
                del self._goals[k]
            self._goals[job_id] = {"goal": normalize_goal(goal), "stored_at": now}
        logger.info("[PATHFINDER] goal stored %s", job_tag(job_id))

    def remove_goal(self, job_id: str) -> None:
        with self._goal_lock:
            self._goals.pop(job_id, None)

    # ── per-call config ───────────────────────────────────────────────────
    def _inject_goal(self, query_params, body_params, headers, agent):
        job_id = clean_job_id(query_params.get("job_id", "")) or ""
        entry = None
        if job_id:
            with self._goal_lock:
                entry = self._goals.get(job_id)
        if entry:
            goal, source = entry["goal"], "job"
        elif job_id:
            # Stored goal missing (expired TTL, restart, or a job this process
            # never saw). Navigation config is not sensitive: proceed with the
            # default goal and tag the outcome so the orphan is visible.
            source = "default_unknown_job"
            goal = self._default_goal
            logger.error(
                "[PATHFINDER] unknown job %s — using default goal",
                job_tag(job_id),
            )
        else:
            goal, source = self._default_goal, "default"
        # SWAIG tool dispatches hit this callback too (no job_id, body carries
        # the function call) — demote those to DEBUG so call_config appears
        # once per SWML render, not once per turn.
        is_swaig_dispatch = bool((body_params or {}).get("function"))
        (logger.debug if is_swaig_dispatch else logger.info)(
            "[PF] call_config job=%s goal=%r source=%s groups=%d",
            job_tag(job_id),
            goal.get("goal_label"),
            source,
            len(goal.get("target_keywords", [])),
        )
        agent.set_global_data(
            {
                "job_id": job_id,
                "goal": goal,
                "goal_source": source,
                "nav": {"path": [], "visited": {}, "presses": 0},
            }
        )
        # ASR bias toward the words navigation depends on.
        agent.add_hints(
            ["press", "pound", "star", "operator", "representative", "menu",
             "leave a message", "press one", "press two"]
            + [kw for g in goal["target_keywords"] for kw in g]
        )

    # ── static setup ──────────────────────────────────────────────────────
    def _setup(self):
        self.set_prompt_text(
            "You are a silent automated-phone-system navigator. You never speak. "
            "You listen, classify, and call tools."
        )
        contexts = self.define_contexts()
        ctx = contexts.add_context("default")
        ctx.set_valid_contexts([])
        step = ctx.add_step("navigate")
        step.set_text(_STEP_TEXT)
        step.set_step_criteria(
            "A terminal tool fired (human_answered / voicemail_detected / dead_end)"
        )
        step.set_functions(STEP_FUNCTIONS)
        step.set_valid_steps([])

        register_tools(self)

        params = {
            "conscience": _CONSCIENCE,
            "wait_for_user": True,        # never speak first on an outbound answer
            "attention_timeout": 0,        # schema-verified: 0 disables the spoken re-prompt
            "inactivity_timeout": 600000,  # overall dead-air ceiling (10 min)
            # 3000ms: IVR greetings pause between sentences ("Thank you for
            # calling X. <pause> For English, press 1."). At 1500ms the first
            # sentence committed as its own turn and was misclassified as a
            # human (live false positive: IRS greeting → HUMAN_REACHED). A
            # longer EOS merges greeting + menu into one turn; the latency
            # cost is fine — we are listening to machines, not conversing.
            "end_of_speech_timeout": 3000,
            "interrupt_on_noise": False,   # hold music must not synthesize turns
            "enable_barge": False,         # nothing to barge — the agent never speaks
            "max_response_tokens": 64,     # caps the blast radius of stray verbosity
        }
        # Platform-side debug: real-time transcript + function payloads from
        # SignalWire. Pairs with the [PF] handler traces — the webhook shows
        # what the platform heard/sent; the traces show what we decided.
        # Verbose mode: PATHFINDER_LOG_LEVEL=DEBUG also turns on the
        # platform's verbose call logs, pairing the [PF] >>/<< handler audit
        # with SignalWire's own detailed execution log.
        if os.environ.get("PATHFINDER_LOG_LEVEL", "INFO").upper() == "DEBUG":
            params["verbose_logs"] = True
        debug_url = os.environ.get("DEBUG_WEBHOOK_URL", "")
        if debug_url:
            params["debug_webhook_url"] = debug_url
            params["debug_webhook_level"] = int(os.environ.get("DEBUG_WEBHOOK_LEVEL", "2"))
            logger.info("[PF] debug webhook enabled level=%s", params["debug_webhook_level"])
        self.set_params(params)
        # No fillers, ever: the platform must never inject speech on our behalf.
        self.add_language(
            name="English", code="en-US",
            voice=os.environ.get("PATHFINDER_VOICE", "rime.spore"),
            speech_fillers=[], function_fillers=[],
        )

        # Call recording: starts on answer, before the AI verb. On by default
        # (PATHFINDER_RECORD=false to disable). Pathfinder's own audio is IVR
        # navigation — menus, DTMF, hold; recording disclosure to a live human
        # is the downstream conversation agent's job after the transfer.
        if os.environ.get("PATHFINDER_RECORD", "true").lower() in ("1", "true", "yes"):
            rec = {"stereo": True, "format": "mp3", "direction": "both"}
            status_url = os.environ.get("RECORDING_STATUS_URL", "")
            if not status_url:
                app_url = os.environ.get("APP_URL", "").rstrip("/")
                if app_url:
                    status_url = f"{app_url}/webhooks/pathfinder/recording"
            if status_url:
                rec["status_url"] = status_url
            self.add_post_answer_verb("record_call", rec)
            logger.info("[PF] recording enabled status_url=%s", status_url or "(none — dashboard/REST only)")


# [PF] handler traces are stdlib logging at INFO; configure a handler so they
# print (the SDK's structlog output is separate). PATHFINDER_LOG_LEVEL=DEBUG
# for more, WARNING to quiet the traces.
logging.basicConfig(
    level=os.environ.get("PATHFINDER_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)-7s %(message)s",
)

agent = PathfinderAgent()

if __name__ == "__main__":
    agent.serve()
