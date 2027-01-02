# Connect an AI model

This guide shows how to let an AI model pick the next step of a job. The model picks one step from
those your code allows at that moment. The Temporal workflow runs the step. The workflow also handles
a lost reply, the undo, the final check, and the hand-off to a person, and the model has no say in
any of that. It can say that the job is finished only after the final check has passed.

There are three ways to connect one. The default is **Jev through OpenRouter**. Jev is a model from
TypeSafe that picks one answer from a list and says how sure it is.

| Way | Key it needs | What the model does |
| --- | --- | --- |
| [Jev through OpenRouter](#default-jev-through-openrouter) | `OPENROUTER_API_KEY` | Picks one of the complete next steps that your app lists |
| [Jev directly from TypeSafe](#alternative-jev-direct-from-typesafe) | `TYPESAFE_API_KEY` | The same |
| [Another model, through Pydantic AI and OpenRouter](#pydantic-ai-planner-with-openrouter) | `OPENROUTER_API_KEY` | Picks a step and fills in its inputs itself |

**A job has to prove that it worked.** If no step is marked `proof_for_success`, the job can't end as
`succeeded_verified`, and its finished steps are undone. If you really can't check the result, set
`require_terminal_proof=False` on `SagaWorkflowInput`. The `started` event in the trace then says
`terminal_proof_required: false`, so anyone can see that choice. `saga.yaml` has a field with the same
name, but in 0.2.0 it changes nothing by itself: pass the value on yourself.

**One failed call to the model ends the job in 0.2.0.** So does a crash or a deploy while the model is
choosing. The model is not asked again, and the finished steps are undone.
[When something goes wrong](integration.md#when-something-goes-wrong) lists every case.

```mermaid
flowchart TD
    O["The goal, what earlier steps sent and got back,<br/>and the steps allowed now"] --> M["The model picks one step"]
    M --> W["The Temporal workflow checks the pick<br/>and runs the step"]
    W -->|"next turn"| O
    W --> R["Done and checked, or undone"]
```

So there are two things to test, and they are tested separately. One is whether the model picks the
right step with the right inputs. The other is whether the steps and their undos are carried out
correctly. A good pick says nothing about whether a payment or a refund really went through.

## Where Jev fits

Three pieces, three jobs:

- **The saga** is the job itself: a list of steps, where every step that changes something has an
  undo step. A checkout is reserve stock, then charge the card, then create the order. The undo
  steps are cancel the order, refund the card, release the stock.
- **Temporal** is the record keeper. Every step and its result is written to its history, so a crash
  doesn't lose track of what was done or what has to be undone.
- **Jev** is the decision engine. On each turn your app builds a short list of complete, allowed
  next steps (for example "charge the card for order 123"), and Jev picks one of them and says how
  sure it is. It cannot invent a step or change its arguments. It sees the goal, what earlier steps
  sent and got back, and your list. It does not get the advice in `saga.yaml`, so write what it should
  know into the `criteria` of each choice.

Jev does not decide how to undo. If the job cannot be proven done, the workflow undoes the finished
steps newest-first on its own, and waits for a person only when an undo cannot be confirmed.

Jev runs inside the `agentic_saga.decide` Temporal Activity, never inside the workflow code.
Temporal records the Activity's answer in history. When the workflow replays after a crash or a
deploy, it reads that recorded answer instead of calling Jev again, so replay stays deterministic
even though a model made the choice.

## Default: Jev through OpenRouter

Install the extra and set one key:

```bash
uv sync --extra jev-openrouter --group dev
cp .env.example .env
# Add your OPENROUTER_API_KEY to the ignored .env file, then export it in your shell.
```

This builds the Jev driver for the ecommerce example's checkout and hands it to the Temporal
Activities. Run it from the repository root. Building the driver makes no network call; Jev is only
called when a Temporal Worker runs the `agentic_saga.decide` Activity.

```python
from pathlib import Path

from agentic_saga.agents import (
    OpenRouterDecisionsSettings,
    ProposalCandidate,
    ToolCallIntent,
    build_openrouter_decisions_driver,
)
from agentic_saga.contracts.runtime import ExecutionBudget
from agentic_saga.manifest import load_saga_context
from agentic_saga.temporal import TemporalActivities
from examples.ecommerce.domain import ScenarioName
from examples.ecommerce.provider import EcommerceProvider, build_registry

registry = build_registry(EcommerceProvider(ScenarioName.HAPPY_PATH))
context = load_saga_context(
    Path("examples/ecommerce/saga.yaml"),
    registry=registry,
    invariant_checks=("no_external_effects", "obligations_reversed", "order_verified"),
)


async def candidates(observation, eligible_descriptors):
    """Build every complete next step Jev may pick. Jev picks one; it never writes arguments."""
    eligible = {descriptor.name for descriptor in eligible_descriptors}
    if "verify_order" not in eligible:
        return ()
    return (
        ProposalCandidate(
            candidate_id="choice_00000001",
            criteria="Verify the authoritative final order state.",
            minimum_confidence=0.9,
            proposal=ToolCallIntent(
                tool_name="verify_order",
                arguments={"order_id": "order_demo_001"},
                rationale="Fresh success proof is required.",
            ),
        ),
    )


# Reads OPENROUTER_API_KEY. Pinned to typesafe/jev-1.13; zero data retention is required.
driver = build_openrouter_decisions_driver(
    context, candidates, OpenRouterDecisionsSettings.from_environment()
)
activities = TemporalActivities(
    driver,
    registry,
    ExecutionBudget(turn_limit=6, tool_call_limit=4, elapsed_ms_limit=180_000, token_limit=6_000),
)
# Pass `activities` to agentic_saga.temporal.build_worker(...) to serve the workflow.
```

The route pins `typesafe/jev-1.13`, accepts only the response model `typesafe/jev-1.13-20260917`,
and calls only `https://openrouter.ai/api/alpha/decisions`; it never falls back to chat
completions. Every request asks OpenRouter for zero data retention and no data collection.

## Alternative: Jev direct from TypeSafe

Use this when you have a TypeSafe account and want no OpenRouter hop. Swap the builder and the key;
the candidate function stays the same.

```bash
uv sync --extra jev --group dev
export TYPESAFE_API_KEY=...   # your own key
```

```python
from agentic_saga.agents import JevSettings, build_jev_driver

driver = build_jev_driver(context, candidates, JevSettings.from_environment())
```

The direct route pins `jev-1.13.0` on `https://api.typesafe.ai` (override the version with
`TYPESAFE_DEFAULT_MODEL`; moving aliases such as `jev-latest` are rejected).

## What both Jev routes guarantee

Both routes reject unknown or duplicate choices, malformed probabilities, non-finite confidence,
low-confidence selections, private payloads, and stale proposals. A single legal candidate is
selected locally without a paid request. Neither route retries a failed request, and in 0.2.0 the
workflow doesn't either. Both classify provider failures the same way (429 is rate limited, other
4xx is rejected, 5xx is a server error, timeouts are transport failures).

Install only the chosen transport and run its offline tests:

```bash
uv sync --extra jev-openrouter --group dev
# or
uv sync --extra jev --group dev

uv run pytest tests/unit/agents/test_choice.py tests/unit/agents/test_jev.py \
  tests/unit/agents/test_openrouter_decisions.py -q
```

## Install and prove it offline

```bash
uv sync --extra agent --group dev
uv run pytest tests/unit/agents tests/unit/temporal tests/integration/temporal -q
uv run python -m examples.ecommerce.eval
```

The last command strictly validates all 24 transaction fixtures and makes no model or network call.
The Pydantic AI/OpenRouter dependencies are optional; importing core Agentic Saga does not load
them.

## Pydantic AI planner with OpenRouter

Use this when you want a model to fill in tool arguments itself instead of choosing from a list
your app builds. It shares the same `OPENROUTER_API_KEY`.

```python
from agentic_saga.agents import OpenRouterSettings, build_openrouter_driver

settings = OpenRouterSettings.from_environment()
driver = build_openrouter_driver(context, settings)
proposal = await driver.next_action(observation, eligible_descriptors)
```

`context` is the validated, public `SagaContext`. `observation` is the bounded view produced by the
Temporal decision Activity. `eligible_descriptors` contains only capabilities whose prerequisites
and call budgets currently pass.

The native provider-visible surface is:

- each currently eligible business tool;
- `finish_saga(target_status="succeeded_verified", rationale=...)` only when fresh terminal proof
  exists.

There is no native `begin_compensation` or `escalate_to_human` tool. If the final check fails, the
workflow undoes the finished steps by itself. If a step's result is unknown, the workflow settles
that before the model chooses again. An undo that can't be confirmed stops the workflow at
`HUMAN_REQUIRED`, and a validated Workflow Update resumes it once a verification Activity accepts the
person's authorization. A forward step whose result stays unknown also ends at `HUMAN_REQUIRED`, but
in 0.2.0 that job is closed and can't be resumed.

Pydantic AI receives deferred schemas, never registered Python business callables. A native
`charge_payment(...)` response therefore cannot charge anything. The adapter accepts exactly one
deferred call, supplies host-owned proposal identity and current sequence, and returns a typed
proposal to Temporal for deterministic revalidation.

The adapter constructs a bare Pydantic AI `Agent` with no built-in tools, filesystem, subagents,
planning, or memory; the only capability is a required tool call. Temperature is zero. If the model's
answer doesn't fit the schema, it may correct it once, so there are at most two provider requests per
agent turn. A request that fails is not retried, and in 0.2.0 that ends the job.

The default model is pinned to `openai/gpt-oss-120b`. A moving OpenRouter route such as
`openrouter/auto`, `openrouter/free`, or a `latest` alias is rejected.

## Opt-in live model evaluation

The live evaluator calls the real Pydantic AI/OpenRouter native-tool path with the same bounded
observation shape used by the Temporal decision Activity. It does not run business Activities and
does not claim transaction correctness.

```bash
cp .env.example .env
chmod 600 .env
# Add your OPENROUTER_API_KEY to the ignored .env file.

RUN_LIVE_MODEL_EVALS=1 uv run python -m examples.ecommerce.eval \
  --live --suite smoke --samples 1 --output .artifacts/eval
```

The smoke suite makes one bounded decision request. `release` runs the three canonical corpus
checkpoints where a model has a legal decision. `extended` runs all 18 model-relevant checkpoints;
the six workflow-owned escalation fixtures are intentionally excluded.

The report records the configured model/provider, selected native tool, correctness, latency, and
token/cost data when the public adapter exposes it. The current adapter does not expose provider
usage, so those fields remain `null` and the CLI says `usage=unavailable`. Provider failures are
reported separately and never improve or reduce model-quality denominators. Artifacts contain no
credentials or expected arguments.

Live evaluation requires both `RUN_LIVE_MODEL_EVALS=1` and `OPENROUTER_API_KEY`. Ordinary tests do
not load `.env` and do not make network calls.

## Safety boundary

The agent may:

- select one advertised business tool and provide schema-valid public arguments;
- propose `succeeded_verified` only when the workflow advertises verified finish.

The Temporal workflow alone may:

- accept or reject stale and ineligible proposals;
- assign stable provider idempotency identity;
- run each step, and send a failed one once more;
- reconcile an unknown effect before continuing;
- record compensation obligations and unwind them in reverse order;
- enter `HUMAN_REQUIRED` and verify an authorization-bound resolution;
- assign final workflow status.

## Honest limits

- Model evaluation demonstrates decision behavior on a fixed public corpus, not universal model
  reliability.
- Temporal provides durable execution, not external exactly-once semantics. Providers still need
  durable idempotency and authoritative reconciliation.
- Compensation is a business action, not database rollback. It can fail and require a verified
  operator decision.
- What 0.2.0 does in each failure case is in
  [When something goes wrong](integration.md#when-something-goes-wrong).
- Model/provider identity is configured identity unless the provider response exposes a separately
  authenticated returned identity.
