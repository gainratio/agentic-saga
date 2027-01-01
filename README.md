# Agentic Saga

A Python library for AI agents that do multi-step jobs: if a step fails, the finished steps are undone for you.

**Try it:** `git clone https://github.com/gainratio/agentic-saga && cd agentic-saga && uv run poe demo` opens a live run in your browser. No API key.

Imagine an AI agent that handles support for an online shop. A customer writes: *"I paid $79 four
days ago for `order_8841` and still haven't received it — please rush a replacement or refund
me."* The agent sets a replacement item aside, gives the customer a $15 credit, and books an
express courier. Then the depot reports that the original parcel was just loaded onto a delivery
truck. The replacement is no longer needed, so the courier has to be cancelled, the credit taken
back, and the item returned to stock. Miss one of those and the shop ships twice or loses money.

An AI model is good at reading the customer's message. You don't want it working out how to
reverse a payment, or guessing whether a request went through when the reply got lost. So Agentic
Saga splits the work:

1. **The AI reads the message.** If it isn't about an order, the customer gets a polite reply and
   nothing else happens.
2. **The AI suggests the next step.** It can only pick from the steps your code allows at that
   moment.
3. **Fixed rules run the job.** Ordinary code checks each suggestion against your limits and then
   runs it. If a reply gets lost, it asks the other service what happened before trying again. If
   the final check fails, it undoes the finished steps, last one first. If it can't confirm that
   an undo worked, it stops and waits for a person.
4. **Your functions do the work.** You write each step as a Python function and name the function
   that undoes it.

