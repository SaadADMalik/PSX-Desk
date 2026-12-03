# ADR 0013: LangGraph orchestrates the agents inside a research run

**Status:** accepted. Narrows ADR 0001 (the brief workflow no longer hand-writes its
control flow) and builds on ADR 0008 (the durable engine stays).

## Context
The brief workflow was one async function: `asyncio.gather` for the parallel
specialists and debaters, a `while` loop for the judge ⇄ verifier rewrite, and
exceptions for "park" and "give up". It worked, and every step was checkpointed by our
engine (leases, fencing tokens, `workflow_steps`). But the shape of the workflow lived
only in code order: nothing could draw it, inspect it, or check it in a test.

LangGraph gives an explicit graph (nodes, parallel branches, joins, conditional edges),
state with reducers for branches that write at the same time, streaming, and a
checkpointer. As a library it runs a graph inside one process: it has no queue, no
notion of several workers sharing runs, and no leases.

## Decision
Two layers, each doing what it is good at:

| Layer | Decides | Who |
|---|---|---|
| Run orchestration | which worker owns a run, crash recovery, backoff, max attempts, failing for good | our engine (`engine.py`, `store.py`): unchanged |
| Agent workflow orchestration | the steps inside one run, what runs in parallel, where they join, where a decision routes | a LangGraph `StateGraph` (`workflow.py`) |

The graph is compiled **without** a LangGraph checkpointer. Each node does its work
through the engine's `ctx.step(...)`, which checkpoints the result in `workflow_steps`
with the run's fencing token. After a crash the next worker re-runs the graph from
START; every node whose step already succeeded returns its stored result at once.

Why not LangGraph's Postgres checkpointer: it writes checkpoints without knowing about
leases. A worker that stalled past its lease (GC pause, frozen container) could still
write after another worker took the run over. Our step store refuses that write in the
same statement (fencing). Keeping one source of durable truth also keeps the progress
API (`/v1/runs/<id>` steps) and every crash drill unchanged.

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	technical_analysis(technical_analysis)
	fundamental_analysis(fundamental_analysis)
	news_analysis(news_analysis)
	verify_reports(verify_reports)
	bull_case(bull_case)
	bear_case(bear_case)
	verify_cases(verify_cases)
	judgement(judgement)
	verification(verification)
	announcements(announcements)
	risk_gate(risk_gate)
	remember(remember)
	proposal(proposal)
	park(park)
	give_up(give_up)
	__end__([<p>__end__</p>]):::last
	__start__ --> fundamental_analysis;
	__start__ --> news_analysis;
	__start__ --> technical_analysis;
	announcements --> risk_gate;
	bear_case --> verify_cases;
	bull_case --> verify_cases;
	fundamental_analysis --> verify_reports;
	judgement --> verification;
	news_analysis --> verify_reports;
	remember --> proposal;
	risk_gate --> remember;
	technical_analysis --> verify_reports;
	verification -.-> announcements;
	verification -.-> give_up;
	verification -.-> judgement;
	verify_cases -.-> judgement;
	verify_cases -.-> park;
	verify_reports -.-> bear_case;
	verify_reports -.-> bull_case;
	verify_reports -.-> park;
	give_up --> __end__;
	park --> __end__;
	proposal --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```

Solid edges always run; dotted edges are decisions: the debate fans out only if some
analysis survived verification, a rejected brief goes back to the judge (up to 3
drafts), and "park" / "give_up" hand the run back to the engine.

## Consequences
- The workflow's shape is data: `GRAPH.get_graph()` is asserted in a test, drawn above,
  and can be rendered by LangGraph Studio.
- Parallel writes are explicit (reducers on `reports`, `raw_cases`, `checks`) instead of
  positional `gather` results; join nodes sort by a fixed order, so output is stable.
- Optional steps (a specialist down, memory down) are still the engine's `optional=True`:
  a LangGraph node that raises fails its whole step, so nodes record the failure and
  return normally. Node-level `RetryPolicy` is not used for the same reason: retries
  stay inside the step, as before.
- New dependency (`langgraph`); the advisor's chat loop is still `agentkit` (ADR 0001):
  it talks to our gateway, not to a LangChain chat model.
- **What would change our mind:** moving to LangGraph Platform (its own run queue and
  workers) would let the engine go, at the cost of a separate deployment and losing the
  fencing guarantees we can test today.
