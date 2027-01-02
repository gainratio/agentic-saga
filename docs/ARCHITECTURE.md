# Architecture

In short: an agent (an AI model or plain code) suggests one allowed step at a time. A Temporal
Workflow, which is code whose progress Temporal writes down, checks the suggestion and runs the
step. The Workflow also decides everything that should not be left to a model: when to send a step
again, what to undo and in which order, the limits on a job, whether the job really finished, and
when to stop and wait for a person.

The Workflow itself never talks to the outside world. Asking the model, charging a card, or looking up
a payment is done by an **Activity**: a function that the Workflow starts, and whose result Temporal
writes down.

This page is for developers who want the details. For the exact rules see the
[Temporal safety contract](temporal-safety-contract.md). For running it see
[operations](operations.md). If you have not seen the demo yet, start with the
[README](../README.md).

**[The interactive architecture map](architecture/index.html)** is a web page, so open it from a
clone: `open docs/architecture/index.html` on a Mac, or `xdg-open` on Linux. It is generated from
[`architecture/runtime.architecture.json`](architecture/runtime.architecture.json) with Archify.

## The flow

```mermaid
flowchart LR
    A["Agent proposes one<br/>allowed step"] --> B["Fixed rules check it<br/>(Temporal Workflow)"]
    B --> C["Step runs against<br/>the outside service"]
    C --> D["Proven done, or undone<br/>newest-first"]
    B -.->|"not allowed:<br/>ask again"| A

    classDef purple fill:#f0e8f8,stroke:#9a7ab8,color:#171717
    classDef blue fill:#e8f4f8,stroke:#7aa7b8,color:#171717
    classDef orange fill:#f8f0e8,stroke:#b8987a,color:#171717
    classDef green fill:#e8f8e8,stroke:#7ab87a,color:#171717
    class A purple
    class B blue
    class C orange
    class D green
```

Your application registers its steps as typed tools, and pairs each step that changes something
with the step that undoes it. On every turn the agent sees the goal, what earlier steps sent and got
back, and only the tools that are allowed right now, and proposes one. The Workflow checks that
proposal, runs it, and records the result. If a step fails or its reply is lost, the Workflow asks the
provider what happened, and sends the request again only if it did not happen. An agent that doesn't
answer, or picks a step that isn't allowed, is asked again.

