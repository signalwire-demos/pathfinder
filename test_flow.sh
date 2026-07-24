#!/usr/bin/env bash
# Pathfinder assertion rig (signalwire-sdk 3.x, swaig-test, fully offline).
#   1. Pure-function unit tests (nav engine, goal spec, verbal policy)
#   2. SWML document shapes + fail-closed rendering
#   3. Handler FunctionResults: pressing, gating, selecting, speaking, terminals
# Usage: ./test_flow.sh   (from the repo root)
set -u
cd "$(dirname "$0")"

if [ -x venv/bin/swaig-test ]; then
  ST=venv/bin/swaig-test; PY=venv/bin/python
else
  ST=$(command -v swaig-test) || { echo "swaig-test not found — pip install signalwire-sdk"; exit 1; }
  PY=$(command -v python3)
fi

AGENT=tests/swaig_agent.py
FIX=tests/fixtures/goal_pharmacy.json
TMP=$(mktemp -d /tmp/pathfinder-rig.XXXXXX)
trap 'rm -rf "$TMP"' EXIT

PASS=0; FAIL=0
ok()  { echo "  PASS  $1"; PASS=$((PASS+1)); }
bad() { echo "  FAIL  $1"; FAIL=$((FAIL+1)); }
assert_grep()     { if grep -qF -- "$3" "$2"; then ok "$1"; else bad "$1"; fi; }
assert_not_grep() { if grep -qF -- "$3" "$2"; then bad "$1"; else ok "$1"; fi; }

tally() {  # tally <script> <args...> — run a PASS/FAIL-emitting python script
  local out="$TMP/tally_out.txt" rc
  $PY "$@" >"$out"; rc=$?
  cat "$out"
  PASS=$((PASS + $(grep -c "^  PASS" "$out" || true)))
  FAIL=$((FAIL + rc))
}

xq() { local out="$1"; shift; "$ST" "$AGENT" "$@" >"$out" 2>>"$TMP/stderr.log"; }

# custom-data builders --------------------------------------------------------
mkgd() {  # mkgd <python-mutation-expr>  — normalized goal + nav, mutated, as custom-data
  $PY -c "
import json, sys
sys.path.insert(0, '.')
from goal_spec import normalize_goal
goal = normalize_goal(json.load(open('$FIX')))
gd = {'job_id': 'TEST-JOB-001', 'goal': goal,
      'nav': {'path': [], 'visited': {}, 'presses': 0}}
$1
print(json.dumps({'global_data': gd}))"
}
GD=$(mkgd "pass")
GD_PENDING=$(mkgd "gd['nav']['awaiting_selection'] = {'sig': 'abc123', 'digits': ['1','2'], 'labels': ['sales','marketing']}")
GD_MATCHED=$(mkgd "gd['nav']['path'] = [{'sig':'s','options':['3:pharmacy'],'pressed':'3','matched_group':0,'why':'priority-match'}]; gd['nav']['presses']=1")
GD_BUSTED=$(mkgd "gd['nav']['presses'] = 8")

echo "════════════════════════════════════════════════════════════"
echo " 1. Engine unit tests (pure functions)"
echo "════════════════════════════════════════════════════════════"
tally tests/unit_tests.py

echo "════════════════════════════════════════════════════════════"
echo " 2. SWML shapes + unknown-job default goal"
echo "════════════════════════════════════════════════════════════"
xq "$TMP/swml.json" --dump-swml --raw --query-params '{"job_id":"TEST-JOB-001"}'
tally tests/shapes.py "$TMP/swml.json" normal
xq "$TMP/swml_unknown.json" --dump-swml --raw --query-params '{"job_id":"NOPE-999"}'
tally tests/shapes.py "$TMP/swml_unknown.json" defaultgoal

echo "════════════════════════════════════════════════════════════"
echo " 3. menu_complete: scoring, pacing, gating, budgets"
echo "════════════════════════════════════════════════════════════"
xq "$TMP/menu_hit.txt" --custom-data "$GD" --exec menu_complete \
  --heard_options '1:billing,2:medical records,3:pharmacy'
