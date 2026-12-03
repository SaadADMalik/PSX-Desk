"""The brief workflow: a LangGraph StateGraph over durable, fenced steps.

    START ─┬─ technical_analysis ─┐
           ├─ fundamental_analysis├─► verify_reports ─┬─► bull_case ─┐
           └─ news_analysis ──────┘      (code)       └─► bear_case ─┴─► verify_cases
                                            │ nothing verifiable           │ (code)
                                            ▼                              ▼
                                          park ◄──── no case ──────── judgement ◄─┐
                                                                         ▼        │ retry
                                                   give_up ◄── 3 tries ─ verification
                                                                         ▼ ok  (code)
                    announcements (data) ─► risk_gate (code) ─► remember ─► proposal ─► END
                                                                       (only if actionable;
                                                                        a human decides)

Two layers, each doing what it is good at:
  * LangGraph orchestrates the agents inside one run: the parallel branches and where
    they join, the judge ⇄ verifier loop, the routes to "park" and "give up".
  * The engine (engine.py) orchestrates runs: which worker owns one (lease + fencing
    token), retries with backoff, and failing for good. LangGraph, as a library, has
    no notion of several workers sharing a queue.

Each node does its work through `ctx.step(name, fn)`, a checkpoint: if the step already
succeeded (in this attempt or a crashed earlier one), its stored result is returned and
`fn` is not called. So the graph can be re-run from START after any crash and it
continues where it stopped.

Rules this relies on:
  * steps must be safe to repeat (the in-flight one is redone after a crash);
  * anything not checkpointed must be deterministic or cheap to redo (evidence
    lookups, the verifier, the risk gate's inputs).

Grounding happens at every hand-off, not only at the end: specialists' points are
verified before the debaters see them, the debaters' arguments before the judge
sees them, and the judge's brief before anyone else does. If the brief is
unusable, the verifier's reasons go back to the judge for a rewrite.
"""

import asyncio
import operator
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, TypedDict

from contracts import (
    AnalysisReport,
    AnalysisRequest,
    Brief,
    Case,
    DebateRequest,
    Evidence,
    Judgement,
    ProposeTradeRequest,
    RiskAssessment,
    Side,
    Verification,
)
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from orchestrator.desk import Desk
from orchestrator.risk import RiskPolicy, assess
from orchestrator.store import DEBATE, SPECIALISTS, LeaseLost, Run, Step, Store
from orchestrator.verify import verify_brief, verify_case, verify_report


class Park(Exception):
    """Not now: give the run back and try later (e.g. every agent is down)."""

    def __init__(self, reason: str, reset: list[str]) -> None:
        super().__init__(reason)
        self.reason, self.reset = reason, reset


class StepFailed(Exception):
    def __init__(self, step: str, error: str, attempts: int) -> None:
        super().__init__(f"{step} failed (attempt {attempts}): {error}")
        self.step, self.error, self.attempts = step, error, attempts


Chaos = Callable[[str], Awaitable[None]]


