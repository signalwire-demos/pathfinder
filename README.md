# Pathfinder — Silent Goal-Seeking IVR Navigation Agent

Pathfinder is a standalone SignalWire AI agent that dials into unknown phone
trees and navigates them toward a goal ("reach a human in the pharmacy
department") **without ever speaking**. It listens, classifies what it hears,
and presses digits. When the goal is reached it hands off — to a conversation
agent, a transfer target, or a report-only webhook — and delivers the full
breadcrumb path it took.

Built on `signalwire-sdk` 3.x under the System-Directed AI (PGI) discipline:
**the model classifies audio; software decides everything else.** Replace the
LLM with a component that transcribes menus and detects humans and the
navigator still works — that is the design test the code is held to.

| Decision | Owner |
|---|---|
| "That was a menu / hold music / a human / a beep" | Model (its only job) |
| Which digit serves the goal | Code (`nav_engine.py` scorer) |
| What the goal is | Data (`global_data`, never in the prompt) |
| What may be spoken, ever | Code (`verbal_policy.py` + platform `say`) |
| Loops, budgets, fallbacks, terminals | Code (handlers) |

---

## Install

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt   # signalwire-sdk, python-dotenv
cp .env.example .env            # edit values
```

Run the test rig (fully offline, no SignalWire account needed):

```bash
./test_flow.sh
# ...
#  RESULT: 201 passed, 0 failed
```

Run the agent:

```bash
venv/bin/python agent.py
# serves SWML at http://0.0.0.0:3000/pathfind
```

> Run from the repo root: the agent and tests import the flat modules
> (`nav_engine`, `goal_spec`, ...) relative to it.

## Setup

Minimum production environment (see `.env.example` for the full annotated list):

| Variable | Purpose |
|---|---|
| `SWML_BASIC_AUTH_USER` / `SWML_BASIC_AUTH_PASSWORD` | **Required.** Auth on the SWML endpoint. Unset, the SDK generates a random per-process password and SignalWire's fetch gets HTTP 401 |
| `APP_URL` | Public base URL SignalWire uses to reach the agent (webhooks, recording status) |
| `SIGNALWIRE_SPACE_NAME` / `SIGNALWIRE_PROJECT_ID` / `SIGNALWIRE_TOKEN` | Used by your dispatcher to place calls (REST) |
| `AGENT_NUMBER` | Caller ID for outbound dials |
| `PATHFINDER_GOAL_LABEL` | Standalone default goal (default: `a live human`) |
| `PATHFINDER_RECORD` | Call recording on/off (default: on — mp3, stereo, both legs, starts on answer) |
| `PATHFINDER_LOG_LEVEL` | `[PF]` decision-trace verbosity (default `INFO`) |

### curl reference

All call control goes through `POST /api/calling/calls` with a `command`
body, authenticated as `project:token`. The SWML endpoint's basic auth rides
inside the `url` as `user:pass@`.

> **bash vs zsh — line continuations.** These examples use single-line
> `-d '...'` payloads on purpose: they work identically in bash and zsh and
> have no fragile line breaks. If you rewrite a command across multiple
> lines with trailing `\`, the backslash MUST be the last character on its
> line. A backslash followed by a space (easy to paste by accident) escapes
> the space, not the newline — zsh then hands curl a stray empty argument
> and you get `curl: (3) URL rejected: Malformed input to a URL function`
> AFTER the request already succeeded. The `export` lines below work in both
> shells; the commands avoid continuations entirely.

Shared setup:

```bash
export SPACE="yourspace.signalwire.com"
export PROJECT_ID="your-project-uuid"
export API_TOKEN="PTxxxxxxxxxxxxxxxx"
export SWML_USER="signalwire"            # SWML_BASIC_AUTH_USER on the agent
export SWML_PASS="your-basic-auth-pass"  # SWML_BASIC_AUTH_PASSWORD on the agent
export APP_HOST="your-host.example.com"  # where the agent is reachable
```

**Pre-flight — fetch the SWML exactly as SignalWire will** (catches auth and
rendering problems before you burn a dial):

```bash
curl -sS -u "$SWML_USER:$SWML_PASS" "https://$APP_HOST/pathfind?job_id=JOB-123" | jq '.sections.main'
# expect verbs: answer, record_call, ai
# a 401 here means SWML_BASIC_AUTH_* is unset/wrong on the agent
```

**Dial with a stored per-job goal** (dispatcher called `store_goal("JOB-123", ...)`
in the agent process first — expect `goal_source: "job"` in the `[PF] call_config`
trace). Build the SWML URL in a variable first, then send a double-quoted
payload with escaped quotes — this expands the variables cleanly in both
bash and zsh:

```bash
URL="https://$SWML_USER:$SWML_PASS@$APP_HOST/pathfind?job_id=JOB-123"
curl -sS -X POST "https://$SPACE/api/calling/calls" -u "$PROJECT_ID:$API_TOKEN" -H "Content-Type: application/json" -d "{\"command\":\"dial\",\"params\":{\"from\":\"+15551230001\",\"to\":\"+15551230002\",\"url\":\"$URL\"}}"
```

**Dial standalone — no job_id** (navigates with the default goal,
`PATHFINDER_GOAL_LABEL`; all outcome policies default to `report`, so the call
ends with a user_event + hangup rather than a transfer):

```bash
URL="https://$SWML_USER:$SWML_PASS@$APP_HOST/pathfind"
curl -sS -X POST "https://$SPACE/api/calling/calls" -u "$PROJECT_ID:$API_TOKEN" -H "Content-Type: application/json" -d "{\"command\":\"dial\",\"params\":{\"from\":\"+15551230001\",\"to\":\"+15551230002\",\"url\":\"$URL\"}}"
```

The dial response JSON includes the call `id` (`"status":"queued"` means it
went out) — keep the `id` for live-call control.

**Force-end a live call:**

```bash
curl -sS -X POST "https://$SPACE/api/calling/calls" -u "$PROJECT_ID:$API_TOKEN" -H "Content-Type: application/json" -d '{"command":"calling.end","id":"<call-id-from-dial-response>","params":{}}'
```

**List recordings** (Pathfinder records by default; without a
`RECORDING_STATUS_URL` webhook this is how you retrieve them):

```bash
curl -sS -u "$PROJECT_ID:$API_TOKEN" "https://$SPACE/api/relay/rest/recordings" | jq '.data[] | {id, duration, uri}'

# fetch one recording's metadata (the response carries the audio URL)
curl -sS -u "$PROJECT_ID:$API_TOKEN" "https://$SPACE/api/relay/rest/recordings/<recording-id>"
```

### Goal resolution per call

```
 dial URL ?job_id=...          no job_id
        │                          │
        ▼                          ▼
 stored via store_goal()?    default goal
   │yes          │no         (PATHFINDER_GOAL_LABEL
   ▼             ▼            or _DEFAULT_GOAL_FILE)
 per-job      default goal,
 goal         error logged,
 (source=     tagged source=
  "job")      "default_unknown_job"
```

An unknown or missing job **never** hangs up: a goal spec is navigation
config, not sensitive data, so the call proceeds on the default goal and the
orphan is visible in `goal_source`. (A data-bearing agent would instead
fail closed — hang up — on an unknown reference; Pathfinder carries no
sensitive data, so it navigates on the default goal.)

A dispatcher embedding Pathfinder stores per-call goals in-process:

```python
from pathfinder.agent import agent
agent.store_goal("JOB-123", {
    "goal_label": "pharmacy department human",
    "on_goal": {"type": "transfer", "dest": "https://host/conversation-agent"},
})
# then dial with ?job_id=JOB-123
```

Goals expire after `PATHFINDER_GOAL_TTL_SECONDS` (default 3600).

## The goal spec

The mission is **data** — it lives in `global_data`, the model never sees it,
and only `goal_label` is ever surfaced (and only when the scorer fails; see
the gate below). Everything has a default; `{}` is a valid spec.

```json
{
  "goal_label": "pharmacy department human",
  "target_keywords": [["pharmacy", "prescription", "refill"]],
  "avoid_keywords": ["billing", "survey", "espanol"],
  "accept_operator_fallback": true,
  "verbal_policy": {
    "company_name": "Appy Medical",
    "purpose_phrase": "calling about a documentation request",
    "may_answer_yes_no": true,
    "max_words": 12
  },
  "limits": {"max_depth": 5, "max_presses": 10, "max_seconds": 300, "dtmf_gap": "w"},
  "voicemail_drop_script": "Hello, this is Appy Medical. We will call back later.",
  "fields": {
    "account_number": {"value": "9988776655"},
    "zip_code":       {"value": "84109"},
    "date_of_birth":  {"value": "01151975"}
  },
  "on_field_failure": "operator",
  "strict_human_verification": false,
  "verify_challenge_phrase": "Hi, am I speaking with a live person?",
  "on_ai_attendant": {"type": "continue"},
  "on_goal":     {"type": "transfer", "dest": "https://host/conversation-agent"},
  "on_human":    {"type": "transfer", "dest": "https://host/conversation-agent"},
  "on_voicemail": {"type": "report"},
  "on_dead_end":  {"type": "report"}
}
```

- `target_keywords` — **ordered priority groups**: the first group that matches
  any menu option wins. If omitted, `goal_label` expands through the synonym
  table in `goal_spec.py` (pharmacy, medical records, billing, scheduling,
  dme, human). The operator/representative group is always appended last.
- `limits.dtmf_gap` — inter-digit pause: `"w"` = 500 ms (default), `"W"` = 1 s
  for slow IVR decoders.
- Outcome policies — `{"type": "transfer", "dest": ...}` (SWML/agent URL, or
  `tel:`/`sip:`/`+E164` for `connect`) or `{"type": "report"}` (user_event +
  hangup; voicemail also speaks `voicemail_drop_script` if set).

## How it works

### Document and call lifecycle

```
 POST /api/calling/calls {command: dial, url: /pathfind?job_id=...}
                       │
                       ▼
 ┌───────────┐   ┌──────────────────────┐   ┌───────────────────────────────┐
 │ #1 answer │──▶│ #2 record_call       │──▶│ #3 ai                         │
 └───────────┘   │  mp3 · stereo · both │   │  conscience: silence binding  │
                 │  (PATHFINDER_RECORD) │   │  wait_for_user: true          │
                 └──────────────────────┘   │  attention_timeout: 0         │
                                            │  enable_barge: false          │
                                            │  max_response_tokens: 64      │
                                            │  fillers: none, ever          │
                                            └───────────────┬───────────────┘
                                                            ▼
                                     context "default" · step "navigate"
                                     valid_steps: []  valid_contexts: []
                                     (no next_step / change_context tools —
                                      the model cannot navigate anything)
```

### The classification loop (every turn)

The model's entire job is one classification per turn. The step text is the
only "navigation" the prompt contains — an intent→tool map:

```
                        audio arrives (ASR transcript)
                                     │
                                     ▼
              ┌──────────────────────────────────────────────┐
              │        model classifies what it heard        │
              │        (spoken text: '' — always)            │
              └──┬──────┬──────┬──────┬──────┬──────┬────────┘
                 │      │      │      │      │      │
   still playing │ menu │ one  │ asks │ live │ beep │ error /
   greeting/hold │ done │ non- │ for  │ human│ or   │ hung up
   music/mid-menu│      │choice│speech│      │"leave│ no path
                 │      │      │ inst.│      │ msg" │
                 ▼      ▼      ▼      ▼      ▼      ▼
            ivr_wait menu_  press_ answer_ human_ voicemail_   dead_end
                 │   complete digit verbally answered detected  (reason)
                 │      │      │      │      │      │      │
                 │      ▼      ▼      ▼      ▼      ▼      ▼
                 │   [ENGINE] [press [policy [TERMINAL — see below]
                 │            paced]  gate]
                 └─▶ replace_in_history(true):
                     listening turns leave no transcript residue
```

### The navigation engine (`menu_complete` → `next_move()`)

All selection logic is a pure function — deterministic, unit-tested, never
the model:

```
        menu_complete(heard_options=["1:billing","2:records",...])
                             │
                             ▼
                   parse + fingerprint (sig)
                   drop malformed / non-DTMF entries
                             │
              ┌──────────────┼─────────────────┐
              │ budgets first│                 │
              ▼              ▼                 ▼
        presses ≥ max?  depth ≥ max?      within budget
              │              │                 │
              ▼              ▼                 ▼
          DEAD_END       DEAD_END      score vs goal spec:
          (budget)       (budget)      first option matching the
                                       HIGHEST-priority keyword
                                       group; avoid-list skipped;
                                       already-pressed excluded
                                       on revisits
                                             │
                        ┌────────────────────┼──────────────────┐
                        ▼                    ▼                  ▼
                     match             no match,           no match,
                        │              first sight         seen before
                        │                    │             (looping)
                        ▼                    ▼                  │
                 press digit          ┌─────────────┐          ▼
                 (paced), record      │ ASK MODEL — │   operator fallback:
                 breadcrumb:          │ see gate    │   press "0" once, if
                 sig, options,        │ below       │   accept_operator_
                 pressed, why         └─────────────┘   fallback and not
                        │                               yet pressed
                        ▼                                       │
                 keep listening                        exhausted? ▼
                                                          DEAD_END
                                                       (loop_exhausted)
```

Loop detection currency: `sig` — an order-insensitive hash of the normalized
`digit:label` pairs. Same menu seen again = a loop; the engine then excludes
already-pressed digits, falls to the operator, then dead-ends. The model
counts nothing and remembers nothing; `nav` state lives in `global_data` and
only handlers touch it.

### The contained-inference gate (`select_option`)

The one place runtime model judgment is allowed — and it is fenced on all
four sides:

```
  registered ACTIVE: FALSE ──────────────────────────────┐
  (not in the model's schema; cannot be called,          │
   jailbroken into, or reasoned about)                   │
                                                         │
  scorer finds no match on a first-sight menu            │
                        │                                │
                        ▼                                │
  handler: toggle_functions(select_option, active=true)  │
  response reveals goal_label — THE ONLY MOMENT the      │
  model ever learns the mission — and asks for           │
  select_option(digit, rationale)                        │
                        │                                │
        ┌───────────────┼────────────────┐               │
        ▼               ▼                ▼               │
  digit in the     digit NOT in     stale call           │
  reported menu    the menu         (nothing pending)    │
        │               │                │               │
        ▼               ▼                ▼               │
  press (paced),   rejected, gate   deactivate,          │
  log rationale,   stays open for   ignore               │
  DEACTIVATE ──────┐ a retry            │                │
                   ▼                    ▼                │
            back to inactive ◀──────────┴────────────────┘
```

If this gate fires often in production, grow the synonym table — don't widen
the gate.

### The speech gate (`answer_verbally`)

The model never speaks, even when a speech-driven IVR demands words
("say billing or sales"). Speech is an **action**, requested by tool and
performed by the platform after code validates it:

```
  IVR asks a question requiring a spoken answer
                    │
                    ▼
  answer_verbally(question_heard, proposed_reply)
                    │
                    ▼
        verbal_policy.validate_reply()
        vocabulary = the QUESTION's own words (echoing the system's
                     suggested phrases is the safest speech there is)
                   ∪ heard menu words ∪ goal keywords
                   ∪ company/purpose phrases ∪ yes/no ∪ glue words
        ├─ empty ──────────────▶ rejected
        ├─ > max_words ────────▶ rejected
        ├─ contains digits ────▶ rejected  (numbers travel by DTMF or not at all)
        ├─ bare yes/no to an ──▶ rejected  (a non-answer spoken aloud is worse
        │  open-ended question             than silence — yes/no only answers
        │                                  yes/no questions)
        ├─ word off-vocabulary ▶ rejected
        └─ passes ─────────────▶ platform .say(reply) + verbal breadcrumb
                                 (goal-matching replies count as matched hops
                                  → GOAL_REACHED works on speech-only trees;
                                  depth budget bounds AI-attendant chat loops)
                                 │
        rejected ▶ response instructs: rephrase from allowed
                   vocabulary, or press 0 for an operator
