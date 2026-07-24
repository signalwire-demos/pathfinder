"""Structural assertions for Pathfinder's rendered SWML document."""

import json
import sys

STEP_FUNCTIONS = [
    "ivr_wait",
    "menu_complete",
    "press_digit",
    "select_option",
    "provide_field",
    "answer_verbally",
    "human_answered",
    "voicemail_detected",
    "dead_end",
]


def main() -> int:
    path, mode = sys.argv[1], sys.argv[2]
    with open(path) as f:
        d = json.load(f)
    failures = 0

    def check(desc, got, want=True):
        nonlocal failures
        if got == want:
            print(f"  PASS  {desc}")
        else:
            print(f"  FAIL  {desc} (got {got!r}, want {want!r})")
            failures += 1

    main_verbs = [list(v.keys())[0] for v in d["sections"]["main"]]
    ai = next(v["ai"] for v in d["sections"]["main"] if "ai" in v)

    if mode == "defaultgoal":
        gd = ai.get("global_data", {})
        check("unknown job: NO hangup verb — call proceeds", "hangup" in main_verbs, False)
        check("unknown job: contexts rendered normally", "default" in ai["prompt"].get("contexts", {}))
        check("unknown job: default goal in effect", gd.get("goal", {}).get("goal_label"), "a live human")
        check("unknown job: orphan tagged via goal_source", gd.get("goal_source"), "default_unknown_job")
        check("unknown job: operator group present", gd.get("goal", {}).get("target_keywords", [[]])[-1][0], "operator")
        return failures

    check("recording: record_call rendered exactly once", main_verbs.count("record_call"), 1)
    rec = next(v["record_call"] for v in d["sections"]["main"] if "record_call" in v)
    check(
        "recording: mp3 stereo both, before the ai verb",
        (rec.get("format"), rec.get("stereo"), rec.get("direction"),
         main_verbs.index("record_call") < main_verbs.index("ai")),
        ("mp3", True, "both", True),
    )

    contexts = ai["prompt"].get("contexts", {})
    check("contexts: single 'default' entry context", list(contexts.keys()), ["default"])
    ctx = contexts["default"]
    check("ctx: valid_contexts [] (no change_context tool)", ctx.get("valid_contexts"), [])
    steps = ctx.get("steps", [])
    check("ctx: single 'navigate' step", [s["name"] for s in steps], ["navigate"])
    step = steps[0]
    check("step: exact 9-tool whitelist", step.get("functions"), STEP_FUNCTIONS)
    check("step: valid_steps [] (no next_step tool)", step.get("valid_steps"), [])

    fns = {f["function"]: f for f in ai.get("SWAIG", {}).get("functions", [])}
    check("SWAIG: 9 functions registered", len(fns), 9)
    check("select_option: registered INACTIVE", fns.get("select_option", {}).get("active"), False)
    for name, f in fns.items():
        if name != "select_option":
            check(f"{name}: active by default", f.get("active", True), True)

    params = ai.get("params", {})
    check("params: conscience binds silence", "silent IVR navigator" in params.get("conscience", ""))
    check("params: wait_for_user true", params.get("wait_for_user"), True)
    check("params: attention_timeout 0 (spoken re-prompt disabled)", params.get("attention_timeout"), 0)
    check("params: enable_barge false", params.get("enable_barge"), False)
    check("params: interrupt_on_noise false", params.get("interrupt_on_noise"), False)
    check("params: end_of_speech 3000 (greeting+menu in one turn)", params.get("end_of_speech_timeout"), 3000)
    check("params: max_response_tokens capped", params.get("max_response_tokens"), 64)

    langs = ai.get("languages", [])
    check(
        "languages: no speech/function fillers anywhere",
        all(not l.get("speech_fillers") and not l.get("function_fillers") for l in langs),
    )

    # The mission is data, never prompt: goal label and keywords must not
    # appear in any prompt/step text — only in global_data.
    prompt_str = json.dumps(ai["prompt"])
    check("PGI: goal_label NOT in prompt text", "pharmacy department human" in prompt_str, False)
    check("PGI: goal keywords NOT in prompt text", "prescription" in prompt_str, False)
    check("PGI: vault values NOT in prompt text", "9988776655" in prompt_str, False)
    gd = ai.get("global_data", {})
    check("goal spec present in global_data", gd.get("goal", {}).get("goal_label"), "pharmacy department human")
    check("goal_source records stored job", gd.get("goal_source"), "job")
    check("nav state initialized", gd.get("nav"), {"path": [], "visited": {}, "presses": 0})
    hints = ai.get("hints", [])
    check("hints: goal keywords bias ASR", "pharmacy" in hints and "operator" in hints)

    return failures


if __name__ == "__main__":
    sys.exit(main())
