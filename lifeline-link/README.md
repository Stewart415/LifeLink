# Lifeline Link

Network-aware silent-crew triage for ambulance dispatch. Telstra IoT Fest 2026, theme: Safety and risk reduction.

When a crew goes quiet, Lifeline Link combines four Telstra network APIs with crew-device telemetry and
tells the dispatcher, in plain language and with the evidence shown, whether the silence is
**expected-quiet** (known blackspot, indoors), a **network event** (area outage), a **device or carrier
issue**, or **needs attention**. A duress press always returns **URGENT**.

## Quick start

Python 3.11+ and only the standard library (pytest for tests).

```bash
python -m pytest -q                          # 89 tests
python -m lifeline.cli list                  # 29 demo scenarios
python -m lifeline.cli run known_blackspot   # replay one, as the dispatcher would see it
python -m lifeline.cli agent unexplained_silence  # the bounded agent's checks, proposals and drafted note
python -m lifeline.evaluate --runs 300            # 3 seeds, ablation and variants (~10 min)
```

**Dispatcher console (the main demo).** Open `web/index.html` in a browser: double-click it, or serve it with
`python -m http.server 8000 --directory web` and go to `http://localhost:8000`. Pick a scenario, press Play,
and switch each Telstra API off to see the verdict change. The Evaluation tab shows the simulated results.
The page only replays `web/data.json` (`web/data.js` is the same data for double-click use), which
`python -m lifeline.web` rebuilds from the Python code.

For live sandbox calls, set `TELSTRA_SANDBOX_TOKEN` in your environment and run with `USE_MOCK=0` (see Run
modes below). `python -m lifeline.live` also reads the token from a `.env` file copied from `.env.example`.
Never commit `.env`.

**You need a new sandbox token.** No token is included in this project, and sandbox tokens expire, so
generate a fresh one before any live call:

1. Sign in at the Telstra TDev portal and open **Sandbox**.
2. Pick one of the four IoT APIs and select an API key whose scopes cover all four (Network Availability,
   IoT Loss of Connectivity, Beta Location Retrieval, Beta Location Verification), environment **sandbox**.
3. Press **Generate token** and use it as `TELSTRA_SANDBOX_TOKEN`, or paste it when `python -m lifeline.live` asks.

An expired or missing token returns `401`; generate a new one and try again. The tests, the scenarios, the
mock server and the console need no token: they run on recorded and simulated responses.

## How this meets the brief

| The brief asks for | Where it is |
|---|---|
| A real problem and user context | Ambulance crews and their dispatchers. Three findings from paramedic interviews are built into the rules ("From the paramedics", below). |
| Multiple signals combined | `lifeline/classifier.py` combines the four Telstra APIs with device heartbeats, GPS, the pre-gap acknowledgement, radio checks and duress. |
| Signal → Insight → Decision → Action | The pipeline in the table below. Every verdict carries a confidence, an evidence list, a deadline and a proposed action. |
| Measurable outcomes | `python -m lifeline.evaluate`: time to escalate, false alarms, missed emergencies and correct cause, against the service's 30-minute check-in. Results in `results/`. |
| Behaviour in changing conditions | 25 scenarios replayed on 30-second ticks: a deadline is missed (`blackspot_overrun`), an outage is listed late (`area_outage_unlisted`), a queued duress lands (`duress_in_dead_zone`). `results/sensitivity_n300.md` shows what happens if the assumptions are wrong. |
| Extending Telstra API capabilities | "Opportunities to extend Telstra's APIs", below. |
| Agentic AI and automation | `lifeline/agent.py`: a bounded agent plans up to five read-only checks, proposes actions for dispatcher approval and drafts the note. `python -m lifeline.cli agent <scenario>` shows it. Median time to escalate an emergency is 1 minute in simulation. |

## Run modes: recorded, mock server, real sandbox

One switch, `USE_MOCK`, picks where Telstra API calls go (`lifeline.adapters.make_transport()`):

| `USE_MOCK` | Calls go to | Label shown |
|---|---|---|
| `1` (default) | Recorded responses in `fixtures/`. Responses recorded from the real sandbox by `lifeline.live` (in `fixtures/live/`) replace the portal captures automatically, but only if they succeeded the same way (an expired-token 401 is ignored). | `sandbox-fixture` |
| `server` | Real HTTP calls to the local mock server, `http://127.0.0.1:8787` (`MOCK_BASE_URL` to change) | `mock-server` |
| `0` | Real HTTP calls to the Telstra sandbox (needs `TELSTRA_SANDBOX_TOKEN`) | `sandbox-live` |

Moving from the mock server to Telstra only changes the base URL.

**Local mock server.** Plain Python, no installs. Same paths as the sandbox (with or without the
`/telstradev/v1/sandbox` prefix), the same sandbox trigger numbers, and the gateway's 401 when no token is sent.

```bash
python3 -m lifeline.mockserver                                       # answer from recorded responses
python3 -m lifeline.mockserver --scenario duress_open_sky --speed 10 # answer from a scenario timeline
```