assert_grep "match: presses pharmacy digit" "$TMP/menu_hit.txt" '"digits": "3"'
assert_grep "match: breadcrumb recorded with why" "$TMP/menu_hit.txt" '"why": "priority-match"'
assert_grep "match: press counted" "$TMP/menu_hit.txt" '"presses": 1'

xq "$TMP/menu_gate.txt" --custom-data "$GD" --exec menu_complete \
  --heard_options '1:sales,2:marketing'
assert_grep "no match: select_option ACTIVATED" "$TMP/menu_gate.txt" '"function": "select_option"'
assert_grep "no match: goal label revealed only now" "$TMP/menu_gate.txt" 'pharmacy department human'
assert_grep "no match: pending selection stored" "$TMP/menu_gate.txt" '"awaiting_selection"'
assert_not_grep "no match: nothing pressed" "$TMP/menu_gate.txt" '"send_digits"'

xq "$TMP/menu_budget.txt" --custom-data "$GD_BUSTED" --exec menu_complete \
  --heard_options '1:billing,2:pharmacy'
assert_grep "budget: press ceiling dead-ends" "$TMP/menu_budget.txt" '"status": "DEAD_END"'
assert_grep "budget: reported via user_event" "$TMP/menu_budget.txt" '"pathfinder"'
assert_grep "budget: hangs up" "$TMP/menu_budget.txt" '"hangup": true'

echo "════════════════════════════════════════════════════════════"
echo " 4. select_option: contained inference, validated + one-shot"
echo "════════════════════════════════════════════════════════════"
xq "$TMP/sel_ok.txt" --custom-data "$GD_PENDING" --exec select_option --digit '2' --rationale 'marketing may route to staff'
assert_grep "select: valid digit pressed" "$TMP/sel_ok.txt" '"digits": "2"'
assert_grep "select: tool DEACTIVATED after use" "$TMP/sel_ok.txt" '"active": false'
assert_grep "select: rationale logged in breadcrumb" "$TMP/sel_ok.txt" 'model:marketing may route to staff'

xq "$TMP/sel_bad.txt" --custom-data "$GD_PENDING" --exec select_option --digit '9' --rationale 'x'
assert_grep "select: digit outside menu rejected" "$TMP/sel_bad.txt" "'9' was not in the menu"
assert_not_grep "select: rejected digit not pressed" "$TMP/sel_bad.txt" '"send_digits"'

xq "$TMP/sel_stale.txt" --custom-data "$GD" --exec select_option --digit '1' --rationale 'x'
assert_grep "select: stale call just deactivates" "$TMP/sel_stale.txt" '"active": false'
assert_not_grep "select: stale call presses nothing" "$TMP/sel_stale.txt" '"send_digits"'

echo "════════════════════════════════════════════════════════════"
echo " 5. press_digit: non-choice instructions, paced, guarded"
echo "════════════════════════════════════════════════════════════"
xq "$TMP/pd_ok.txt" --custom-data "$GD" --exec press_digit --digits '1' --instruction_heard 'press 1 to continue'
assert_grep "press_digit: single instruction pressed" "$TMP/pd_ok.txt" '"digits": "1"'

xq "$TMP/pd_multi.txt" --custom-data "$GD" --exec press_digit --digits '4321' --instruction_heard 'enter extension'
assert_grep "press_digit: multi-digit auto-paced" "$TMP/pd_multi.txt" '"digits": "4w3w2w1"'

xq "$TMP/pd_option.txt" --custom-data "$GD" --exec press_digit --digits '2' --instruction_heard 'To hear our privacy policy, press two.'
assert_grep "press_digit: option-shaped instruction rejected (USPS privacy case)" "$TMP/pd_option.txt" 'menu option, not a standalone instruction'
assert_not_grep "press_digit: option-shape not pressed" "$TMP/pd_option.txt" '"send_digits"'

