# Use Agentic Saga in your own app

This guide shows you how to add Agentic Saga to your own Python app. You list the steps your job
can take, name the step that undoes each one, choose what picks the next step (a script or an AI
model), and run it on Temporal.

It starts with the smallest complete program,
[`examples/quickstart/trip.py`](../examples/quickstart/trip.py), and then covers what changes when
you connect real services. To watch a demo first, see the [README](../README.md#try-it).

## 1. Install

The library is not on PyPI yet. Install it from GitHub:

```bash
uv add "agentic-saga @ git+https://github.com/gainratio/agentic-saga"
# or
pip install "git+https://github.com/gainratio/agentic-saga"
```

It needs Python 3.12 or 3.13 on Linux or macOS. It brings `temporalio` and `pydantic` with it.

## 2. The smallest complete program

`trip.py` books a flight, then a hotel, then checks the trip. The check fails on purpose, so the
saga cancels the hotel and then the flight. Run it from a clone of this repository:

```bash
uv run python -m examples.quickstart.trip
```

```text
Forward steps: book_flight -> book_hotel -> confirm_trip
Undo steps:    cancel_hotel -> cancel_flight
Outcome:       compensated_verified
```

Temporal's Rust core may also print a `WARN ... Temporal Server 1.16.0 or newer is required` line
first. It comes from the throwaway test server and is harmless. The file also runs unchanged in
your own project after the install line above (`python trip.py`).

Here is the code in three pieces, copied from that file. A test fails if the two stop matching.
First, register each step that changes something, and name the step that undoes it:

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
from the [AI model guide](agent-adapter.md) and pass it instead. To read a customer's message
before any job starts, as the demo does, call `start_concern_saga(...)` in place of
`start_saga(...)`. The demo matches words. To have an AI model read the message, use
`build_pydantic_ai_concern_classifier(...)`:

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

The file has seven numbered blocks. Here is what each one is for:

| Block | What you write | Why |
| --- | --- | --- |
| 1. Typed commands | Pydantic models for each step's input, strict and frozen | Bad arguments are rejected before anything runs |
| 2. Adapters | `execute` and `reconcile` for steps that change things, `read` for checks | This is where your real API calls go |
| 3. Registry | One `EffectToolDefinition` per changing step, with `compensate_with` naming its undo | The library knows how to undo each step |
| 4. Workflow tools | `WorkflowTool` entries: order (`prerequisites`), undo pairing, which read proves success | The workflow only offers steps whose prerequisites are done |
| 5. Agent | An `AgentDriver` with `next_action(observation, available_tools)` | Picks one of the offered steps, or says it is finished |
| 6. Goal and limits | `SagaGoal`, `ExecutionBudget`, `SagaWorkflowInput` | Caps turns and tool calls. The agent can't exceed them, and a job that asks for more than the budget fails before its first step |
| 7. Run | `TemporalActivities`, `build_worker`, `start_saga` | Starts a worker and the workflow, and waits for the result |

A few rules the example follows that are easy to miss:

- **Undo steps are registered but never offered to the agent.** The workflow decides when to undo
  and in what order.
- **The undo pairing appears twice:** `compensate_with` on the registry entry and
  `compensation_tool` on the `WorkflowTool`. They must match, or the step fails with
  `tool_contract_mismatch`.
- **An undo step receives the forward step's arguments merged with its result,** filtered to the
  undo step's input fields. Where both have a field, the result counts. Give the forward and undo
  steps compatible input models.
- **Mark one check as the proof that the job worked.** Put `proof_for_success=True` on a read-only
  step that looks at the real state again. It must return `verified: true`. Anything else means the
  job is not proven, which starts the undo.
- **Without a marked check, a job can't finish as a success.** Its finished steps are undone. If you
  really can't check the result, set `require_terminal_proof=False` on `SagaWorkflowInput`.
- **Every step that changes something needs an undo.** `WorkflowTool` refuses one without it.
- **Give the job at least one more turn than it has steps** (`max_agent_turns`). Saying "I'm
  finished" takes a turn too. If the turns run out first, everything is undone, unless the last check
  has passed. In 0.2.0 it is undone even then.
- **Make the `saga_id` from your order number,** for example
  `"saga_" + hashlib.sha256(order_id.encode()).hexdigest()`. Then Temporal refuses to start the same
  order twice, for as long as it keeps the finished job. It refuses an order that was undone too. To
  try that one again, include an attempt number, for example by hashing `f"{order_id}-2"`. `trip.py`
  uses a random ID because it books nothing.
- **`build_worker` needs a sign-off activity,** the function that says whether this person may decide
  about a step or an undo that got stuck. You always need one. `trip.py` has one that always refuses.
  The demo has a working one: `verify_support_lead_resolution` in
  [`examples/order_concern/demo.py`](../examples/order_concern/demo.py).

## 3. Run Temporal for real

The example starts Temporal's test server inside the process with
`WorkflowEnvironment.start_time_skipping()`. That is test infrastructure, not an embedded
production mode. For manual development, install the [Temporal CLI](https://docs.temporal.io/cli)
and run:

```bash
temporal server start-dev
```

That starts a disposable local Temporal Service on `localhost:7233` with its Web UI on
`localhost:8233`. Connect to it and serve your workflow:

```python
from agentic_saga.temporal import (
    TemporalActivities,
    build_worker,
    connect_local_client,
    start_saga,
)

client = await connect_local_client("localhost:7233", namespace="default")
activities = TemporalActivities(agent, tool_registry, execution_budget)

async with build_worker(
    client,
    task_queue="checkout",
    activities=activities,
    human_resolution_activity=verify_human_resolution,
):
    handle = await start_saga(client, saga_input, task_queue="checkout")
    final_state = await handle.result()
```

Use the same task queue for the worker and the `start_saga` call. `connect_local_client` refuses
anything but a loopback address because it turns TLS off. For Temporal Cloud, use
`TemporalCloudConfig` with `connect_cloud_client`:

```python
import os

from pydantic import SecretStr

from agentic_saga.temporal import TemporalCloudConfig, connect_cloud_client

cloud = TemporalCloudConfig(
    target_host="your-namespace.tmprl.cloud:7233",
    namespace="your-namespace.your-account",
    api_key=SecretStr(os.environ["TEMPORAL_API_KEY"]),
)
client = await connect_cloud_client(cloud)
```

| Use | Temporal mode |
| --- | --- |
| Automated tests | `WorkflowEnvironment.start_time_skipping()`; isolated test server and virtual time |
| Local manual development | `temporal server start-dev`; disposable service and Web UI |
| Production | Temporal Cloud or an operated, production-ready self-hosted Temporal Service |

Step inputs and results are stored in Temporal's history. If private data goes in,
[encrypt it](../SECURITY.md#encrypt-private-data), and limit who can read the namespace.

## 4. Connect real services

The fake adapters in `trip.py` always succeed. Real ones need four things. The ecommerce example
shows 1, 2, and 4, in [`examples/ecommerce/provider.py`](../examples/ecommerce/provider.py).

**1. Send the step's ID with every request.** It is `context.operation_id`. Payment services call
this an idempotency key. A step that has to be sent again keeps its ID, and a service that recognizes
the ID does the work only once. With any other service you depend on your `reconcile` (see 2), and one
risk stays: a computer that freezes during a step and wakes up minutes later may send that step a
second time.

**2. Write a real `reconcile`.** Sometimes no clear answer comes back: your code raises an error or
takes too long, or the worker is killed. Then the library calls `reconcile` before it sends anything
again. Look the step up by its ID and return one of these:

- `ReconcileEffectConfirmed`: it happened. Include the result, and the job goes on.
- `ReconcileNoEffectConfirmed`: you found nothing. The service may still be working on the request,
  so this is believed only when it is still the answer 60 seconds after the reply got lost. Then the
  step is sent again. Add `final=True` if the service says that it refused the request, so that it
  can never happen. That counts at once, so don't use it for "I found nothing".
- `ReconcilePending`: it is still being worked on. You are asked again after `check_after`.
- `ReconcileConflict`: the service contradicts itself. You are asked again later.
- `ReconcileUnsupported`: the service can't look anything up. Then a person has to decide.

If your service can't look anything up but recognizes repeated IDs, say for how long, with
`idempotency_retention_seconds` in the step's `ToolCapabilities`. Within that time, the library sends
the step again instead of asking a person. A whole call has to fit in, so a number below the 60
seconds that a call may take changes nothing: a person is asked. Take the number from the service's
own documentation: [Stripe](https://docs.stripe.com/api/idempotent_requests), for example, keeps an ID
for at least 24 hours, which is `86_400`.

Write `execute` and `reconcile` as `async def`, and give your HTTP client a time limit of its own,
shorter than the 60 seconds a call may take. When the time is up, the worker can stop an `async`
function, but not a request that runs in a thread. A plain function is refused.

This is how `main` works. Version 0.2.0 sends a failed step once more before it asks, asks only once,
and believes "I found nothing" right away. There, a service that ignores the ID can charge twice.

**3. Return what the undo needs,** such as the payment reference:
`EffectConfirmed(receipt={"payment_ref": "pay_123"})`. The undo step gets this result exactly as you
return it, together with the step's inputs. Where both have the same field, the result counts: if you
asked for 12.00 and the service took 10.00, 10.00 is refunded. The result may also say `"10.00"` as
text, or `USD` for the `usd` you sent. If the undo can't use what it says, for example euros where it
takes only dollars, nothing is sent and a person decides.

Never return a password, a key, or a card number. The result stays in Temporal's history. The AI can
read long numbers in it, and so can the company that runs the AI.

Keep it small. A result may have 64 KB and 4,096 values in all, 16 KB in one text, 256 entries in one
list or object, and 16 levels. A bigger one counts as a lost answer, although the customer has paid. If
your `reconcile` returns it as well, the job waits for a person.

This is how `main` works. Version 0.2.0 cleans the result first, so there:

- A step whose result is too big is sent once more, and never undone.
- A field named like a secret never reaches the undo: `authorization_id`, `session_id`, and names with
  `token`, `password`, or `secret` in them.
- About one in ten numbers of 13 to 19 digits looks like a card number, and becomes `[REDACTED]`. If a
  number like that is in the goal, the job doesn't even start. So put letters in front of it, as in
  `pay_1234567890123456`.
- If a result repeats one of the step's inputs with another value, the undo is refused.
- If no field is left, the job gets stuck.

**4. When the service says no, return `NoEffectConfirmed`,** for example
`NoEffectConfirmed(reason="card declined")`. If you raise an error instead, the library can't know
that nothing happened, and it has to ask your `reconcile`.

If the service is only busy, as with a 429 ("too many requests"), or you couldn't connect to it at
all, add `try_again=True`. Then the same step is sent again after a wait, and nothing is undone. Use
it only when you are sure that nothing has happened. This is on `main`, but not in 0.2.0.

### When something goes wrong

This is what the `main` branch does. It is not released yet, and the [changelog](../CHANGELOG.md) says
what version 0.2.0 does differently. A step or a question fails when its code raises an error or takes
longer than 60 seconds.

| What happens | What the job does |
| --- | --- |
| A step fails, its worker crashes, or it returns `OutcomeUnknown` or `PartialEffectConfirmed` (only part of it happened) | Calls your `reconcile`. Nothing is sent again and nothing is undone before the answer is clear |
| `reconcile` says the step happened | Carries on |
| `reconcile` says it did not happen | Sends the step again with the same ID, for about ten minutes, then undoes the finished steps |
| `reconcile` can't tell, says it is pending, or fails itself | Asks again for about ten minutes, then waits at `human_required` for a person |
| The service can't look anything up (`ReconcileUnsupported`) | Waits for a person at once, or sends the step again if `idempotency_retention_seconds` allows it |
| The service refuses the step (`NoEffectConfirmed`) | Undoes the finished steps |
| The service is busy (`NoEffectConfirmed` with `try_again=True`) | Sends the step again for about ten minutes, then undoes the finished steps |
| A check fails | Asks again for about ten minutes, then undoes the finished steps |
| A check doesn't return `verified: true` | Undoes the finished steps |
| The AI can't be reached, picks a step that isn't allowed, or sends bad input | Asks it again for about ten minutes, then undoes the finished steps |
| The AI says it is finished too early, or runs out of turns or tool calls | Undoes the finished steps |
| You cancel the job | Starts no new step, finds out what became of the last one, and then undoes the finished steps |
| Everything is done and the last check has passed, but the AI doesn't say so | Nothing is undone. The job ends as `succeeded_verified` |
| The worker crashes or is replaced while the AI is choosing | The next worker asks the AI again |
| An undo fails | The same as for a step: asks first, and sends it again only if it did not happen |
| An undo isn't done after about ten minutes, for example because the service refuses it | Waits at `human_required` for a person |
| An undo can't use what the step returned | Waits at `human_required` for a person, right away |

**"About ten minutes"** means: after 1, 2, 4, 8, 16, and 32 seconds, and then once a minute. That is up
to 16 calls for one step, and your AI provider may charge for each. When every call runs into its 60
seconds, it takes about 26 minutes. Waiting for a `check_after` comes on top. You can change both
numbers on `SagaWorkflowInput`: `patience_seconds=600`, where 0 means "ask only once", and
`call_timeout_seconds=60`.

"I found nothing" counts after 60 seconds, or after `call_timeout_seconds` if that is longer. If the
patience is over sooner, a person decides.

**Without a check,** nobody can tell whether the work is complete. So with
`require_terminal_proof=False`, a job that stops early keeps its work only if every required step is
done and none of them could be taken again (`max_calls`).

When everything is undone, the job ends as `compensated_verified`. If nothing was left to undo, it
ends as `aborted_clean`.

`human_required` always means that the job is open and waits for a person. They look the step up at
the service, and then they say that it happened, that it did not happen, that the job should try
again, or that it should give up on the step and undo the rest. If two people answer at once, the
first answer counts and the second is refused. The code is in
[When a job waits for a person](operations.md#when-a-job-waits-for-a-person).

## 5. Pick who chooses the next step

The agent is the planner, not the transaction engine. It sees the goal, what earlier steps sent and
got back, and only the steps allowed right now, and proposes one. The workflow checks that proposal
and runs it. In place of the script, you can use:

- **Jev, through OpenRouter.** This is the default. Jev is a model made by a company called TypeSafe.
  It picks one answer from a list and says how sure it is. OpenRouter is a paid service that gives you
  many models with one key.
- **Jev, directly from TypeSafe,** if you have an account there.
- **Another model, through Pydantic AI and OpenRouter.** It picks a step and fills in the inputs
  itself.

All three are in the [AI model guide](agent-adapter.md). To set up the default in a clone of this
repository:

```bash
cp .env.example .env
chmod 600 .env
# Edit .env and set OPENROUTER_API_KEY to your own key.
uv sync --extra jev-openrouter --group dev
```

`.env` stays local and `.env.example` holds no secrets. The library never reads `.env` itself;
your application decides whether to load it. Never pass the key through Temporal payloads, and set
an OpenRouter spend limit before live use.

## 6. See the full worked example

The ecommerce example in [`examples/ecommerce`](../examples/ecommerce/README.md) covers every
outcome. This one command runs all of them on Temporal's test server:

```bash
uv run pytest -q -m temporal --force-enable-socket tests/bdd/steps/test_ecommerce_saga.py
```

What it checks:

- The order completes: reserve inventory -> charge payment -> schedule fulfillment -> verify order.
- The delivery is refused after payment, so the undo runs newest-first:
  cancel fulfillment -> refund payment -> release inventory.
- A payment goes through but its reply is lost. The saga doesn't send the payment again. It
  reconciles the same operation: it asks the service, hears that the payment went through, and
  carries on.
- A refund cannot be proven. The workflow stops at `human_required`;
  stale and unauthorized Updates are rejected, and an authorized Update lets the undo finish.

The readable behavior is in `tests/bdd/features/ecommerce_saga.feature`. To watch any of these
scenarios live in your browser, run `uv run poe demo-checkout <scenario>`
(`happy-path`, `business-failure`, `lost-response`, or `compensation-failure`).

## Next

- [Architecture](ARCHITECTURE.md): the flow, building blocks, and source map.
- [Temporal safety contract](temporal-safety-contract.md): the exact rules the workflow enforces.
- [Operations](operations.md): running workers, and what to do when a job waits for a person.
- [Context manifest](context-manifest.md): describing the job to a model in `saga.yaml`.