def describe(e: BaseException) -> str:
    """Readable cause. anyio task groups (the MCP client uses them) wrap the real error
    in an ExceptionGroup whose own message says nothing useful."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return f"{type(e).__name__}: {e}"


@dataclass
class RunContext:
    store: Store
    run: Run
    steps: dict[str, Step]
    chaos: Chaos | None = None
    resumed: list[str] = field(default_factory=list)

    async def step(self, name: str, fn: Callable[[], Awaitable[Any]], *,
                   optional: bool = False) -> Any:
        done = self.steps.get(name)
        if done is not None and done.status == "succeeded":
            self.resumed.append(name)
            return done.result
        attempts = await self.store.start_step(self.run, name)
        try:
            result = await fn()
        except LeaseLost:
            raise
        except Exception as e:
            error = describe(e)[:4000]
            checkpoint = getattr(e, "checkpoint", None)
            await self.store.finish_step(self.run, name, "failed", result=checkpoint,
                                         error=error)
            self.steps[name] = Step(name, "failed", attempts, checkpoint, error)
            if optional:
                return None
            raise StepFailed(name, error, attempts) from e
        await self.store.finish_step(self.run, name, "succeeded", result=result)
        self.steps[name] = Step(name, "succeeded", attempts, result, None)
        if self.chaos is not None:
            await self.chaos(name)
        return result

    async def reset(self, names: list[str]) -> None:
        await self.store.reset_steps(self.run, names)
        for n in names:
            s = self.steps[n]
            self.steps[n] = Step(n, "pending", s.attempts, s.result, s.error)

    def failed(self, names: list[str]) -> dict[str, str]:
        return {n: self.steps[n].error or "failed" for n in names
                if self.steps[n].status == "failed"}


@dataclass(frozen=True)
class WorkflowConfig:
    specialist_tries: int = 2
    max_judgements: int = 3
    retry_pause_s: float = 2.0
    policy: RiskPolicy = field(default_factory=RiskPolicy)


async def _retrying(fn: Callable[[], Awaitable[Any]], tries: int, pause_s: float) -> Any:
    for attempt in range(1, tries + 1):
        try:
            return await fn()
        except Exception:
            if attempt == tries:
                raise
            await asyncio.sleep(pause_s * attempt)


# ---------------------------------------------------------------- the graph
#
# The workflow's shape is a LangGraph StateGraph. LangGraph decides what runs, in what
# order, what runs in parallel, and where a decision routes. Each node does its work
# through `ctx.step` (above), so every result is checkpointed in workflow_steps with the
# run's fencing token, and a node whose step already succeeded returns its stored result
# instead of calling an agent again. That is why the graph is compiled without a
# LangGraph checkpointer: resuming after a crash re-runs the graph from START, and the
# fenced step store makes every finished node instant. (LangGraph's Postgres saver
# writes checkpoints without knowing about leases, so a stalled worker could still
# write after another worker took the run over; our store refuses that write.)


def _merge(a: dict | None, b: dict | None) -> dict:
    return {**(a or {}), **(b or {})}


class BriefState(TypedDict, total=False):
    """What flows between nodes. Lists and dicts written by parallel branches have
    reducers, so three specialists (or two debaters) can write in the same step."""
    req: AnalysisRequest
    reports: Annotated[list[AnalysisReport], operator.add]  # one per specialist that ran
    raw_cases: Annotated[list[Case], operator.add]  # one per debater that ran
    checks: Annotated[dict[str, Verification], _merge]  # the verifier, at every hand-off
    failures: dict[str, str]
    evidence: dict[str, Evidence]
    debate: DebateRequest
    cases: list[Case]
    cases_missing: list[str]
    judged: Judgement
    judge_tokens: int
    verdict: str  # after verification: "ok" | "retry" | "give_up"
    error: str
    verified: dict
    final: Brief
    risk: RiskAssessment
    proposed: dict | None
    parked: Park | None


def _deps(config: RunnableConfig) -> tuple[RunContext, Desk, WorkflowConfig]:
    c = config["configurable"]
    return c["ctx"], c["desk"], c["cfg"]


# ---- 1. specialists: three parallel branches; a failed one is recorded, not fatal

def _specialist(skill: str):
    async def node(state: BriefState, config: RunnableConfig) -> dict:
        ctx, desk, cfg = _deps(config)
        req = state["req"]

        async def call() -> dict:
            report = await _retrying(lambda: desk.analyse(skill, req), cfg.specialist_tries,
                                     cfg.retry_pause_s)
            return report.model_dump(mode="json")

        raw = await ctx.step(skill, call, optional=True)
        return {"reports": [AnalysisReport.model_validate(raw)] if raw else []}
    return node


async def verify_reports(state: BriefState, config: RunnableConfig) -> dict:
    """Fan-in after the specialists. Facts come from their source, not from the reports
    that cite them; unverifiable points are dropped before the debaters read them."""
    ctx, desk, _ = _deps(config)
    order = {s: i for i, s in enumerate(SPECIALISTS)}
    reports = sorted(state["reports"], key=lambda r: order.get(r.agent, len(order)))
    failures = ctx.failed(SPECIALISTS)
    if not reports:
        return {"failures": failures,
                "parked": Park(f"no specialist analysis: {failures}", reset=SPECIALISTS)}
    evidence = await desk.evidence(sorted({i for r in reports for i in r.evidence_ids}))
    checks: dict[str, Verification] = {}
    verified = []
    for r in reports:
        r, checks[r.agent] = verify_report(r, evidence)
        if r.points:
            verified.append(r)
        else:
            failures[r.agent] = "every point failed verification"
    if not verified:
        return {"failures": failures, "evidence": evidence, "checks": checks,
                "parked": Park("no verifiable specialist analysis", reset=SPECIALISTS)}
    req = state["req"]
    return {"failures": failures, "evidence": evidence, "checks": checks, "parked": None,
            "debate": DebateRequest(symbol=req.symbol, request_id=req.request_id,
                                    lane=req.lane, reports=verified, missing=failures)}


def after_reports(state: BriefState) -> str | list[str]:
    return "park" if state.get("parked") else DEBATE  # both debaters, in parallel


# ---- 2. debate: bull and bear in parallel, blind to each other

def _debater(side: Side, step: str):
    async def node(state: BriefState, config: RunnableConfig) -> dict:
        ctx, desk, _ = _deps(config)

        async def call() -> dict:
            return (await desk.argue(side, state["debate"])).model_dump(mode="json")

        raw = await ctx.step(step, call, optional=True)
        return {"raw_cases": [Case.model_validate(raw)] if raw else []}
    return node


async def verify_cases(state: BriefState, config: RunnableConfig) -> dict:
    """Fan-in after the debate: unverifiable arguments are dropped before the judge."""
    ctx, _, _ = _deps(config)
    sides = [s.value for s in Side]
    checks: dict[str, Verification] = {}
    cases: list[Case] = []
    for c in sorted(state["raw_cases"], key=lambda c: sides.index(c.side.value)):
        case, checks[f"{c.side.value}_case"] = verify_case(c, state["evidence"])
        if case.arguments:
            cases.append(case)
    missing = [s for s in sides if s not in {c.side.value for c in cases}]
    parked = None if cases else Park(f"no debate case: {ctx.failed(DEBATE)}", reset=DEBATE)
    return {"cases": cases, "cases_missing": missing, "checks": checks, "parked": parked,
            "judge_tokens": 0}


def after_cases(state: BriefState) -> str:
    return "park" if state.get("parked") else "judgement"


# ---- 3. judgement ⇄ verification: a rejected brief goes back with the reasons

async def judgement(state: BriefState, config: RunnableConfig) -> dict:
    ctx, desk, _ = _deps(config)
    previous = ctx.steps["verification"]
    feedback = (previous.result or {}).get("feedback", []) if previous.status == "failed" \
        else []

    async def call() -> dict:
        j = await desk.judge(state["debate"].model_copy(update={"cases": state["cases"],
                                                                "feedback": feedback}))
        return j.model_dump(mode="json")

    judged = Judgement.model_validate(await ctx.step("judgement", call))
    # rejected drafts cost tokens too
    return {"judged": judged, "judge_tokens": state["judge_tokens"] + judged.tokens_used}


async def verification(state: BriefState, config: RunnableConfig) -> dict:
    ctx, _, cfg = _deps(config)
    judged, evidence = state["judged"], state["evidence"]

    async def check() -> dict:
        brief, v = verify_brief(judged.brief, evidence)
        return {"brief": brief.model_dump(mode="json"), "verification": v.model_dump()}

    try:
        return {"verified": await ctx.step("verification", check), "verdict": "ok"}
    except StepFailed as e:
        if ctx.steps["judgement"].attempts >= cfg.max_judgements:
            return {"verdict": "give_up", "error": e.error}
        await ctx.reset(["judgement"])
        return {"verdict": "retry"}


def after_verification(state: BriefState) -> str:
    return {"ok": "announcements", "retry": "judgement", "give_up": "give_up"}[state["verdict"]]


# ---- 4. the risk gate (code), with the announcements it needs; memory (best effort)

async def announcements(state: BriefState, config: RunnableConfig) -> dict:
    """The gate's announcement rule must see the company's recent announcements even
    when the news agent failed: that is a data lookup, not analysis, so fetch it here.
    If it cannot be fetched either, the gate vetoes trading (it cannot rule out news)."""
    ctx, desk, _ = _deps(config)
    evidence = state["evidence"]

    async def call() -> dict:
        have = next((ev for ev in evidence.values() if ev.kind == "news"), None)
        if have is not None:
            return {"source": "news agent", "evidence": None}
        ev = await desk.announcements(state["req"].symbol)
        return {"source": "fetched by the gate", "evidence": ev.model_dump(mode="json")}

    news = await ctx.step("announcements", call, optional=True)
    if news and news.get("evidence"):
        ev = Evidence.model_validate(news["evidence"])
        return {"evidence": {**evidence, ev.id: ev}}
    return {}


async def risk_gate(state: BriefState, config: RunnableConfig) -> dict:
    ctx, _, cfg = _deps(config)
    verified = state["verified"]
    brief = Brief.model_validate(verified["brief"])
    verification_ = Verification.model_validate(verified["verification"])

    async def gate() -> dict:
        b, risk = assess(brief, state["evidence"], failures=state["failures"],
                         cases_missing=state["cases_missing"], verification=verification_,
                         policy=cfg.policy)
        return {"brief": b.model_dump(mode="json"), "risk": risk.model_dump(mode="json")}

    gated = await ctx.step("risk_gate", gate)
    return {"final": Brief.model_validate(gated["brief"]),
            "risk": RiskAssessment.model_validate(gated["risk"])}


async def remember(state: BriefState, config: RunnableConfig) -> dict:
    ctx, desk, _ = _deps(config)
    as_of = max((ev.as_of for ev in state["evidence"].values()), default="")

    async def call() -> dict:
        return {"stored": await desk.remember(f"brief:{ctx.run.id}", state["final"], as_of)}

    await ctx.step("remember", call, optional=True)
    return {}


# ---- 5. a paper-trade proposal, only for briefs the risk gate cleared. Optional: a
# missing proposal never costs the brief. Idempotent in the broker (run:<id>).

async def proposal(state: BriefState, config: RunnableConfig) -> dict:
    ctx, desk, _ = _deps(config)
    risk, final = state["risk"], state["final"]

    async def call() -> dict:
        if not risk.actionable:
            return {"action": "none", "reason": "not actionable"}
        r = await desk.propose(ProposeTradeRequest(
            run_id=str(ctx.run.id), symbol=state["req"].symbol,
            brief=final.model_dump(mode="json"), risk=risk.model_dump(mode="json")))
        return r.model_dump(mode="json")

    return {"proposed": await ctx.step("proposal", call, optional=True)}


# ---- the ends that are not a brief: the engine decides what happens to the run

async def park(state: BriefState, config: RunnableConfig) -> dict:
    """Not now (every agent down, nothing verifiable): give the run back for later."""
    raise state["parked"]


async def give_up(state: BriefState, config: RunnableConfig) -> dict:
    """The judge never wrote a brief the verifier could accept: fail the run."""
    _, _, cfg = _deps(config)
    raise StepFailed("verification", state["error"], cfg.max_judgements)


def build_graph():
    g = StateGraph(BriefState)
    for skill in SPECIALISTS:
        g.add_node(skill, _specialist(skill))
        g.add_edge(START, skill)
    g.add_node("verify_reports", verify_reports)
    g.add_edge(SPECIALISTS, "verify_reports")  # waits for all three
    g.add_conditional_edges("verify_reports", after_reports, ["park", *DEBATE])
    g.add_node("bull_case", _debater(Side.bull, "bull_case"))
    g.add_node("bear_case", _debater(Side.bear, "bear_case"))
    g.add_node("verify_cases", verify_cases)
    g.add_edge(DEBATE, "verify_cases")  # waits for both
    g.add_conditional_edges("verify_cases", after_cases, ["park", "judgement"])
    g.add_node("judgement", judgement)
    g.add_node("verification", verification)
    g.add_edge("judgement", "verification")
    g.add_conditional_edges("verification", after_verification,
                            ["announcements", "judgement", "give_up"])
    g.add_node("announcements", announcements)
    g.add_node("risk_gate", risk_gate)
    g.add_node("remember", remember)
    g.add_node("proposal", proposal)
    g.add_edge("announcements", "risk_gate")
    g.add_edge("risk_gate", "remember")
    g.add_edge("remember", "proposal")
    g.add_edge("proposal", END)
    g.add_node("park", park)
    g.add_node("give_up", give_up)
    g.add_edge("park", END)
    g.add_edge("give_up", END)
    return g.compile()


GRAPH = build_graph()


def graph_mermaid() -> str:
    """The workflow as a Mermaid diagram (docs, the Under the hood page)."""
    return GRAPH.get_graph().draw_mermaid()


async def brief_workflow(ctx: RunContext, desk: Desk, req: AnalysisRequest,
                         cfg: WorkflowConfig = WorkflowConfig()) -> dict:
    """Run the graph for one run. Park and StepFailed propagate to the engine, which
    decides between retrying later and failing the run."""
    s = await GRAPH.ainvoke({"req": req, "reports": [], "raw_cases": [], "checks": {}},
                            {"configurable": {"ctx": ctx, "desk": desk, "cfg": cfg},
                             "recursion_limit": 50})
    proposed = s.get("proposed")
    out = _result(req, s["final"], s["risk"],
                  Verification.model_validate(s["verified"]["verification"]), s["checks"],
                  s["reports"], s["cases"], s["failures"], s["cases_missing"], s["judged"],
                  s["evidence"], s["judge_tokens"],
                  memory_error=ctx.failed(["remember"]).get("remember"))
    out["proposal"] = proposed or {"action": "error", "reason": ctx.failed(["proposal"])
                                   .get("proposal", "failed")}
    out["tokens"]["portfolio-agent"] = (proposed or {}).get("tokens_used", 0)
    out["tokens"]["total"] += out["tokens"]["portfolio-agent"]
    return out


def _result(req, brief: Brief, risk: RiskAssessment, verification: Verification,
            checks: dict[str, Verification], reports: list[AnalysisReport], cases: list[Case],
            failures: dict[str, str], cases_missing: list[str], judgement: Judgement,
            evidence: dict[str, Evidence], judge_tokens: int, memory_error: str | None) -> dict:
    tokens = {r.agent: r.tokens_used for r in reports}
    tokens |= {f"{c.side.value}-agent": c.tokens_used for c in cases}
    tokens["judge-agent"] = judge_tokens
    tokens["total"] = sum(tokens.values())
    return {
        "request_id": req.request_id,
        "brief": brief.model_dump(mode="json"),
        "risk": risk.model_dump(mode="json"),
        "verification": verification.model_dump(mode="json"),
        "upstream_checks": {k: {"checked": v.checked, "verified": v.verified,
                                "rejected": [c.model_dump() for c in v.rejected]}
                            for k, v in checks.items()},
        "reports": [r.model_dump(mode="json") for r in reports],
        "cases": [c.model_dump(mode="json") for c in cases],
        "failures": failures,
        "cases_missing": cases_missing,
        "prior_views": [p.model_dump(mode="json") for p in judgement.prior_views],
        "lean": {"stance": judgement.lean, "reason": judgement.lean_reason,
                 "override_reason": judgement.override_reason},
        "models": {**{f"{c.side.value}-agent": c.model for c in cases},
                   "judge-agent": judgement.model},
        "memory_error": memory_error,
        "evidence": {k: v.model_dump(mode="json") for k, v in evidence.items()},
        "tokens": tokens,
    }
