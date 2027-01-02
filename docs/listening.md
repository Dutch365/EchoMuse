# Listening: who decides, and when audio leaves the Echo

This is the specification for how an Echo listens for its wake word and when
its microphone audio leaves the device. It is the reference for the firmware
(`device/internal/listen/`), the controller (`controller/em_listen.py`), the
wire protocol (`docs/device-controller-interface.md`) and every user-facing
privacy statement. If code and this document disagree, one of them is a bug.

## Two modes, chosen per Echo

| Mode | Stored value (`owwOnDevice`) | Wake word runs on | Audio leaves the Echo |
|------|------------------------------|-------------------|-----------------------|
| **On this Echo** (default) | `on` | the Echo | only while you are talking to it |
| **On the controller** | `off` | the controller | **all the time**, to the controller on your LAN |

There is no third user-facing mode. `shadow` (both detectors scoring the same
continuous stream, for comparing them) still exists as a **developer
diagnostic**: it is not offered in the dashboard and is set through the config
API. An Echo already in it shows it, labelled as streaming, because it does.

Each Echo is in exactly one mode. A fleet can mix them, and arbitration works
across the mix (see *Arbitration*). The dashboard shows each Echo's mode, says
plainly when an Echo streams, and summarises the fleet ("1 of 3 Echoes streams
audio continuously").

The stored values are kept from the three-mode design (`off`/`shadow`/`on`) so
existing configuration and firmware keep their meaning; only the presentation
changed.

## What "On this Echo" means, exactly

**No audio leaves the Echo until its own wake word detector fires.** Then it
streams the audio that follows the wake word, until any one of:

1. the controller says the utterance has ended (Home Assistant's end-of-speech,
   or the controller's own endpoint when HA's never engages),
2. the controller declines the wake (another Echo won arbitration, no Home
   Assistant connection, a turn already running with barge-in off),
3. the controller has not acknowledged the wake within `ackTimeout` (3s),
4. the session has been open for `maxOpen` (30s),
5. the Echo is muted, or its data connection drops.

Rules 3–5 are enforced **on the Echo**, so a lost message, a crashed controller
or a network partition cannot leave it streaming.

While a reply plays, the Echo keeps listening **locally**. Saying the wake word
over the reply (barge-in) is detected on the Echo, which then opens a new
session exactly as above. Nothing streams during the reply unless the wake word
is heard.

Only two things open the microphone without a local wake, and both are the
user asking, or being asked, to speak: the **action button**, and a Home
Assistant **follow-up question** ("continue conversation", or an
`ask_question` / `start_conversation` action). Both use the bounded turn stream (`mic_start` with
`lock_mic:true`), which the Echo gates on speech and ends itself after 5s of
nothing; the controller ends it at end of speech exactly as it closes a
session, and the Echo goes back to listening locally.

### What is honest to claim, and what is not

- Say: *audio leaves the Echo only after it hears the wake word, and only
  until you finish speaking.*
- Say: *a false wake sends a few seconds of audio you did not intend.* That is
  true of every wake word system, Amazon's included, and we publish it rather
  than be caught by it.
- Do not say *audio never leaves the device* or *fully local*: the command goes
  to the controller and on to Home Assistant's speech-to-text, wherever the
  user configured that to run.

## Wake word off from Home Assistant

Home Assistant's **Wake word** picker on an Echo's device page turns its wake
word off ("No wake word") and back on. Off, a wake word never starts a turn;
the microphone stays live, so the button and a question Home Assistant asks
(`ask_question`, `start_conversation`) still work.

On an Echo listening privately, off reaches the Echo itself (`wakeWordEnabled`,
capability `wake_word_off`) and it stops at the crossing, so it sends
nothing. Firmware without that capability would still open a session and send
audio before the controller could close it, so off is **refused** for it and
the picker snaps back. An Echo streaming to the controller is stopped by the
controller.

Off behaves the same wherever the wake word is detected (#778). The wake word
neither starts a turn nor interrupts a reply; a turn Home Assistant or the
button starts still listens, and so does a follow-up question. And nothing is
streamed while it is off: if audio arrives from an Echo whose wake word is
off, the controller stops that stream. That case was found on hardware, when
an Echo switched from listening privately to "On the controller" kept a
stream running for 31 seconds under "No wake word".

## States an Echo can be in

The controller resolves one of these per Echo (`em_listen.resolve`) and the
dashboard shows it. Configuration says what was asked for; this says what is
true.

| State | Meaning | Streams continuously? |
|-------|---------|-----------------------|
| `local` | On-Echo wake word, listening | no |
| `controller` | Controller wake word, by configuration | **yes** |
| `diagnostic` | `shadow`, both detectors on | **yes** |
| `legacy` | Asked for On this Echo, but the firmware predates `oww_local_only` | **yes** — says "update firmware for private listening" |
| `degraded` | Asked for On this Echo, but the Echo cannot score (runtime or model missing, or failed to load) | no — **button only**, and says why |
| `unknown` | The Echo has not reported yet | shown as unknown, never as private |

**`degraded` never falls back to streaming.** A device that cannot run its
own wake word is either broken or waiting on an install, and it still answers
the button. Quietly streaming instead would make the dashboard's privacy
statement false without anyone choosing it.

`legacy` does stream, and is shown doing so. That is today's firmware
behaviour; the fix is a firmware update, and the dashboard says so.

The state comes from the Echo itself (`listen_state` on `/control`), never from
the controller's reading of configuration: the Echo is the only party that
knows whether its scorer loaded. `oww_local_only` in `capabilities` says the
firmware *can*; `listen_state` says whether it *is*.

## The session protocol

All of this is negotiated: the Echo announces `oww_local_only`, the controller
announces `listen_session` on its `ack`. **Local listening engages only when
both are present.** Against an older controller the Echo keeps its current
behaviour (continuous stream, triggering on its own wake), because an old
controller only acts on a device wake when frames are arriving.

### Messages

Echo → controller, `/control`:

| `type` | Fields | Meaning |
|--------|--------|---------|
| `listen_state` | `state` (`local`/`stream`/`degraded`), `reason?` | Sent on every change and after every `ack` |
| `oww_wake` | `score`, `threshold`, `ageMs`, **`session`**, **`floor`**, **`barge`**, `preRoll?`, `model?` | A local wake opened session `session`. `ageMs` is how long ago the wake word's last frame was **captured**. `floor` is the Echo's noise floor (RMS). `barge` is true when the speaker was playing. `preRoll` is one clip of the audio that crossed, sent only when the controller announced `wake_preroll`. `model` is the classifier that crossed; absent is `owwModel` (see *Personal wake phrases*) |
| `listen_end` | `session`, `reason` | The Echo closed a session on its own (`ack_timeout`, `max_open`, `muted`, `link`) |

Controller → Echo, `/control`:

| `type` | Fields | Meaning |
|--------|--------|---------|
| `listen_ack` | `session` | The wake was taken; stops the `ackTimeout` clock |
| `listen_close` | `session`, `reason` | End the session. **Ignored if `session` is not the open one** |

`mic_stop` changes meaning slightly under private listening: it ends a bounded
turn stream but never a session (those end only by id) and never the Echo's
local listening, which is what hears a barge-in over the reply. `mic_start` with `lock_mic:true` replaces the
local wake stream for the length of the turn.

Echo → controller, `/data`:

| Code | Layout | Meaning |
|------|--------|---------|
| `0x07` | `[0x07][session u32 BE][seq u16 BE][PCM]` | Session audio, mono `S16_LE` 16 kHz |

### Why sessions are numbered

Control and data travel on different sockets, so a session's first audio can
arrive before or after its `oww_wake`, and a late frame of one session can
arrive after the controller has moved on. Tagging every frame with its session
makes both harmless: the controller holds frames for a session it has not yet
heard about (bounded, `PENDING_MAX_S`), delivers them the moment the wake
arrives, and drops frames for any session it has closed. Untagged audio was
routed by a flag, and a frame landing on the wrong side of a flag flip became
the first half-second of the *next* user's command.

### The first audio of a session

The Echo keeps a ring of recent processed audio (`ringMs`, 2s) with the
capture time of every 80 ms frame. A wake reports the capture time of the
frame that crossed; the session starts **260 ms before** it
(`listen.WakeLead`), then continues live. The scorer crosses a few frames into
a command run on from the wake word, and starting at the crossing cut its
first word: "time is it?" for "what time is it", on 5 of 9 VVV captures
(2026-10-23). Offsets of 240–280 ms gave all nine whole with no "Jarvis"; the
sweep's margin is ±20 ms on one speaker. The lead is counted in frames back
from the crossing frame, because the mic hands frames over in 160 ms pairs
whose stamps jitter by tens of milliseconds. A barge-in's crossing is dated
from the first of its two frames; dated from the second, its session started a
frame late and "stop" reached speech to text as "Nope". In those captures what this adds is
the end of the wake word. The controller sends all of it to speech
to text: `VOICE_PREROLL_DISCARD` (240 ms) applies only to a stream the
controller scored itself, because on a session it removed the first word of a
command spoken straight after the wake word (`em_listen.tail_discard`).
A wake spoken over a reply opens a session the same way and is treated the
same. The Echo cuts its own reply at the crossing (`listen.CutReplyOnBarge`),
but it goes on sounding for up to ~210 ms, the ALSA ring plus one period, and
that audio is sent. Dropping it was tried (2026-10-23) and removed: it fixed
"Oh, never mind" after a pause following the wake word, but that case was
clean without it once the session started earlier and the Echo cut its own
reply, and with it a command run on from the wake word lost its first words
("it." for "what time is it").

The wake word itself is not in that session. "Hey Leo" is about 0.6–0.8s, and
the frames the session sends begin after the crossing, so a checker on the
controller never heard the word. A second ring, about 1.5s plus the scorer's
queue, stays in memory on the wake stream. When the controller has announced
`wake_preroll`, the crossing's `oww_wake` carries `preRoll`: 16 kHz mono
`S16_LE`, ending at the crossing frame, once. Nothing is streamed before the
wake. Firmware that does not see the feature omits the field, and a controller
that does not see the field leaves the wake unchecked. The optional second
stage (`WAKE_VERIFY_URL`, off when unset) is what reads the clip; a timeout or
a transport error accepts, which is `WAKE_VERIFY_ON_ERROR`. The device's ack
clock is 3s from the session opening and already includes `ageMs`, so a checker
timeout near 2s can expire the session before `listen_ack`.

Timestamps come from one `time.Now()` taken when the frame is handed to both
the scorer and the ring, so the scorer's queue delay (up to 640 ms when busy)
never shifts where the session starts, and `ageMs` measures from capture rather
than from when inference finished.

## Wake thresholds on the Echo

The Echo scores against:

- `owwThreshold` normally;
- `bargeInThreshold` while its speaker plays a response or an alarm, **or**
  music, when barge-in is enabled — the same rule the controller applies;
- and while that lower bar is in force, it needs **two consecutive frames**
  above it (`em_barge.decide`'s rule), because a single frame at a bar ten
  times below the wake threshold fired on the assistant's own voice.

The same rule holds for every classifier in `owwExtraModels`, each from its own
threshold and counting its own two frames (HV-389). If any classifier reaches
its second frame while another, wake word or extra, is on its first, the
crossing is held for one frame. The higher score relative to its bar then wins,
a tie going to the wake word, dated from the winner's own first frame. A
crossing is never held twice, and one with nothing else rising is not held.

With barge-in off, a wake heard while a reply plays is still reported and the
controller declines it (`listen_close`), so the rule lives in one place.

## Personal wake phrases

An Echo can listen for more than its wake word (HV-63). `owwExtraModels` lists
up to four more classifiers, each with its own threshold; the Echo scores them
on the same audio features as its wake word, so each costs one small model run
per 80 ms frame rather than a second pipeline. A list that is empty, the
default, is an Echo exactly as before.

Nothing about privacy changes: the Echo still sends nothing until one of its
own classifiers crosses its bar. A crossing from any of them opens a session
the same way, with the same device limits. **A personal phrase's wake also
sends its session's audio from the crossing until it is accepted or closed**,
like any wake; what differs is what the controller does with it.

An extra marked `personal` belongs to one person. Its wake is answered only
when the second-stage check (`WAKE_VERIFY_URL`) accepts it **and** says that
person said it (`person_ok`). The check waits up to
`WAKE_VERIFY_PERSONAL_TIMEOUT_MS` (1.5 s, inside the 3 s ack clock) because it
identifies the voice on the pre-roll. Everything else rejects the wake: a
timeout, an error, a bad answer, a wake with no pre-roll, and no checker
configured at all. The house wake word keeps its own timeout and its
`WAKE_VERIFY_ON_ERROR`.

**A personal phrase runs the house word's pipeline (HV-80).** It differs only
in its word, its person's voice lock and what Home Assistant's side does with
it; everything here is keyed on the `personal` flag, never on a phrase.

- **Ring at the crossing, sound on the ack.** The Echo draws no ring at a
  personal phrase's crossing, so the controller lights it as soon as the wake
  arrives, before arbitration and the check (`personal_ring_early`, default
  on). The wake sound stays on `listen_ack`, exactly as for Hey Leo, so a
  rejected wake never beeps.
- **The check hears the whole phrase.** It gets the pre-roll plus up to
  500 ms of session audio after the crossing (`SessionRouter.peek`, never
  consumed), and the POST says how much (`post_ms`) and how much of
  `WAKE_VERIFY_PERSONAL_TIMEOUT_MS` is left (`budget_ms`). The budget's clock
  starts at the wake, so wait plus check stays inside the Echo's 3 s ack clock
  and the router's 3 s hold.
- **The turn starts after the wake word.** A personal classifier crosses early
  in its last word, and the session (opened `WakeLead` before the crossing)
  would start with "Hey G-" and "-rok"; HA's VAD heard that word and ended the
  turn on the pause after it. An accepted personal session drops its 4 lead
  frames (only when the firmware's pad proves all four came through) and then
  everything up to the first pause after the word: a quiet run of 120 ms, or
  a 30 ms dip 10 dB under the word's peak, whichever comes first, so a
  command run straight on keeps its first word. Never more than
  `personal_tail_max_ms` (600) past the crossing; 0 turns this off. The held
  backlog and the live frames share one trim per session, held by the router
  and dropped when the session closes.

A rejected personal wake is silent. The controller closes the session
(`listen_close` `rejected`), clears the ring it lit, and sends nothing else:
no `listen_ack`, so no wake sound; no Home Assistant turn; nothing leaves the
room past the checker. Music is not ducked for it either. So a TV or the
wrong person shows a brief ring and no sound, as a Hey Leo rejected by the
checker does. A cede or a no-HA stand-down clears it the same way. An accepted
one is acked, and then looks and sounds like any wake. With
`personal_ring_early` off the ring comes only after the accept (HV-63).

Every wake word barges in (HV-389). The Echo cuts its reply at the crossing
whichever word it was. An extra that is not `personal` then runs as the house
word's barge does. A personal phrase is checked first, as any personal wake is:

- **Accepted**, the interrupting turn starts, carrying the model and phrase that
  fired, so Home Assistant receives that phrase as `wake_word_phrase`.
- **Rejected over a reply**, the reply stays cut and nothing else happens: no
  `listen_ack`, so no wake sound, and no turn. A TV or the wrong person saying
  a personal phrase can therefore end a reply, but cannot start anything.
- **Rejected while the turn is thinking**, nothing had been cut, so the running
  turn carries on. Its spinner is left alone until the check accepts.

A personal phrase without a session (an Echo
streaming to the controller) is ignored: those phrases are scored only on the
Echo.

The phrase that fired is what Home Assistant receives as `wake_word_phrase`,
and the turn records the model that fired, never the Echo's configured one.

## Arbitration

First to **hear** wins, not first to arrive. Each claim carries the time its
audio was **captured**, in the controller's clock, measured so that time spent
in flight cannot move it. A home WiFi link loses packets, TCP retransmits
them, and a message can arrive seconds late; arrival time is exactly the
number that lies.

- **A wake the controller scored** is dated by the frame that crossed. The
  continuous stream sends every 80 ms frame, silence included, so frame *n*
  was captured *n* × 80 ms after the stream began; the controller learns
  when that was from the frames that arrived with the least delay
  (`em_listen.CaptureClock`, a sliding minimum that follows the Echo's clock
  drifting against ours). A frame held a second in a retransmit is still
  dated to its capture, and so is one that waited in the controller's own
  queue before it was scored.
- **A wake the Echo detected** carries `capturedMono`, the capture instant
  on the Echo's monotonic clock. The controller maps that clock onto its own
  from the ping replies it already exchanges every 5 s, each of which
  carries the Echo's `mono`: the reply with the shortest round trip in the
  last two minutes pins the mapping to within half that round trip
  (`em_listen.DeviceClock`, the rule NTP uses). A retransmit only lengthens a
  round trip, so it is never the one chosen. Firmware that sends no
  `capturedMono` falls back to arrival − `ageMs` − half the smoothed RTT,
  which is right only when the message was not delayed.

What remains uncorrected is the least delay any frame or ping had — a few
milliseconds — and the Echo's send batching, at most one 80 ms frame; both
are well inside `wakeArbitrationMs`. Neither estimate is ever later than
arrival or more than 3 s before it.

A claim cedes if it was heard within `wakeArbitrationMs` of the current
winner's, whenever it arrives. A granted claim is **never revoked** — that
would cut off a turn already listening — so the winner is the first claim to
arrive among those heard within the window, and the winner is held for
`wakeArbitrationMs` plus 3 s so a late claim still finds it. Holding costs
nothing: a separate wake in another room is told apart by when it was heard,
not by when it arrived. 3 s is the Echo's ack timeout; a private wake later
than that has already closed its session, and the controller ignores a wake
for a session the Echo has closed.

**Every contest is held, and the loudest Echo wins it** (#747).
Whenever two or more Echoes can claim, the first claim is held until 250 ms
after it was heard (`ARB_HOLD_S`, less whatever it already spent in flight),
and every claim heard within the window by then is collected. Nothing is
revoked: no one holds the turn until the hold ends.

Then one is chosen: the **loudest**. Loudness is the wake's averaged level as
the Echo measured it, after echo cancellation and with the mic gain setting
divided out. There is no margin. What has to be right is the room, and
between rooms the lead is large; inside one room the levels sit within a
decibel or two, and which of those Echoes answers does not matter. Loudness
is used only when it can be trusted, and the contest falls back to
earliest-heard when:

- any Echo sent no level (older firmware);
- any Echo heard the wake over its own speaker, since the reading then
  contains the reply or the music; a barge-in is always this case;
- the Echoes' MICPGA or digital gain settings differ, since those are still
  inside the reading.

Why not time: the scorer works in 80 ms frames on a grid that starts at a
different moment on each Echo, so the order of hearing is mostly frame
alignment. Three Echoes side by side reported one word 89 to 224 ms apart
(2026-10-06); sound covers a metre in 3 ms. In one house's fourteen contested
wakes the loudest Echo led every other by at least 9.7 dB, and first-to-hear
chose it in eight.

Not handled: an Echo with a weak microphone reads quiet and can lose the turn
to a louder one further away (#731), and on firmware before v2.18.0 an emOS
Echo reads about 6 dB below a FireOS 5 one (#806). A single-Echo house never waits. Until
2026-10-05 only a mixed fleet, some Echoes detecting on the device and some
scored by the controller, was held, and the earliest heard always won. A
barge-in during playback fires on the second of two frames and is dated from
the first.

The wake log line reports, for a controller-scored wake, how long after
arrival it was scored and how long its frame spent in transit.

**Late copies of one wake word, `nearest` mode only** (HV-495). Heard times
of one utterance can differ by more than `wakeArbitrationMs` when a far Dot
crosses late. So another Dot's claim that *arrives* within
`arbitration_same_utterance_ms` (1500; 0 is off) of the contest opening, or of
the turn being granted, is the same utterance too, if it was heard within 1 s
of the winner (`LATE_COPY_HEARD_S`). It joins an open contest. After the grant
it cedes, unless it leads the winner by `arbitration_takeover_margin_db` in
level or SNR. Then it takes the turn once its own wake check accepts it, and
the quieter winner's turn is cancelled: the one exception to "never revoked"
above. Until the check answers, and if it refuses, the earlier turn carries on.
A winner that is louder or similar, or whose reply has begun, is left alone.

Heard more than 1 s from the winner, it cedes only when clearly weaker: SNR
lower by that margin and no louder, or level lower by it when an SNR is
missing. Otherwise it is its own request, gets its own contest, and cancels
nobody. Barge-ins are not covered.

**Each phrase is its own contest.** A personal phrase is arbitrated only
against wakes of the same phrase, by score relative to each Echo's threshold
for it, so a "Hey Leo" in one room never cancels a personal phrase in another
and the reverse. A personal contest also leaves the house word's loser
cool-down alone. On one Echo, two classifiers crossing on the same 80 ms frame
are one wake, won by the higher score relative to its own bar; the refractory
period after a crossing is shared, so one utterance is one wake whichever
classifier heard it, and a crossing inside the open session is words.

## What each mode costs and loses

| | On this Echo | On the controller |
|--|--------------|-------------------|
| Echo CPU | ~0.4 of a core, always | none for wake word |
| WiFi | nothing while idle | ~32 KB/s per Echo, always |
| Near-miss counter on the dashboard | `—`: the Echo's own window stats carry its peak score | counted on the controller |
| Controller comparison score (`ctrl_wake_score`) | NULL — nothing to compare, and not logged as a miss | recorded |
| Survives a controller restart | wake still detected, no one to answer | no |

Absent measurements store as NULL, never 0: an Echo that did not stream has no
controller score, which is not a controller that scored zero.