```

The model's own spoken channel stays `''` on this turn like every other.

### The field vault (`provide_field`)

IVRs that demand caller data ("enter your account number followed by the
pound sign", "say your zip code") are impassable without it. The goal spec's
`fields` block carries labeled values; the governing rule is the same
projection discipline as everything else: **the model identifies WHICH field
was asked for — it never sees the value.** Values are emitted directly by
the handler as platform actions and never enter the prompt, the tool args,
the transcript, or the `[PF]` logs (traces carry `{field, channel,
value_len, attempt}`; the rig's redaction sweep fails if any fixture value
appears in the log stream).

```
  provide_field(field_label, request_heard)
        │
        ├─ label not in the vault ──▶ "nothing on file — stay silent"
        ├─ request doesn't match the field's keywords ─▶ refused
        │      (stops zip-asked / account-sent confusion)
        ├─ attempts > max_attempts ─▶ on_field_failure:
        │      operator (default: press 0) | dead_end (field_failed:<label>)
        └─ approved:
             request says enter/press ─▶ send_digits, PACED (w/W between
                digits — 9988776655# goes out as 9w9w8w8w...5w5w#), with
                '#' auto-appended when the request mentions "pound"/"hash"
             request says say/tell me ─▶ platform speaks it digit-by-digit
                ("8 4 1 0 9")
```

Canonical labels (defaults for keywords + channels in `goal_spec.py`):
`account_number, member_id, reference_number, order_number, claim_number,
zip_code, phone_number, date_of_birth, ssn_last4, pin, extension`.

**Custom fields** — the canonical table is defaults, not a whitelist. Any
label is accepted; the one requirement is declaring the `keywords` that
match the IVR's request, since there is nothing to default from (a custom
field without keywords is rejected at store time):

```json
"fields": {
  "invoice_number": {
    "value": "4477012",
    "keywords": ["invoice number", "invoice"],
    "channels": ["dtmf", "speech"],
    "terminator": "auto",
    "max_attempts": 2
  }
}
```

All machinery — keyword cross-check, attempt budget, pacing, pound
detection, log redaction — runs identically for custom fields. One naming
caveat: the model must NAME the label when calling `provide_field`, and by
design it cannot see the vault; it knows the canonical labels from the tool
description and will guess custom ones from the request it heard ("enter
your invoice number" → `invoice_number`). Name custom labels as predictable
snake_case of the IVR's own phrasing — a label like `inv_no` would never be
guessed and the field would sit unused.

Validation is at `store_goal()` time, not mid-call: full SSN is refused
unless `allow_full_ssn` is set, and non-DTMF-safe values are rejected. A data
request arriving via `press_digit` is redirected to `provide_field`, and
`answer_verbally`'s digits-forbidden rule stands — vault values reach the
voice channel only through this handler.

Note (accepted posture for this build): entered DTMF and spoken values land
on the call recording. This is a testing / proof-of-concept configuration —
revisit before carrying real account data in production.

### Terminal outcomes

```
  human_answered(greeting)      voicemail_detected       dead_end(reason)
        │                              │                  (or engine budget/
        ▼                              │                   loop dead ends)
  any breadcrumb matched               │                        │
  a target keyword group?              │                        │
    │yes            │no                │                        │
    ▼               ▼                  ▼                        ▼
  GOAL_REACHED   HUMAN_REACHED     VOICEMAIL                DEAD_END
    │on_goal        │on_human          │on_voicemail            │on_dead_end
    └───────┬───────┴───────┬──────────┴──────────┬─────────────┘
            ▼               ▼                     ▼
     type: transfer   type: transfer         type: report
     dest is URL ──▶ swml_transfer with      swml_user_event({pathfinder:
     breadcrumb summary ("Pathfinder          {status, detail, path,
     outcome: GOAL_REACHED. Path: 3 > 0")     presses}})
     dest is tel:/sip:/+ ──▶ connect         + voicemail drop script (say)
                                             + hangup

  Every terminal FIRST persists global_data.final_outcome:
  {status, detail, path[], presses} — state-derived, never model-graded.

  A fifth status, AI_ATTENDANT, fires when the verification challenge
  (below) confirms a machine and on_ai_attendant is transfer or report.
  The default policy, continue, is NOT a terminal: navigation resumes with
  answer_verbally toward the goal — attendants route on request.
```

`human_answered` is guarded twice before any terminal fires:

1. **Recorded-greeting guard** — a greeting matching recorded-opener markers
   ("thank you for calling", "you have reached", "welcome to", "your call may
   be recorded", ...) without a live cue ("this is", "speaking") is rejected
   as still-automated and the call keeps listening. Pair with
   `end_of_speech_timeout: 3000`: IVR greetings pause between sentences, and
   a shorter EOS commits "Thank you for calling X." as its own turn — the
   classic false positive.
2. **AI-attendant verification challenge** — a BARE service greeting ("How
   can I help you?" with no organization or name) is how conversational AI
   attendants open, at ANY depth of the tree, and is indistinguishable from
   a human by greeting alone (live false positive: USPS's AI after two
   presses and a hold → HUMAN_REACHED). No passive classifier wins that
   arms race, so the handler acts instead of guessing: it speaks a direct
   challenge via platform `.say()` — default "Hi, am I speaking with a live
   person?" (`verify_challenge_phrase` to customize) — and classifies the
   reply deterministically. Corporate AI attendants are built to disclose
   when asked; humans answer reflexively.

   ```
   human_answered(bare service greeting)
        │  say(challenge) · verify_pending set · one challenge per call
        ▼
   reply reported via human_answered(greeting=<their words>)
        ├─ machine markers ("virtual assistant", "automated", a second
        │  bare service phrase, "you can say ...")
        │      → on_ai_attendant policy:
        │        continue (default): treat as a voice-driven menu —
        │          answer_verbally toward the goal; attendants route
        │        transfer / report: terminal status AI_ATTENDANT
        ├─ human markers ("yes", "speaking", "this is ...") → accepted
        └─ ambiguous → accepted as human (mis-transferring to a person
           is recoverable; hanging up on one is not)
   ```

   Greetings that name an org or a person ("Valley Medical, how can I
   help?") skip the challenge; `strict_human_verification: true` in the
   goal spec challenges every candidate. The recorded-greeting guard (1)
   always runs first.

Related, from the same live call: `press_digit` rejects **option-shaped
instructions** ("To hear our privacy policy, press two" — a menu choice in
disguise) and avoid-listed detours, routing them to `menu_complete` so the
scorer decides; genuine non-choice instructions ("press 1 to continue",
"for further assistance, press one") still press directly. "privacy
policy" / "terms and conditions" / "our website" joined the default avoid
list. Pair with
`end_of_speech_timeout: 3000` — IVR greetings pause between sentences, and a
shorter EOS commits "Thank you for calling X." as its own turn, the classic
false-positive.

## Silence: how it is enforced (honestly)

Two layers, deliberately distinct:

1. **Containment (Layer 1):** the `conscience` param — a per-turn binding —
   plus the step text repeat: spoken output is always `''`. `wait_for_user`
   means it never speaks first; `attention_timeout: 0` disables the platform's
   own spoken "are you still there?" re-prompt; fillers are empty everywhere;
   `max_response_tokens: 64` caps stray verbosity.
2. **Structural (the guarantee):** the model holds no speech authority. Every
   audible thing on the call is a platform action emitted by a handler after
   validation. A stray word from the model costs nothing, because the far end
   is a machine listening for digits — the consequential surface is
   eliminated; the conversational surface is merely contained.

## DTMF pacing

Per the SWML `send_digits` schema: **`W` = 1 second delay, `w` = 500 ms.**
Consecutive tones sent back-to-back outrun many IVR decoders, so every
emission path runs through `pace_digits()`:

```
"1234"  → "1w2w3w4"      "12W34" → "1w2W3w4"      "2" → "2"
```

The model passes bare digits and never knows pacing exists. Per-destination
override: `limits.dtmf_gap: "W"` for slow decoders.

## Observability

Every decision leaves one greppable line — what was **caught**, how the agent
**reacted** — keyed by a hashed job token stable across the call:

```
[PF] call_config     job=... goal='pharmacy department human' source=job groups=2
[PF] ivr_wait        {"caught": "Thank you for calling. Please listen closely...",
                      "reacted": "stay silent, keep listening", ...}
[PF] menu_complete   {"caught": ["1:billing","3:pharmacy"], "reacted": "press",
                      "digit": "3", "why": "priority-match", "sig": "9f7d...", ...}
[PF] dtmf_send       {"digits": "3", "paced": "3", "source": "menu_complete", ...}
[PF] select_option   {"caught": "2", "rationale": "...", "reacted": "accepted — ...", ...}
[PF] answer_verbally {"caught": "say billing or sales", "proposed": "pharmacy",
                      "reacted": "approved — platform speaking it", ...}
[PF] human_answered  {"caught": "Pharmacy, this is Dana",
                      "reacted": "GOAL_REACHED — path matched target", ...}
[PF] terminal        {"status": "GOAL_REACHED", "policy": "transfer",
                      "path": "3 > 0", "presses": 2, ...}
```

- `PATHFINDER_LOG_LEVEL` controls verbosity (`INFO` default). Every tool
  carries the audio that triggered it (`heard` / `heard_options` /
  `instruction_heard` / `question_heard` / `greeting`), so the INFO stream
  already shows everything heard, turn by turn.
- **Verbose mode — `PATHFINDER_LOG_LEVEL=DEBUG`:** every handler additionally
  logs `[PF] >> <tool> args={...}` (the raw model input) and
  `[PF] << <tool> result={...}` (the complete FunctionResult: response text
  plus every platform action returned), and the platform's `verbose_logs`
  ai.param is enabled. This is the full everything-we-heard /
  everything-we-did audit stream.
- `DEBUG_WEBHOOK_URL` (+ `DEBUG_WEBHOOK_LEVEL=2`) adds the platform side:
  per-turn ASR transcripts and function payloads — what was *heard*, to pair
  with the `[PF]` lines' what was *decided*. Never set it in production.
- Recording (`PATHFINDER_RECORD`, on by default) captures the whole journey
  from answer; status webhooks to `RECORDING_STATUS_URL` or
  `$APP_URL/webhooks/pathfinder/recording`, else dashboard/REST retrieval.
- The final breadcrumb path rides in `global_data.final_outcome`, the
  transfer summary, and report-mode `user_event` payloads.

## Testing

```bash
./test_flow.sh          # 201 assertions, fully offline
```

| Suite | Covers |
|---|---|
| 1. Engine unit tests | scorer priorities/avoid/exclude, fingerprint stability, loop policy, budgets, pacing, goal expansion, verbal policy |
| 2. SWML shapes | verb order + recording, single context/step, exact tool whitelist, `select_option` inactive, conscience/params, goal **absent from prompt text**, unknown-job default-goal rendering |
| 3. menu_complete | scoring, pacing, gate activation, budget dead-end |
| 4. select_option | valid press + one-shot deactivation, out-of-menu rejection, stale-call handling |
| 5. press_digit | single-instruction press, multi-digit pacing, blocked-while-pending guard |
| 6. answer_verbally | approved speech via `say`, digits/off-vocabulary rejections never spoken |
| 7. Terminals | GOAL vs HUMAN routing, recorded-greeting false-positive guard, transfer dest + summary, voicemail drop, dead-end reporting |
| 8. Debug traces | every event type left a `[PF]` line, including heard-audio capture and rejection paths |
| 7a. Attendant verify | live-person challenge on bare service greetings (any depth); machine/human/ambiguous verdicts; AI_ATTENDANT continue + report policies; one challenge per call |
| 9. Verbose mode | DEBUG level emits `[PF] >>`/`<<` arg+result dumps; `verbose_logs` on in DEBUG, off at INFO |
| 10. Field vault | paced DTMF + pound terminator, digit-by-digit speech, mismatch/unlisted refusals, attempt budget → operator, press_digit redirect, log redaction sweep |

The harness (`tests/swaig_agent.py`) pre-stores the pharmacy fixture goal as
`TEST-JOB-001` and drives everything through `swaig-test` — no account, no
network. Note: `swaig-test` comma-splits array args, so the rig passes
`--heard_options '1:billing,2:records'`; the platform sends real JSON arrays
in production.

## Files

```
pathfinder/
├── agent.py            PathfinderAgent: params/conscience, goal store (TTL),
│                       per-call config, recording, debug wiring
├── goal_spec.py        goal-as-data: defaults, synonym expansion, limits
├── nav_engine.py       pure: fingerprint, scorer, next_move, loop policy,
│                       budgets, DTMF pacing, breadcrumbs
├── verbal_policy.py    pure: the speech vocabulary/length/digits gate
├── tools.py            the 8 SWAIG tools + terminal builder + [PF] traces
├── requirements.txt    signalwire-sdk, python-dotenv
├── .env.example        annotated environment reference
├── test_flow.sh        the 201-assertion offline rig
└── tests/
    ├── swaig_agent.py  swaig-test harness (fixture goal pre-stored)
    ├── shapes.py       SWML structural assertions
    ├── unit_tests.py   engine unit tests
    └── fixtures/goal_pharmacy.json
```

## Roadmap

Planned: a fake-IVR fixture (an SWMLService menu tree with a speech-question
node) for live end-to-end dials and a silence audit; an IVR map cache — report-mode runs learn a tree, later calls
replay the winning path as pure SWML `send_digits` with zero AI until the
tree diverges; M5 packages Pathfinder as a reusable component.