xq "$TMP/pd_assist.txt" --custom-data "$GD" --exec press_digit --digits '1' --instruction_heard 'For further assistance, please press one.'
assert_grep "press_digit: assistance instruction still allowed" "$TMP/pd_assist.txt" '"digits": "1"'

xq "$TMP/pd_guard.txt" --custom-data "$GD_PENDING" --exec press_digit --digits '1' --instruction_heard 'x'
assert_grep "press_digit: blocked while selection pending" "$TMP/pd_guard.txt" 'call select_option instead'
assert_not_grep "press_digit: guard presses nothing" "$TMP/pd_guard.txt" '"send_digits"'

echo "════════════════════════════════════════════════════════════"
echo " 6. answer_verbally: platform speaks, policy gates"
echo "════════════════════════════════════════════════════════════"
xq "$TMP/av_yes.txt" --custom-data "$GD" --exec answer_verbally --question_heard 'are you a provider' --proposed_reply 'yes'
assert_grep "verbal: approved reply spoken via say action" "$TMP/av_yes.txt" '"say": "yes"'

xq "$TMP/av_id.txt" --custom-data "$GD" --exec answer_verbally --question_heard 'why are you calling' --proposed_reply 'Appy Medical calling about a documentation request'
assert_grep "verbal: identity phrase approved and spoken" "$TMP/av_id.txt" '"say": "Appy Medical calling about a documentation request"'

xq "$TMP/av_digits.txt" --custom-data "$GD" --exec answer_verbally --question_heard 'enter your account' --proposed_reply 'account 12345'
assert_grep "verbal: digits rejected (digits_forbidden)" "$TMP/av_digits.txt" 'digits_forbidden'
assert_not_grep "verbal: rejected reply never spoken" "$TMP/av_digits.txt" '"say"'

xq "$TMP/av_off.txt" --custom-data "$GD" --exec answer_verbally --question_heard 'anything else' --proposed_reply 'lovely weather today'
assert_grep "verbal: off-vocabulary rejected" "$TMP/av_off.txt" 'off_vocabulary'

# ── Ford Motor Credit replay: question-aware vocabulary + responsive yes/no ──
FORD_Q='Please tell me the reason for your call today. You can say things like make a phone payment.'
xq "$TMP/av_echo.txt" --custom-data "$GD" --exec answer_verbally --question_heard "$FORD_Q" --proposed_reply 'make a phone payment'
assert_grep "Ford: system-suggested phrase approved and spoken" "$TMP/av_echo.txt" '"say": "make a phone payment"'
assert_grep "Ford: verbal breadcrumb recorded" "$TMP/av_echo.txt" '"why": "verbal-reply"'

xq "$TMP/av_yes_open.txt" --custom-data "$GD" --exec answer_verbally --question_heard "$FORD_Q" --proposed_reply 'Yes.'
assert_grep "Ford: bare yes to open question REJECTED" "$TMP/av_yes_open.txt" 'not_responsive_yes_no'
assert_not_grep "Ford: non-answer never spoken" "$TMP/av_yes_open.txt" '"say"'

xq "$TMP/av_rep.txt" --custom-data "$GD" --exec answer_verbally --question_heard 'How can I help you today?' --proposed_reply 'a representative'
assert_grep "verbal goal-hit: breadcrumb marks matched_group" "$TMP/av_rep.txt" '"matched_group": 1'

GD_VERBAL_MATCH=$(mkgd "gd['nav']['path'] = [{'sig':'verbal','options':['q'],'pressed':'say:a representative','matched_group':1,'why':'verbal-reply'}]")
xq "$TMP/human_verbal.txt" --custom-data "$GD_VERBAL_MATCH" --exec human_answered --greeting 'This is Dana speaking'
assert_grep "speech-navigated goal → GOAL_REACHED" "$TMP/human_verbal.txt" '"status": "GOAL_REACHED"'