In scenario mode, simulated time starts 2 minutes before the crew goes quiet. `GET /_sim/clock` shows it,
and `POST /_sim/clock {"time": "..."}` jumps to a moment.

**The demo over real HTTP.** `python3 -m lifeline.cli run <scenario> --http` runs a scenario with every API
call going over HTTP to a mock server serving that scenario. The verdicts are identical to the in-process run.

**Scenario engine.** `lifeline/simulator.py` drives every scenario from a fixed timeline (the ambulance moves,
enters a gap or an outage suburb, the phone drops, duress fires), so the demo plays the same way every time.
Everything it produces is labelled simulated, including the crew phone app's signal log, GPS and GWN radio events.

Not done: a mock generated straight from the CAMARA OpenAPI specs (Prism, WireMock or Mockoon need packages
not available here), and Orange's public CAMARA playground, which shows the standard Location Verification
format but is not Telstra.

## Real sandbox calls

```bash
python3 -m lifeline.live
```

Paste a fresh sandbox token when asked (typing is hidden; it is never printed or saved). The probe makes
22 real calls across the four APIs, runs each response through the project's parsers, saves them to
`fixtures/live/` with token-free curl commands, and writes `results/live_probe.md`. That report says
which assumptions in the adapters were right (Network Availability parameter names, the Location
Verification path and body, which trigger number returns which error).

## Bounded investigation agent

`lifeline/agent.py`. After the rules classify a silent crew, the agent runs up to five read-only checks
from a fixed list (100 m location request, coarser fallback, scene check, outage re-check, nearest
reporting unit), then proposes actions and drafts the dispatcher's note. It never changes the verdict,
and anything that touches the real world is only proposed, marked as needing dispatcher approval. An
LLM is optional (`anthropic_llm()`, needs `ANTHROPIC_API_KEY`): it may only choose among the checks the
planner already allows and reword the note, and invalid output falls back to the built-in planner and
template. The LLM path is covered by tests with a stand-in model and has not been run against a real one.

## Crew phone (before the gap)

The console's crew-phone panel shows the simulated crew app: the pre-gap warning with time to the gap
and expected time back, the acknowledgement, the job pack loaded for the job type, paperwork saved while
offline, and each duress delivery path as it is tried.

## Signal → Insight → Decision → Action

| Stage | What happens |
|---|---|
| Signal | Loss of Connectivity (SIM dropped), Network Availability (outage in suburb), Location Retrieval (where, how fresh), Location Verification (still at scene?), plus device heartbeats, pre-gap acknowledgement and duress |
| Insight | Which devices are silent, since when, and what explains it: known gap, area outage, peers dropping together, indoor at scene, carrier failover |
| Decision | Deterministic rules → verdict, confidence, evidence list, deadline (`lifeline/classifier.py`) |
| Action | Wait with a deadline, one area alert, device ticket, radio check, or nearest-unit dispatch |

## Opportunities to extend Telstra's APIs

Building against the sandbox showed three places where a small API addition would remove a workaround.
These come from `api-notes.md`; some may be sandbox limits only.

1. **A reconnect event for IoT Loss of Connectivity.** No reconnect event was seen, so recovery is inferred
   from device heartbeats. A "connectivity restored" notification would let a verdict clear without them.
2. **Coverage quality in Network Availability.** The API reports outages, not coverage, so known blackspots
   come from Lifeline Link's own coverage layer. The learned-gap list (`lifeline/coverage.py`) is the kind of
   data that could seed a coverage endpoint.
3. **A true last-seen time in Location Retrieval.** In the sandbox `lastLocationTime` equals the request
   time, so a successful response never shows a stale fix. A real last-seen time would let the network fix
   be weighed against the last GPS fix by age.

## Layout

```
lifeline/
  models.py            normalised types; every result has a source label
  errors.py            error taxonomy from captured responses (3 shapes, prefixed + plain codes)
  phone.py timeutil.py geo.py
  adapters/            one adapter per API; Live / Fixture / Sim transports share each parser
  classifier.py        the rules (duress > radio > device pattern > outage/peers > known gap > escalate)
  agent.py             bounded investigation agent: read-only checks, proposals, drafted note
  coverage.py          known and learned coverage gaps
  simulator.py         world with ground truth; answers in raw sandbox shapes
  baseline.py          the service's 30-minute check-in timer, for comparison
  evaluate.py          seeded batch scoring + per-API ablation
  prep.py              pre-gap warning and job-pack prefetch (reference material only)
  cli.py               replay named scenarios; show the agent's investigation
  mockserver.py        local mock of the sandbox paths
  live.py              probe the real sandbox and record the responses
  web.py               export the runs the console replays
web/                   dispatcher console (index.html) and its data
fixtures/              30 responses captured from the TDev sandbox (21 Nov 2026), tokens removed
results/               evaluation output (markdown + JSON)
api-notes.md           what each API actually does, and open questions
```

## Source labels (shown everywhere)