[Temporal](https://temporal.io), an open-source workflow engine, saves the progress of each job,
so a crash or restart doesn't lose track of what was done. Undoing the finished steps of a job
that spans several services is called the saga pattern, which is where the name comes from.

**Technical docs:** [Architecture](docs/ARCHITECTURE.md) · [Use it in your app](docs/integration.md) · [Getting started for developers](docs/GETTING_STARTED.md) · [Agent adapters](docs/agent-adapter.md) · [Safety rules](docs/temporal-safety-contract.md) · [Operations](docs/operations.md)

![The live Flight Recorder page: "I paid $79 and never got my order — can an AI fix it safely?" Hold a replacement item, add a $15 courtesy credit, and book an express courier turn Done; the depot check finds the original parcel on a truck; the express courier is cancelled, the $15 credit removed, and the replacement item put back](docs/assets/live-demo.gif)

**[Watch the 1080p walkthrough](https://open-source.gainratio.com/agentic-saga/)** · **[30-second Safe Local Agents overview](https://open-source.gainratio.com/safe-local-agents/)**

## Try it

You need [uv](https://docs.astral.sh/uv/), git, and an internet connection for the first run. uv
installs a matching Python and the dependencies if you don't have them. Nothing else to install, and
no account or API key.

```bash
git clone https://github.com/gainratio/agentic-saga.git
cd agentic-saga
uv run poe demo
```

The command starts a throwaway Temporal server on your machine, runs the order story from above, and
opens the page shown in the recording. The first run also downloads Python, the dependencies, and
Temporal, which takes under a minute. Each step takes about a second and a half so you can watch
it happen:

1. The message about `order_8841` is accepted as an order problem.
2. A replacement item is held, a $15 credit is added, and an express courier is booked.
3. The depot check (`verify_original_stopped`) finds the original parcel already on a delivery
   truck.
4. The finished steps are undone, last one first: the courier is cancelled, the credit is taken
   back, and the replacement item is released.

No AI model runs in this demo. Simple word matching reads the message and a fixed script picks the
steps, so it needs no key and always tells the same story. The shop, courier, and billing services
are simulated too. Temporal, the rules, and the undo steps are the real code.

Your terminal shows the same run. In it, "compensation" means undoing a step. Port numbers vary,
and Temporal also prints a few lines of its own, including a harmless `WARN ... Cluster Id`:

```text
Agentic Saga live demo: already-in-transit (original parcel is scanned onto the truck after courier booking, so earlier steps undo).
Customer prompt: "I paid $79 four days ago for order_8841 and still haven't received it — please rush a replacement or refund me."
Layers: 1) Intake accepted order concern -> 2) Constrained step engine -> 3) Temporal workflow state -> 4) Paired deterministic tools.
Temporal: starting a throwaway local server (the first run downloads it once)…
  …
  09 invariant_evaluated verify_original_stopped -> running
  10 compensation_started -> compensating
  11 compensation_outcome_recorded cancel_express_courier -> compensating
  12 compensation_outcome_recorded reverse_shipping_credit -> compensating
  13 compensation_outcome_recorded release_replacement -> compensating
  14 compensation_completed -> compensating
  15 terminal_assigned -> compensated_verified
Recorder: http://127.0.0.1:51946  (this page updates every second)
Live run finished: compensated_verified. Press Ctrl+C to stop the page.
```

Now send a message that isn't about an order. It gets a polite reply, and no job is started:

```bash
uv run poe demo not-an-order
# or pass any custom prompt:
uv run poe demo --prompt "What is the weather in Seattle this weekend?"
```

```text
Agentic Saga live demo: customer concern intake.
Customer prompt: "What is the weather in Seattle this weekend?"
Agent reply: "That doesn't look like an order processing issue. I can help when an order you paid for hasn't arrived or needs a replacement or refund — no order changes were started."
Outcome: polite_decline (not an order processing issue; 0 workflows started, 0 tools).
```

Three other runs show the other ways a job can end:

```bash
uv run poe demo happy-path            # the original parcel is stopped at the depot, so the replacement ships
uv run poe demo lost-response         # the billing reply is lost; it checks first, so the customer isn't credited twice
uv run poe demo compensation-failure  # the reply to an undo is lost, so the job waits for a support lead
```

Add `--step-delay 0` to run at full speed, or `--temporal-address localhost:7233` to use a
Temporal server you already started with `temporal server start-dev`. `uv run poe demo-checkout`
runs a second example, an online checkout.

## Use it in your own code

Install it from GitHub (it is not on PyPI yet):

```bash
uv add "agentic-saga @ git+https://github.com/gainratio/agentic-saga"
```

The smallest complete program is [`examples/quickstart/trip.py`](examples/quickstart/trip.py). It
books a flight and a hotel, fails the final check, and cancels both. (The customer-support demo
above is in [`examples/order_concern/`](examples/order_concern/README.md).) First, register each
step that changes something, and name the step that undoes it:

```python
def build_registry(forward: list[str], undo: list[str]) -> ToolRegistry:
    return ToolRegistry(
        (
            booking("book_flight", "cancel_flight", forward),
            booking("book_hotel", "cancel_hotel", forward),
            booking("cancel_flight", None, undo),
            booking("cancel_hotel", None, undo),
            ReadToolDefinition("confirm_trip", Trip, TripCheck, FakeTripCheck(forward)),
        )
    )
```

`booking(...)` wraps your API call in an `EffectToolDefinition`; `confirm_trip` is a read-only
check. Then tell the workflow the order of the steps and which check proves the job is done:

```python
WORKFLOW_TOOLS = (
    WorkflowTool(name="book_flight", kind="effect", compensation_tool="cancel_flight"),
    WorkflowTool(
        name="book_hotel",
        kind="effect",
        compensation_tool="cancel_hotel",
        prerequisites=("book_flight",),
    ),
    WorkflowTool(
        name="confirm_trip", kind="read", proof_for_success=True, prerequisites=("book_hotel",)
    ),
)
```

Finally, start a worker (the process that runs the steps) and the saga, and wait for the result.
`ScriptedAgent()` picks the steps from a fixed list. To let an AI model pick them, build a driver
from the [agent adapter guide](docs/agent-adapter.md) and pass it instead. To have an AI read a
customer's message first, as in the demo, call `start_concern_saga(...)` in place of
`start_saga(...)`:

```python
    activities = TemporalActivities(ScriptedAgent(), build_registry(forward, undo), BUDGET)
    async with (
        await WorkflowEnvironment.start_time_skipping(
            data_converter=pydantic_data_converter
        ) as env,
        build_worker(
            env.client,
            task_queue=TASK_QUEUE,
            activities=activities,
            human_resolution_activity=no_human_operator,
        ),
    ):
        handle = await start_saga(env.client, trip_saga(), task_queue=TASK_QUEUE)
        state = await handle.result()
```

Run it with `uv run python -m examples.quickstart.trip` from this repository, or copy the file
into your own project and run `python trip.py`:

```text
Forward steps: book_flight -> book_hotel -> confirm_trip
Undo steps:    cancel_hotel -> cancel_flight
Outcome:       compensated_verified
```

A test checks that the code above matches the file. The [integration guide](docs/integration.md)
covers running against your own Temporal server or Temporal Cloud, and connecting real services.

## How it works

```mermaid
flowchart LR
    U["Customer's message"] --> T["1. The AI reads it"]
    T -.->|"not about an order"| R["Polite reply,<br/>nothing started"]
    T -->|"about an order"| A["2. The AI suggests<br/>an allowed step"]
    A --> B["3. Fixed rules check it<br/>(Temporal saves progress)"]
    B --> C["4. Your function runs"]
    C -->|"more to do"| A
    C --> D["Done and checked, or<br/>undone, last step first"]

    classDef gray fill:#f4f4f6,stroke:#8b8d98,color:#171717
    classDef purple fill:#f0e8f8,stroke:#9a7ab8,color:#171717
    classDef blue fill:#e8f4f8,stroke:#7aa7b8,color:#171717
    classDef orange fill:#f8f0e8,stroke:#b8987a,color:#171717
    classDef green fill:#e8f8e8,stroke:#7ab87a,color:#171717
    class U,R gray
    class T,A purple
    class B blue
    class C orange
    class D green
```

Each step is a Python function with typed inputs, and each step that changes something is paired
with the step that undoes it. In the demo, `reserve_replacement` is undone by
`release_replacement`, `issue_shipping_credit` by `reverse_shipping_credit`, and
`book_express_courier` by `cancel_express_courier`. The AI is never offered the undo steps and
never decides when to undo. The rules do that.

Mark your final check with `proof_for_success=True`. The job then counts as finished only when that
check reads the real state again and says yes. If it says no, the undo starts. If you mark no
check, a step counts as done as soon as its own call succeeds.

### Who decides the next step

By default an AI model called Jev, from TypeSafe AI, picks the step. Your app gives it the list of
allowed steps, and it returns one of them with a confidence score. It can't add a step or write
undo logic. The choice is made inside a Temporal step called `agentic_saga.decide` and recorded, so
if the job is replayed after a crash, the recorded choice is used and the model isn't asked again.
It needs one key, `OPENROUTER_API_KEY`:

```python
from agentic_saga.agents import OpenRouterDecisionsSettings, build_openrouter_decisions_driver

# context: your SagaContext; candidates: async function returning the allowed ProposalCandidates
driver = build_openrouter_decisions_driver(
    context, candidates, OpenRouterDecisionsSettings.from_environment()
)
```

You can also call Jev directly (`build_jev_driver` with `TYPESAFE_API_KEY`), use any model that
supports tool calling through [Pydantic AI](https://ai.pydantic.dev) and OpenRouter, or write plain
code that picks the step, as the demo does. The [agent adapter guide](docs/agent-adapter.md) covers
all four.

### The browser page

The page that `uv run poe demo` opens is called the Flight Recorder. It is a small React app that
ships with the library and updates every second while a job runs. The top explains what happened in
plain words, and **Technical details for developers** is folded underneath.
`uv run agentic-saga demo --open` shows saved example runs without starting Temporal.

### Where things are in the code

- [`src/agentic_saga/`](src/agentic_saga/): the library. `triage.py` reads the customer's message,
  `temporal/` holds the rules and the undo logic, `agents/` connects AI models, and `manifest.py`
  reads `saga.yaml`, an optional file that describes the job to the AI.
- [`examples/order_concern/`](examples/order_concern/README.md): the customer-support demo that
  `uv run poe demo` runs.
- [`examples/ecommerce/`](examples/ecommerce/README.md) and
  [`examples/quickstart/`](examples/quickstart/trip.py): the checkout example and the small
  `trip.py`.
- [`web/flight-recorder/`](docs/flight-recorder.md): the source of the browser page.
- [`.env.example`](.env.example): optional model keys (`OPENROUTER_API_KEY`, `TYPESAFE_API_KEY`) and
  Temporal connection settings. Copy it with `cp .env.example .env`.

## What it does not do

- **It is not on PyPI yet.** You install version 0.2.0 from GitHub.
- **It cannot make an outside service safe to call twice.** Your payment, credit, or stock service
  must accept a request ID and recognize a repeated call. The example services are simulations.
- **It needs a Temporal server.** The demo and examples start a throwaway one for you. Real use
  needs your own (`temporal server start-dev` locally) or Temporal Cloud.
- **It does not tell you whether the AI model chooses well.** The tests never call a paid model.
- **Everything in a step's inputs and results is stored in Temporal.** Turn on Temporal's payload
  encryption for private data. If you switch on an AI model, the goal, the current facts, and the
  list of allowed steps are sent to the model service you chose.
- **Saved runs are not signed.** A checksum catches accidental damage, but someone who can edit the
  file can also rewrite the checksum.
- **It runs on Python 3.12 or 3.13, on Linux or macOS only.**

## When to use something else

| If you need | Use |
| --- | --- |
| Every change lives in one database | A database transaction |
| The same steps in the same order every time | Temporal on its own |
| An agent that only reads or writes drafts, so nothing needs undoing | An agent framework that calls tools directly |
| A few paths you can write out by hand | Plain `if/else` code |
| An AI that picks steps that change real things, with a reliable way to undo them | Agentic Saga |

## Develop

```bash
uv run poe gate
```

This runs the same Python checks as CI: formatting, lint, strict typing, complexity, offline tests,
Temporal tests, and at least 90% branch coverage on the core. The browser app in
`web/flight-recorder/` has its own check. [Getting started for developers](docs/GETTING_STARTED.md)
covers prerequisites, timings, a map of the code, and your first change. Then read
[CONTRIBUTING.md](CONTRIBUTING.md).

## More detail

- [Customer-support example](examples/order_concern/README.md): the demo above, part by part.
- [Use it in your app](docs/integration.md): the minimal example explained, real Temporal and
  Temporal Cloud, real service adapters, and picking an agent.
- [Getting started for developers](docs/GETTING_STARTED.md): from a fresh clone to a green local
  build and your first change.
- [Architecture](docs/ARCHITECTURE.md): the flow, the building blocks, the source map, security,
  and what the tests prove.
- [Explore the interactive architecture map](docs/architecture/index.html).
- [Safety rules](docs/temporal-safety-contract.md): the exact rules the library enforces.
- [Operations](docs/operations.md): running Workers, retries, human pauses, and known limits.
- [Agent adapters](docs/agent-adapter.md): Jev through OpenRouter (the default), Jev direct,
  Pydantic AI, and the scripted driver.
- [Describing a job](docs/context-manifest.md): telling the AI about the job in `saga.yaml`.
- [Flight Recorder](docs/flight-recorder.md): the browser page, live and recorded.
- [ADR 0001](docs/adr/0001-temporal-runtime.md): why the library is built on Temporal.
- [Quality review, 2026-09-19](docs/NORTHSTAR-REVIEW.md): an internal review and its findings.
- [Ecommerce example](examples/ecommerce/README.md): an online checkout with all four outcomes.
- [PROVENANCE.md](PROVENANCE.md): how a release is built and checked.
- [SECURITY.md](SECURITY.md), [CHANGELOG.md](CHANGELOG.md), and
  [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## License

MIT — see [LICENSE](LICENSE). To cite this project, use [CITATION.cff](CITATION.cff).