GD_DEEP=$(mkgd "gd['nav']['path'] = [{'sig':'verbal'}]*4")
xq "$TMP/av_deep.txt" --custom-data "$GD_DEEP" --exec answer_verbally --question_heard 'and what else' --proposed_reply 'yes'
assert_grep "speech loop bounded: depth budget dead-ends" "$TMP/av_deep.txt" '"detail": "budget_depth"'

echo "════════════════════════════════════════════════════════════"
echo " 7. Terminals: goal/human/voicemail routing"
echo "════════════════════════════════════════════════════════════"
xq "$TMP/human_goal.txt" --custom-data "$GD_MATCHED" --exec human_answered --greeting 'Pharmacy, this is Dana'
assert_grep "human after matched path → GOAL_REACHED" "$TMP/human_goal.txt" '"status": "GOAL_REACHED"'
assert_grep "goal: transfers to conversation agent" "$TMP/human_goal.txt" 'https://agents.example.com/conversation'
assert_grep "goal: breadcrumb summary rides the transfer" "$TMP/human_goal.txt" 'Pathfinder outcome: GOAL_REACHED'

xq "$TMP/human_plain.txt" --custom-data "$GD" --exec human_answered --greeting 'Hello?'
assert_grep "human with no matched path → HUMAN_REACHED" "$TMP/human_plain.txt" '"status": "HUMAN_REACHED"'

xq "$TMP/human_ivr.txt" --custom-data "$GD" --exec human_answered --greeting 'Thank you for calling the Internal Revenue Service.'
assert_grep "recorded greeting REJECTED — keeps listening" "$TMP/human_ivr.txt" 'not a live person'
assert_not_grep "recorded greeting: no terminal fires" "$TMP/human_ivr.txt" '"status": "HUMAN_REACHED"'
assert_not_grep "recorded greeting: no hangup" "$TMP/human_ivr.txt" '"hangup"'

xq "$TMP/human_cue.txt" --custom-data "$GD" --exec human_answered --greeting 'Thank you for calling Valley Medical, this is Sarah'
assert_grep "marker + live cue accepted as human" "$TMP/human_cue.txt" '"status": "HUMAN_REACHED"'

# ── verification challenge (AI-attendant defense) ──
xq "$TMP/challenge.txt" --custom-data "$GD" --exec human_answered --greeting 'How can I help you?'
assert_grep "bare service greeting → CHALLENGED via platform say" "$TMP/challenge.txt" '"say": "Hi, am I speaking with a live person?"'
assert_grep "challenge: verify_pending persisted" "$TMP/challenge.txt" '"verify_pending": true'
assert_not_grep "challenge: no terminal fires yet" "$TMP/challenge.txt" '"status": "HUMAN_REACHED"'

xq "$TMP/challenge_nav.txt" --custom-data "$GD_MATCHED" --exec human_answered --greeting 'How can I help you?'
assert_grep "bare greeting AFTER navigation also challenged (USPS case)" "$TMP/challenge_nav.txt" '"say": "Hi, am I speaking with a live person?"'

GD_VERIFY=$(mkgd "gd['nav']['verify_pending'] = True; gd['nav']['verify_done'] = True")
xq "$TMP/verify_machine.txt" --custom-data "$GD_VERIFY" --exec human_answered --greeting "I'm a virtual assistant, but I can help you today."
assert_grep "AI disclosure → verdict MACHINE, continue as voice menu" "$TMP/verify_machine.txt" "organization's AI attendant"
assert_grep "AI attendant: flag persisted" "$TMP/verify_machine.txt" '"ai_attendant": true'
assert_not_grep "AI attendant: not accepted as human" "$TMP/verify_machine.txt" '"status": "HUMAN_REACHED"'

GD_VERIFY_REPORT=$(mkgd "gd['nav']['verify_pending'] = True; gd['goal']['on_ai_attendant'] = {'type': 'report'}")
xq "$TMP/verify_report.txt" --custom-data "$GD_VERIFY_REPORT" --exec human_answered --greeting 'This is an automated system. You can say track a package.'
assert_grep "on_ai_attendant report → terminal AI_ATTENDANT" "$TMP/verify_report.txt" '"status": "AI_ATTENDANT"'
assert_grep "AI_ATTENDANT: reported via user_event" "$TMP/verify_report.txt" '"pathfinder"'