When the job can't be proven complete, the Workflow undoes every confirmed step in reverse order. If
nobody can tell whether a step happened, or an undo doesn't get done, it waits for an authorized
person.
[When something goes wrong](integration.md#when-something-goes-wrong) says what happens when a step,
an undo, a worker, or the AI fails, and what the library can't do yet.

## What is a Saga?

Suppose checkout must reserve stock, charge a card, and schedule fulfillment. Those systems cannot
share one database transaction. A Saga treats each successful step as a fact and pairs it with an
undo action (a "compensation"):

| Forward action | Compensation if a later step fails |
| --- | --- |
| Reserve inventory | Release inventory |
| Charge payment | Refund payment |
| Schedule fulfillment | Cancel fulfillment |

If fulfillment fails after the first two actions succeeded, the Saga undoes them, last one first.

## Why let an agent choose the steps?

If you write out every route by hand, the code grows a new branch for each supplier, each late fact,
and each exception. An agent can look at what has happened so far and pick the best step that is
allowed right now.

The agent only picks. It never gets a function it can call freely. On each turn it sees a short list
of allowed steps, and the Workflow checks its pick against fixed rules before anything runs.

```mermaid
flowchart TD
    G["The goal, what happened so far,<br/>and the steps allowed now"] --> D["The agent picks one step"]
    D --> W["The Workflow<br/>checks the pick"]
    W -->|"allowed"| A["The step runs"]
    W -->|"not allowed"| R["Ask again. Still no good pick?<br/>Undo the finished steps"]
    A --> O["Write down the result,<br/>or ask the service<br/>what happened"]
    O --> P["Next step, done and<br/>checked, or undo"]
```

So the model only has to pick a step and fill in its inputs. Everything that must always be right,
such as the order of the undo, is ordinary code that you can test.

## When to use something else

| If you have | Use |
| --- | --- |
| Changes that all go to one database | A database transaction |
| Steps that are always the same, in the same order, with no free-form request to read | Temporal on its own |
| An agent that only reads or drafts, so nothing needs undoing | An agent framework calling tools directly |
| A few routes you can write out by hand | Plain `if`/`else` code |
| A free-form request that turns into changes in several systems, which must be undone if one fails | Agentic Saga |

## The ecommerce example

The example is one application of the generic library, not a workflow baked into Agentic Saga.

```mermaid
flowchart LR
    R["reserve inventory"] --> C["charge payment"] --> S["schedule fulfillment"] --> V["verify order"]
    V -->|"verified success"| OK["SUCCEEDED_VERIFIED"]
    V -->|"proof fails"| U["cancel -> refund -> release"] --> COMP["COMPENSATED_VERIFIED"]
```

The agent chooses among forward tools. It never chooses the undo order. The Workflow takes that
order from the confirmed steps and their registered undo steps. A person steps in only when an undo
can't be confirmed. Before the Workflow accepts their answer, your application's verification
Activity checks who they are.

The executable behavior includes four scenarios:

- verified happy path;
- fulfillment rejection with automatic `cancel -> refund -> release`;
- lost payment response, where the customer is still charged only once; and
- unresolved refund compensation that pauses for a verified human resolution.

Run all four through Temporal's isolated time-skipping test server:

```bash
uv run pytest -q -m temporal --force-enable-socket tests/bdd/steps/test_ecommerce_saga.py
```

## Building blocks

Agentic Saga deliberately does not reimplement a durable workflow engine.

| Component | Responsibility |
| --- | --- |
| Temporal | Durable history, crash recovery, Activity retries, timers, Queries, and Updates |
| Agentic Saga Workflow | Eligibility, prerequisites, limits on turns and calls, proof checks, reverse compensation, waiting for a person |
| Pydantic AI | OpenRouter-backed native tool choice from bounded public context |
| Jev adapter | Optional probability-bearing choice among application-built candidates |
| Your integrations | Typed provider calls, idempotency, authorization, reconciliation, outcome records |
| Flight Recorder | Redacted, read-only explanation of the recorded execution |

The library stays focused on the boundary between a model's choice and deterministic transaction
safety.

## Source map

| Path | Responsibility |
| --- | --- |
| `src/agentic_saga/triage.py` | Reads a free-form message before any job starts, and declines it if the job doesn't apply: `start_concern_saga`, `ClassifiedConcernTriage`, and `build_pydantic_ai_concern_classifier` for using an AI model |
| `src/agentic_saga/temporal/` | Workflow, Activities, typed client/Worker helpers, journal, trace projection |
| `src/agentic_saga/contracts/` | Strict serializable values and public payload limits |
| `src/agentic_saga/agents/` | Pydantic AI, Jev, and OpenRouter decision adapters |
| `src/agentic_saga/manifest.py` | Bounded domain-neutral context manifests (`saga.yaml`) |
| `src/agentic_saga/cli/`, `src/agentic_saga/demo/` | The `agentic-saga demo` command and its local recorder server |
| `examples/quickstart/` | `trip.py`, the smallest complete program |
| `examples/order_concern/` | The customer-support example that `uv run poe demo` runs |
| `examples/ecommerce/` | Realistic provider, Worker, scenarios, and evaluation |
| `web/flight-recorder/` | Accessible animated trace explorer |

## Minimal integration shape

An application supplies a typed `ToolRegistry`, an `AgentDriver`, a bounded `ExecutionBudget`, and
an authenticated human-resolution Activity. Agentic Saga supplies the Temporal Activities,
Workflow, client helpers, and Worker assembly.

```python
activities = TemporalActivities(agent, registry, budget)
worker = build_worker(
    client,
    task_queue="orders",
    activities=activities,
    human_resolution_activity=verify_operator_resolution,
)

handle = await start_saga(client, workflow_input, task_queue="orders")
result = await handle.result()
```

See [`examples/ecommerce`](../examples/ecommerce) for complete tool definitions, provider-side
idempotency, reconciliation, a Worker, and all four outcomes.

## Describe the job in `saga.yaml`

`saga.yaml` describes the job for an AI model: the goal, the names of the steps it may use, advice on
staying safe, and how many turns to plan for. Your application still registers the real steps in
Python. A model connected through Pydantic AI gets the whole file. Jev gets the goal you set on the
job and the choices your app lists, and never sees the advice in this file.

```yaml
schema_version: "1.0"
name: ecommerce-checkout
version: "1.0"
objective: Complete an order safely or compensate every confirmed effect.
instructions:
  - Choose one eligible forward tool from fresh public evidence.
success_criteria:
  - Authoritative proof confirms the completed order.
autonomy:
  mode: guarded
  instructions:
    - Never guess when a provider outcome is unknown.
budgets:
  turn_limit: 8
  tool_call_limit: 6
  elapsed_ms_limit: 60000
  token_limit: 4000
tools:
  catalog_sha256: "<digest of the registered descriptors>"
  allowed:
    - reserve_inventory
    - charge_payment
    - schedule_fulfillment
    - verify_order
checks: # declared labels for agent context; not evaluated by the runtime
  policy: []
  success: [order_verified]
  compensation: [effects_compensated]
  clean_abort: [no_external_effects]
escalation:
  conditions:
    - Compensation remains unresolved after safe retries and reconciliation.
  instructions:
    - Present redacted evidence to an authorized operator.
```

Compensation tools are registered with their forward effects; they are not offered to the agent as
forward choices. The Workflow invokes them when recovery is required. The same manifest shape can
describe ticket booking, travel reservations, provisioning, or any other Saga.

`checks` names are compared with the names you register, and that is all: nothing runs them. The
enforced checks live on each `WorkflowTool`
(`proof_for_success`, `required_for_success`, `prerequisites`, `max_calls`), on `SagaWorkflowInput`
(`max_agent_turns`, `max_tool_calls`), and in the Workflow (proof freshness and the finish check).

Read [the context-manifest guide](context-manifest.md).

## Decision adapters

**Deterministic driver.** Start here. The included deterministic driver exercises the real
Temporal Workflow and is the fastest way to prove provider semantics, compensation, and recovery
without an LLM.

**Pydantic AI through OpenRouter.** Pydantic AI supplies the model/tool loop as a bare `Agent` with
no built-in tools. Agentic Saga advertises only current native proposal tools as deferred schemas,
sets temperature to zero, and allows one bounded decision per Workflow turn. A Saga decision is a
single tool choice, not an autonomous multi-step run.

```bash
uv sync --extra agent --group dev
cp .env.example .env
# Add OPENROUTER_API_KEY to .env, then explicitly opt in to a live evaluation.
```

Ordinary tests and release checks never make a paid model call. Read
[Connect an AI model](agent-adapter.md) for the opt-in command and data boundary.

**Jev.** Use Jev when the application can build a closed set of valid candidates and wants a
compact decision engine to rank them. The adapter preserves the returned probabilities and
confidence; Jev cannot invent arguments or execute an effect.

```bash
uv sync --extra jev --group dev             # TypeSafe API
uv sync --extra jev-openrouter --group dev  # OpenRouter Decisions API
```

## Configuration

Settings are read by your application, never implicitly by the library. The template
[`.env.example`](../.env.example) contains no secret; copy it to `.env` (ignored by Git) and keep it
local.

| Name | Default | What it changes |
| --- | --- | --- |
| `OPENROUTER_API_KEY` | empty | Key for the optional Pydantic AI agent and OpenRouter Decisions |
| `TYPESAFE_API_KEY` | empty | Key for the direct TypeSafe AI Jev route |
| `RUN_LIVE_MODEL_EVALS` | `0` | Explicit consent for paid live-model evaluations |
| `TEMPORAL_ADDRESS` | `localhost:7233` | Local Temporal development endpoint |
| `TEMPORAL_NAMESPACE` | `default` | Local Temporal namespace |

For Temporal Cloud, use `TemporalCloudConfig` with `connect_cloud_client`; its API key is a masked
`SecretStr`. Never send a key through Temporal payloads.

Two limits hold for the whole job: `max_agent_turns` and `max_tool_calls` on `SagaWorkflowInput`. They
can't be higher than those in the worker's `ExecutionBudget`, which usually come from `saga.yaml`. The
time and token numbers in there are shown to the agent, and the built-in AI drivers use them to cap
each request. Nothing adds them up over a whole job.

Two more settings on `SagaWorkflowInput` say how long to wait: `call_timeout_seconds` (60) for one call
to the agent or a tool, and `patience_seconds` (600) for asking again.

## Data: what stays local and what leaves

Both examples run entirely on your machine against simulated services and a local test server. They
need no account or API key. In real use, every step's inputs and results are written to the Temporal
server you connect to (your own, or Temporal Cloud).

An AI model is optional. If you connect one, it is sent the goal, what went in and out of the earlier
steps (up to the last 20 recorded events), and the list of allowed steps, using your key. That goes
to OpenRouter (a paid AI-model service), or to TypeSafe AI if you call Jev directly. If you also have
a model read the customer's message before the job starts (`build_pydantic_ai_concern_classifier`),
the model you chose is sent that message too.

## Security model

- **Checked:** every agent proposal is re-checked by the Workflow against the currently allowed
  tools, prerequisites, per-tool call limits, and the job's limits on turns and calls. Success
  requires fresh proof from an authoritative read for every step marked `proof_for_success`; an
  effect with no proof read is trusted on its own successful call. A job with no step marked that way
  can't succeed: its finished steps are undone, unless you set `require_terminal_proof=False`. A human
  decision is accepted only after your application's verification Activity authenticates its opaque
  authorization reference and it matches the current event and operation.
- **Refuses rather than warns:** a proposal outside the allowed set never runs, and the agent is asked
  again; failed proof undoes the finished steps; a step or an undo whose result stays unknown waits at
  `HUMAN_REQUIRED` instead of guessing; stale and unauthorized human Updates are rejected.
- **Not protected:** hostile Python installed in the Worker, outside services that cannot recognize
  a repeated request, private data placed in Temporal history without an encryption codec, and
  your organization's authorization policy. Traces and outcome records are hash-checked but
  unsigned: anyone who can edit a trace file can rewrite it into another valid trace.
- **Verify a release:** v0.1.0 and v0.2.0 are tagged on GitHub as source only, with no built
  package attached, and nothing is on PyPI. From a clean checkout of an exact commit,
  `uv run poe artifacts` and `uv run poe release-candidate` build one wheel and one source archive,
  check their SHA-256 digests in `SHA256SUMS`, and install and test them; see
  [PROVENANCE.md](../PROVENANCE.md).

### What the library guarantees, and what it cannot

- Workflow decisions, prerequisites, limits, compensation order, and terminal proof are
  deterministic and replayable.
- A request that changes something is sent again only after the provider was asked. Every effect
  integration must use the stable operation identity for provider idempotency or fencing and implement
  authoritative reconciliation.
- A lost reply does not count as success or failure. [The flow](#the-flow) says what happens then.
- `SUCCEEDED_VERIFIED` requires fresh proof. Failed proof starts compensation.
- A step or an undo whose result stays unknown waits at `HUMAN_REQUIRED`; it never guesses.
- A human Update is accepted only after an application-owned verification Activity authenticates
  its opaque authorization reference.

The library cannot create atomic commits across external services, make a non-idempotent provider
safe, contain hostile installed Python, or decide your organization's authorization policy. What
it can't do yet is in [When something goes wrong](integration.md#when-something-goes-wrong).

Workflow inputs and history must be public/redacted under the default converter. Applications that
need private production payloads must configure a Temporal payload encryption codec backed by
their key-management system and enforce namespace access controls. Never place credentials in
`saga.yaml`, Workflow inputs, trace files, or outcome records.

Read the [Temporal safety contract](temporal-safety-contract.md),
[operations guide](operations.md), and [security policy](../SECURITY.md) before connecting real
providers.

## What the tests prove, and what they do not

| Claim | Backed by |
| --- | --- |
| A failed checkout is undone newest-first, each step once | `tests/bdd/features/ecommerce_saga.feature` scenario "A fulfillment rejection reverses completed work" |
| A lost payment response does not charge twice | `tests/integration/temporal/test_lost_answers.py`, with a service that takes every request for a new one |
| Neither does a worker that is killed in the middle of a step | Same file, which kills a real worker process |
| While nobody knows what became of a step or an undo, nothing else is done, and the job stays open | Same file, for a service that can't look anything up, is away, or contradicts itself |
| An uncertain refund pauses for an authorized person; stale and unauthorized decisions are rejected | The feature file from above, "An uncertain refund pauses for an authorized person" |
| A crash or a deploy while the AI is choosing doesn't undo a paid order | `tests/integration/temporal/test_hiccups.py`, which kills a real worker process |
| A job started on 0.2.0 carries on | `tests/integration/temporal/test_stored_histories.py`, which replays eight jobs recorded with 0.2.0 |
| Workflow logic is deterministic and covered | `uv run poe gate`: strict typing, Xenon grade A complexity, and at least 90% branch coverage on the core |
| The packaged wheel works from a clean commit | `uv run poe release-candidate`; see [PROVENANCE.md](../PROVENANCE.md) |

**Not proven:** that any real payment, stock, or delivery provider is idempotent (the ecommerce
provider is a simulation, not a production commerce integration); the quality of any live model's
choices (model-quality evidence is not release-correctness evidence, and ordinary tests make no model
call); and behavior on a production Temporal Service (tests use the time-skipping test server).

## Limitations and roadmap

**Shipped in v0.2.0:** the Temporal Workflow and Activities, reverse compensation, lost-response
reconciliation, verified human recovery, the deterministic, Pydantic AI, and Jev decision adapters,
`saga.yaml` manifests, the Flight Recorder, the customer-support example that reads a message
first, and the four-scenario ecommerce example. See [CHANGELOG.md](../CHANGELOG.md).

**Planned (not shipped):** a PyPI package, which requires a fresh exact-commit check and an
explicit publish decision (see [PROVENANCE.md](../PROVENANCE.md)).
`TerminalRequirement`, `HumanDecision`, `AuthorizedToolCall`, and
`ToolDescriptor.policy_constraints` are reserved and not enforced. Signed traces are not
implemented. Known operational limits are listed in the
[operations guide](operations.md#known-limits).

Temporal's [deployment guide](https://docs.temporal.io/production-deployment) covers what an
operated Temporal Service needs; this library does not replace that.

## All the docs

- **Watch it:** [a short recording on our website](https://open-source.gainratio.com/agentic-saga/)
- **Use it:** [in your own app](integration.md), [connect an AI model](agent-adapter.md),
  [describe the job to a model in `saga.yaml`](context-manifest.md)
- **Run it:** [for real use](operations.md), [the page that shows each step](flight-recorder.md)
- **Understand it:** [the map](architecture/index.html) and
  [the file it is made from](architecture/runtime.architecture.json),
  [the exact rules](temporal-safety-contract.md),
  [why it is built on Temporal](adr/0001-temporal-runtime.md)
- **Examples:** [book a trip, the smallest one](../examples/quickstart/trip.py),
  [a missing order](../examples/order_concern/README.md), [a checkout](../examples/ecommerce/README.md),
  [a `saga.yaml` for booking tickets](../examples/ticket-booking/saga.yaml)
- **Work on it:** [getting started](GETTING_STARTED.md), [contributing](../CONTRIBUTING.md),
  [code of conduct](../CODE_OF_CONDUCT.md), [what changed in each version](../CHANGELOG.md),
  [how a release is checked](../PROVENANCE.md)
- **Security and license:** [security](../SECURITY.md), [MIT license](../LICENSE),
  [third-party notices](../THIRD_PARTY_NOTICES.md), [how to cite it](../CITATION.cff)
