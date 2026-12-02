"""Bounded investigation agent.

After the rules classify a silent crew, the agent runs a short observe -> choose -> act loop:
it picks the next READ-ONLY check from an allowlist, runs it against the Telstra APIs, and
records what it learned. Then it proposes actions for the dispatcher and drafts the message.

Guardrails
- The rules decide the verdict. The agent never changes it.
- It can only run tools in READ_TOOLS, at most ``max_steps`` per assessment.
- Anything that affects the real world (radio check, dispatch, area alert) is only PROPOSED and
  needs dispatcher approval.
- An LLM is optional. If supplied, it may only (a) choose among the checks the rule planner already
  allows and (b) reword the message. Its output is validated; anything invalid falls back to the
  deterministic planner and the template. It never sees patient data (there is none).
- Every step is logged with the reason it was chosen.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Callable, Protocol
from urllib.request import Request, urlopen

from .classifier import LABEL, Assessment, Evidence, Verdict
from .models import AvailabilityResult, LocationResult, OutageStatus, VerificationResult, VerificationVerdict
from .timeutil import local

TIGHT_SURFACE_M2 = 31_416          # a 100 m radius circle
READ_TOOLS = {
    "locate_tight": "Location Retrieval · ask for 100 m accuracy",
    "locate_loose": "Location Retrieval · accept any accuracy",
    "verify_scene": "Location Verification · scene check",
    "recheck_outage": "Network Availability · re-check outage feed",
    "nearest_unit": "Crew telemetry · nearest reporting unit",
}
LLM = Callable[[str], str]


class Toolbox(Protocol):
    def retrieve_location(self, max_surface_m2: int | None = None) -> LocationResult | None: ...
    def verify_scene(self) -> VerificationResult | None: ...
    def outage(self) -> AvailabilityResult | None: ...
    def nearest_units(self) -> list[tuple[str, float]]: ...


@dataclass
class Step:
    tool: str
    why: str
    result: str


@dataclass
class Proposal:
    action: str
    requires_approval: bool = True


@dataclass
class AgentReport:
    steps: list[Step] = field(default_factory=list)
    proposals: list[Proposal] = field(default_factory=list)
    message: str = ""
    planner: str = "rules"      # "rules" or "llm" (LLM chose among allowed checks)
    drafted_by: str = "template"


def _age(seconds: float | None) -> str:
    if seconds is None:
        return "unknown age"
    return f"{int(seconds)} s old" if seconds < 90 else f"{int(seconds // 60)} min old"


def _candidates(ev: Evidence, a: Assessment, done: dict[str, object]) -> list[tuple[str, str]]:
    """Checks the rule planner allows right now, best first, each with its reason."""
    out: list[tuple[str, str]] = []
    silent = a.verdict not in (Verdict.OK,)
    if not silent:
        return out
    if "locate_tight" not in done:
        out.append(("locate_tight", "A precise position decides where help would go."))
    tight = done.get("locate_tight")
    if "locate_loose" not in done and isinstance(tight, LocationResult) and not tight.available:
        out.append(("locate_loose", "The precise request failed, so accept a coarser fix."))
    if "verify_scene" not in done and ev.job_stage == "on_scene" and ev.verification is None:
        out.append(("verify_scene", "The crew should be at the scene; confirm it."))
    if "nearest_unit" not in done and a.verdict in (Verdict.NEEDS_ATTENTION, Verdict.URGENT, Verdict.REVIEW):
        out.append(("nearest_unit", "Have a backup unit ready."))
    if "recheck_outage" not in done and a.verdict in (Verdict.NEEDS_ATTENTION, Verdict.REVIEW):
        out.append(("recheck_outage", "Rule out a newly listed outage before escalating."))
    return out


def _run(tool: str, tools: Toolbox) -> tuple[object, str]:
    if tool in ("locate_tight", "locate_loose"):
        r = tools.retrieve_location(TIGHT_SURFACE_M2 if tool == "locate_tight" else None)
        if r is None:
            return None, "Location Retrieval is switched off."
        if r.available:
            return r, f"Network fix ±{int(r.area.worst_case_radius_m)} m, {_age(r.age_s)}."
        code = r.error.code if r.error else "UNKNOWN"
        if code == "UNABLE_TO_FULFILL_MAX_SURFACE":
            return r, "The network can't place the device within 100 m here."
        return r, f"No network location ({code})."
    if tool == "verify_scene":
        v = tools.verify_scene()
        if v is None:
            return None, ""     # API off or no scene address: nothing to report
        if v.error:
            return v, f"Scene check failed ({v.error.code})."
        text = {VerificationVerdict.TRUE: "Device is within the scene area.",
                VerificationVerdict.FALSE: "Device is outside the scene area.",
                VerificationVerdict.PARTIAL: f"Device is partly in the scene area ({v.match_rate}%).",
                VerificationVerdict.UNKNOWN: "The network can't say."}[v.verdict]
        return v, text
    if tool == "recheck_outage":
        av = tools.outage()
        if av is None:
            return None, "Network Availability is switched off."
        if av.status in (OutageStatus.CURRENT_PLANNED, OutageStatus.CURRENT_UNPLANNED):
            return av, f"An outage is now listed in {av.query.suburb}."
        return av, f"Still no current outage listed in {av.query.suburb}."
    if tool == "nearest_unit":
        units = tools.nearest_units()
        if not units:
            return [], "No other unit is reporting nearby."
        cid, d = units[0]
        return units, f"{cid} is reporting {d / 1000:.1f} km away."
    raise ValueError(f"Tool not allowed: {tool}")


def _llm_choose(llm: LLM, ev: Evidence, a: Assessment, cands: list[tuple[str, str]]) -> str | None:
    prompt = ("You are assisting an ambulance dispatcher. A crew has gone quiet. Choose the single most useful "
              "next check. Reply with only the tool name.\n"
              f"Verdict: {LABEL[a.verdict]} (confidence {a.confidence}). Job stage: {ev.job_stage}.\n"
              "Evidence: " + " ".join(a.reasons) + "\nAllowed tools:\n"
              + "\n".join(f"- {t}: {READ_TOOLS[t]} ({why})" for t, why in cands))
    try:
        pick = llm(prompt).strip().split()[0].strip("`\"'.,")
    except Exception:
        return None
    return pick if pick in {t for t, _ in cands} else None


def _proposals(ev: Evidence, a: Assessment, done: dict[str, object]) -> list[Proposal]:
    units = done.get("nearest_unit") or []
    near = f"{units[0][0]} ({units[0][1] / 1000:.1f} km)" if units else "the nearest unit"
    v = a.verdict
    if v is Verdict.URGENT:
        return [Proposal(f"Dispatch {near} to the crew's last position now."),
                Proposal("Call the crew on GWN radio.")]
    if v is Verdict.NEEDS_ATTENTION:
        if ev.radio == "no_answer":
            return [Proposal(f"Dispatch {near} to the crew's last position.")]
        return [Proposal("Radio check on GWN now."), Proposal(f"Dispatch {near} if there is no answer.")]
    if v is Verdict.REVIEW:
        return [Proposal("Radio check on GWN."), Proposal("Review the location evidence.")]
    if v is Verdict.NETWORK_EVENT:
        return [Proposal(f"Raise one area alert for {ev.availability.query.suburb if ev.availability else 'the area'}."),
                Proposal("Reach affected crews by GWN radio.")]
    if v is Verdict.DEVICE_OR_BEARER:
        return [Proposal("Log a device ticket.", requires_approval=False)]
    if v is Verdict.EXPECTED_QUIET:
        if a.confidence < 0.7 and ev.radio is None:
            return [Proposal("Radio check on GWN to confirm, since confidence is not high.")]
        return [Proposal(f"No action before {local(a.deadline, '%H:%M')}." if a.deadline else "No action.",
                         requires_approval=False)]
    return []


def _template(ev: Evidence, a: Assessment, done: dict[str, object], props: list[Proposal]) -> str:
    loc = next((done[k] for k in ("locate_tight", "locate_loose")
                if isinstance(done.get(k), LocationResult) and done[k].available), None)
    where = f" Network fix ±{int(loc.area.worst_case_radius_m)} m, {_age(loc.age_s)}." if loc else ""
    first = a.reasons[0] if a.reasons else ""
    rec = f" Recommended: {props[0].action}" if props else ""
    return f"{ev.crew_id}: {LABEL[a.verdict]}. {first}{where}{rec}"


def investigate(ev: Evidence, a: Assessment, tools: Toolbox, llm: LLM | None = None, max_steps: int = 5) -> AgentReport:
    rep = AgentReport()
    done: dict[str, object] = {}
    for _ in range(max_steps):
        cands = _candidates(ev, a, done)
        if not cands:
            break
        tool, why = cands[0]
        if llm is not None and len(cands) > 1:
            pick = _llm_choose(llm, ev, a, cands)
            if pick is not None:
                tool, why = next(c for c in cands if c[0] == pick)
                rep.planner = "llm"
        value, text = _run(tool, tools)
        done[tool] = value if value is not None else False
        if text:
            rep.steps.append(Step(READ_TOOLS[tool], why, text))
    rep.proposals = _proposals(ev, a, done)
    rep.message = _template(ev, a, done, rep.proposals)
    if llm is not None:
        try:
            draft = llm("Rewrite this dispatcher note in one or two plain sentences. Keep every fact, the crew ID "
                        "and the recommended action. Add nothing.\n" + rep.message).strip()
            if ev.crew_id in draft and 20 <= len(draft) <= 400:
                rep.message, rep.drafted_by = draft, "llm"
        except Exception:
            pass
    return rep


def anthropic_llm(model: str | None = None, timeout: float = 20.0) -> LLM:
    """Optional LLM backend (not exercised by the tests or the web export). Needs ANTHROPIC_API_KEY."""
    key = os.environ["ANTHROPIC_API_KEY"]
    model = model or os.environ.get("LIFELINE_LLM_MODEL", "claude-haiku-5-5")

    def call(prompt: str) -> str:
        req = Request("https://api.anthropic.com/v1/messages", method="POST",
                      data=json.dumps({"model": model, "max_tokens": 200,
                                       "messages": [{"role": "user", "content": prompt}]}).encode(),
                      headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                               "content-type": "application/json"})
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())["content"][0]["text"]
    return call