xq "$TMP/verify_human.txt" --custom-data "$GD_VERIFY" --exec human_answered --greeting 'Yes, this is Dana speaking.'
assert_grep "verify: human reply accepted → HUMAN_REACHED" "$TMP/verify_human.txt" '"status": "HUMAN_REACHED"'

xq "$TMP/verify_ambig.txt" --custom-data "$GD_VERIFY" --exec human_answered --greeting 'uh what do you need'
assert_grep "verify: ambiguous defaults to human" "$TMP/verify_ambig.txt" '"status": "HUMAN_REACHED"'

GD_VERIFIED=$(mkgd "gd['nav']['verify_done'] = True")
xq "$TMP/verify_once.txt" --custom-data "$GD_VERIFIED" --exec human_answered --greeting 'How can I help you?'
assert_grep "one challenge per call: post-challenge greeting accepted" "$TMP/verify_once.txt" '"status": "HUMAN_REACHED"'

xq "$TMP/vm.txt" --custom-data "$GD" --exec voicemail_detected --heard 'please leave a message after the tone'
assert_grep "voicemail: reported via user_event" "$TMP/vm.txt" '"status": "VOICEMAIL"'
assert_grep "voicemail: heard audio carried into detail" "$TMP/vm.txt" '"detail": "please leave a message after the tone"'
assert_grep "voicemail: drop script spoken word-for-word" "$TMP/vm.txt" 'Hello, this is Appy Medical. We will call back later.'
assert_grep "voicemail: hangs up" "$TMP/vm.txt" '"hangup": true'

xq "$TMP/de.txt" --custom-data "$GD" --exec dead_end --reason 'error message loops'
assert_grep "dead_end: status recorded with reason" "$TMP/de.txt" '"detail": "error message loops"'

echo "════════════════════════════════════════════════════════════"
echo " 8. Debug traces: every decision leaves a [PF] line"
echo "════════════════════════════════════════════════════════════"
# stderr.log accumulated every handler run above; each event type must have
# traced what was caught and how the handler reacted.
LOG="$TMP/stderr.log"
xq "$TMP/wait.txt" --custom-data "$GD" --exec ivr_wait --heard 'Thank you for calling. Please listen closely as our options have changed.'
assert_grep "trace: ivr_wait captures heard audio verbatim" "$LOG" 'Please listen closely as our options have changed'
assert_grep "trace: menu decision (caught + parsed + reacted)" "$LOG" '[PF] menu_complete'
assert_grep "trace: DTMF emission with pacing" "$LOG" '[PF] dtmf_send'
assert_grep "trace: press_digit guard/press" "$LOG" '[PF] press_digit'
assert_grep "trace: select_option verdicts" "$LOG" '[PF] select_option'
assert_grep "trace: rejected selection recorded" "$LOG" 'rejected — digit not in reported menu'
assert_grep "trace: verbal approval recorded" "$LOG" 'approved — platform speaking it'
assert_grep "trace: verbal rejection recorded" "$LOG" 'rejected — digits_forbidden'
assert_grep "trace: human classification recorded" "$LOG" '[PF] human_answered'
assert_grep "trace: terminal outcome with path" "$LOG" '[PF] terminal'
assert_grep "trace: per-call goal config line" "$LOG" '[PF] call_config'

echo "════════════════════════════════════════════════════════════"
echo " 10. Field vault: labeled data entry, values never in model-space"
echo "════════════════════════════════════════════════════════════"
FORD_REQ='Please enter your account number followed by the pound sign.'
xq "$TMP/pf_dtmf.txt" --custom-data "$GD" --exec provide_field --field_label 'account_number' --request_heard "$FORD_REQ"
assert_grep "vault: DTMF entry paced with pound terminator" "$TMP/pf_dtmf.txt" '"digits": "9w9w8w8w7w7w6w6w5w5w#"'
assert_grep "vault: breadcrumb carries label, not value" "$TMP/pf_dtmf.txt" '"pressed": "field:account_number"'