- `sandbox-live`: a real call to the TDev sandbox
- `sandbox-fixture`: a replay of a captured sandbox response
- `mock-per-spec`: built from the public spec, never seen live
- `simulated`: produced by the simulator (all crews, heartbeats, coverage layer, LoC events)

## Simulated results (300 incidents per seed, seeds 42, 43, 44)

Mean across the three seeds, with the range. Compared with the service's 30-minute check-in timer.

| Metric | Lifeline Link | 30-min check-in |
|---|---|---|
| False alarms per 100 non-emergency silences | 9.8 (9.4–10.5) | 19.5 (17.5–20.9) |
| Median time to escalate an emergency | 1.0 min | 13.0 min (8–16) |
| Slowest 10% of emergencies | 13.3 min | 29.5 min |
| Emergencies missed | 0 | 0 |
| Correct cause 3 min after silence | 95% (93–96%) | n/a |

**Confidence means something.** High-confidence verdicts were right 98% of the time, medium 94%, low 71%
(900 verdicts pooled).

**Sensitivity** (`python3 -m lifeline.sensitivity`, `results/sensitivity_n300.md`): one assumption changed at
a time. Lifeline Link stays ahead on false alarms and speed with a 20-minute timer, with 60% or 95% of
blackspots fading in, with satellite delays of 1 or 6 minutes, and with real on-scene times 25% shorter or
longer (false alarms 5.5 and 13.4 per 100). The one exception: a 45-minute check-in raises fewer false
alarms (6.1 vs 9.8), because it waits so long that most silences end first; its slowest 10% of emergencies
then take 44.5 minutes against 13.3.

**What each Telstra API contributes** (false alarms per 100; 9.8 with all four on). With an API off, the
system falls back on its own data, so the cleanest comparison is with the fallback off too: without Loss of
Connectivity 22.5 (11.1 with the fallback), without Location Retrieval 16.6 (9.8 with the fallback), without
Network Availability 21.7. Without Location Verification, cases needing human review at +3 min rise to 19%.

**What each fix adds** (false alarms per 100 without it): job-type on-scene windows 18.7, learned gaps 11.9,
phone signal-log check 11.3, growing exit margin 10.5; all of them off 24.8.

**Single-technology outages.** A listed outage only explains a silence if it covers every technology the
crew devices can use (assumed 4G and 5G). A 5G-only outage no longer hides a crash.

**Trade-offs.** The slowest emergencies got slower as false alarms fell: a crash where signal was already
weak looks like a new blackspot for 12 minutes, and longer on-scene windows delay an emergency indoors with
no duress pressed. Both still escalate well before the check-in timer.

Full tables: `results/eval_seeds_n300.md`, `results/eval_seed4*_n300.md`. These are simulator results with
synthetic crews and assumed parameters, not field results.

## From the paramedics

Three things paramedics told us are built in:

- **The MDT does not log signal strength.** So the signal log that tells a fading blackspot from an abrupt
  crash is kept by the crew phone app, not the MDT. MDT-only crews have no signal log and don't get that rule.
- **Crews phone in to say they're OK when they lose signal.** The dispatcher can enter "Crew called in OK"
  (`called_in`), which holds the crew at Expected-quiet for one check-in interval (30 minutes). Duress and an
  unanswered radio check still override it. The check-in timer baseline is reset by the call too.
- **Being alone with a patient is hardest.** Single-officer crews get on-scene and new-blackspot windows
  shortened to 60%, so a check-in is prompted sooner. This deliberately raises more prompts for those crews;
  the evaluation does not include single-officer crews, so the cost is not measured.

## Scene geofence

For a crew marked on scene, a 300 m geofence around the scene address is checked against each device's own
GPS, and cross-checked with Location Verification (Telstra's network-side geofence). With no status update:

- **the vehicle leaves while the crew phone stays** → Needs attention (the vehicle is moving without the crew)
- **the vehicle leaves at 60 km/h or more within 10 minutes of arriving** → Needs attention
- **the vehicle leaves otherwise** → Needs review (probably left for hospital without updating status)
- **the crew phone leaves while the vehicle stays** → Needs review, or Needs attention for a single-officer crew

Scenarios: `vehicle_leaves_without_crew`, `arrives_then_speeds_away`, `leaves_scene_no_status`,
`officer_wanders_from_scene`. The 300 m, 60 km/h and 10-minute values are assumptions. These cases are not in
the random evaluation, so their false-alarm cost is not measured. It prompts a check; it accuses no one.

## Design rules

- Duress always wins. Expected-quiet always has a deadline and escalates when it passes.
- Missing evidence is neither evidence of wrongdoing nor of safety.
- Errors caused by our own requests (`INVALID_AREA`, `INVALID_ARGUMENT`, …) raise a system alert, never a crew verdict.
- With no network evidence at all, fall back to the plain check-in timer.
- Rules decide; an LLM may only rephrase the evidence list for the dispatcher.
- No patient data anywhere. Job packs are reference material. All data synthetic.