xq "$TMP/pf_speech.txt" --custom-data "$GD" --exec provide_field --field_label 'zip_code' --request_heard 'Please say your zip code.'
assert_grep "vault: speech entry spoken digit-by-digit" "$TMP/pf_speech.txt" '"say": "8 4 1 0 9"'

xq "$TMP/pf_none.txt" --custom-data "$GD" --exec provide_field --field_label 'pin' --request_heard 'Please enter your PIN.'
assert_grep "vault: unlisted field refused" "$TMP/pf_none.txt" 'Nothing on file'
assert_not_grep "vault: refusal emits nothing" "$TMP/pf_none.txt" '"send_digits"'

xq "$TMP/pf_mismatch.txt" --custom-data "$GD" --exec provide_field --field_label 'account_number' --request_heard 'Please say your zip code.'
assert_grep "vault: request/field mismatch refused" "$TMP/pf_mismatch.txt" 'does not match that field'
assert_not_grep "vault: mismatch emits nothing" "$TMP/pf_mismatch.txt" '"send_digits"'

GD_TRIED=$(mkgd "gd['nav']['field_attempts'] = {'account_number': 2}")
xq "$TMP/pf_exhaust.txt" --custom-data "$GD_TRIED" --exec provide_field --field_label 'account_number' --request_heard "$FORD_REQ"
assert_grep "vault: attempts exhausted → operator fallback" "$TMP/pf_exhaust.txt" '"digits": "0"'

xq "$TMP/pd_field.txt" --custom-data "$GD" --exec press_digit --digits '9' --instruction_heard "$FORD_REQ"
assert_grep "press_digit: data request redirected to provide_field" "$TMP/pd_field.txt" 'call provide_field instead'
assert_not_grep "press_digit: no digits sent on data request" "$TMP/pd_field.txt" '"send_digits"'

# Redaction sweep: vault values must never reach our logs (stderr). The
# platform actions on stdout necessarily carry them; the [PF] stream never does.
assert_not_grep "REDACTION: account value absent from all logs" "$TMP/stderr.log" '9988776655'
assert_not_grep "REDACTION: dob value absent from all logs" "$TMP/stderr.log" '01151975'

echo "════════════════════════════════════════════════════════════"
echo " 9. Verbose mode (PATHFINDER_LOG_LEVEL=DEBUG)"
echo "════════════════════════════════════════════════════════════"
PATHFINDER_LOG_LEVEL=DEBUG "$ST" "$AGENT" --custom-data "$GD" --exec menu_complete \
  --heard_options '1:billing,2:pharmacy' >"$TMP/verbose.txt" 2>&1
assert_grep "verbose: model args logged on the way in" "$TMP/verbose.txt" '[PF] >> menu_complete'
assert_grep "verbose: full FunctionResult logged on the way out" "$TMP/verbose.txt" '[PF] << menu_complete'
assert_grep "verbose: result dump includes platform actions" "$TMP/verbose.txt" 'set_global_data'
PATHFINDER_LOG_LEVEL=DEBUG "$ST" "$AGENT" --dump-swml --raw \
  --query-params '{"job_id":"TEST-JOB-001"}' >"$TMP/verbose_swml.json" 2>/dev/null
assert_grep "verbose: platform verbose_logs enabled in DEBUG" "$TMP/verbose_swml.json" '"verbose_logs": true'
"$ST" "$AGENT" --dump-swml --raw \
  --query-params '{"job_id":"TEST-JOB-001"}' >"$TMP/quiet_swml.json" 2>/dev/null
assert_not_grep "verbose: verbose_logs OFF at default level" "$TMP/quiet_swml.json" '"verbose_logs"'

echo "════════════════════════════════════════════════════════════"
printf " RESULT: %d passed, %d failed\n" "$PASS" "$FAIL"
echo "════════════════════════════════════════════════════════════"
[ "$FAIL" -eq 0 ]
