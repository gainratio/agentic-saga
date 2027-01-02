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
| [Another model, through Pydantic AI and OpenRouter](#another-model-through-pydantic-ai-and-openrouter) | `OPENROUTER_API_KEY` | Picks a step and fills in its inputs itself |

**A job has to prove that it worked.** If no step is marked `proof_for_success`, the job can't end as
`succeeded_verified`, and its finished steps are undone. If you really can't check the result, set
`require_terminal_proof=False` on `SagaWorkflowInput`. The `started` event in the trace then says
`terminal_proof_required: false`, so anyone can see that choice. `saga.yaml` has a field with the same
name, but in 0.2.0 it changes nothing by itself: pass the value on yourself.

**A model that doesn't answer is asked again for about ten minutes.** That can be 16 calls for one step,
and you may pay for each. The same happens after a crash or a deploy while the model is choosing. If
there is still no answer, the finished steps are undone. This is on `main`, not released yet. In 0.2.0
the model is asked only once. [When something goes wrong](integration.md#when-something-goes-wrong)
says what else can end a job.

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
Temporal writes the answer down. When the workflow replays after a crash or a deploy, it reads that
answer instead of calling Jev again.

## Default: Jev through OpenRouter

Install the extra and set one key:

```bash
uv sync --extra jev-openrouter --group dev
cp .env.example .env
# Add your OPENROUTER_API_KEY to the ignored .env file, then export it in your shell.
```

That is for a clone of this repository. In your own app, install the library with the same extra:

```bash
uv add "agentic-saga[jev-openrouter] @ git+https://github.com/gainratio/agentic-saga"
```

The code below connects Jev to the missing-order example, the one that `uv run poe demo` runs. Run it
from the root of the repository. Building the driver makes no network call.

```python
from pathlib import Path

from agentic_saga.agents import OpenRouterDecisionsSettings, build_openrouter_decisions_driver
from agentic_saga.manifest import load_saga_context
from agentic_saga.temporal import TemporalActivities
from examples.order_concern.demo import build_order_concern_candidates
from examples.order_concern.domain import ConcernScenario
from examples.order_concern.provider import OrderResolutionProvider, build_registry

registry = build_registry(OrderResolutionProvider(ConcernScenario.HAPPY_PATH))
context = load_saga_context(
    Path("examples/order_concern/saga.yaml"),
    registry=registry,
    invariant_checks=("no_external_effects", "obligations_reversed", "resolution_verified"),
)

# Reads OPENROUTER_API_KEY from the environment.
driver = build_openrouter_decisions_driver(
    context, build_order_concern_candidates, OpenRouterDecisionsSettings.from_environment()
)
activities = TemporalActivities(driver, registry, context.budget)
# Pass `activities` to agentic_saga.temporal.build_worker(...) to run jobs with it.
```

`build_order_concern_candidates` is the part you write yourself for your own app. It is in
[`examples/order_concern/demo.py`](../examples/order_concern/demo.py). On every turn it gets the steps
that are allowed now and returns a list of choices. A choice is a complete next step: its name, its
inputs, and a sentence on when to pick it (`criteria`).

- **Offer every step that is allowed now.** When `observation.finish_allowed` is true, also offer a
  `FinishIntent`, which says that the job is done. Without these choices a job can't get to its end.
- **Never return an empty list.** It counts as no answer, so in the end the finished steps are undone.
- **If there is only one choice, it is taken without asking Jev.** In this example the steps have a
  fixed order, so Jev is never asked and nothing is paid.

Every request goes to `https://openrouter.ai/api/alpha/decisions`, for the model `typesafe/jev-1.13`.
An answer that doesn't come from `typesafe/jev-1.13-20260917` is refused. The request tells OpenRouter
to use only providers that don't keep or collect what you send.

## Alternative: Jev direct from TypeSafe

Use this if you have an account at TypeSafe and don't want to go through OpenRouter. Your list of
choices stays the same. Only the key and the builder change.

```bash
uv sync --extra jev --group dev
export TYPESAFE_API_KEY=...   # your own key
```

```python
from agentic_saga.agents import JevSettings, build_jev_driver

driver = build_jev_driver(
    context, build_order_concern_candidates, JevSettings.from_environment()
)
```

This asks version `jev-1.13.0` at `https://api.typesafe.ai`. To use another version, set
`TYPESAFE_DEFAULT_MODEL` to its full name, with all three numbers. A name that can change its meaning,
such as `jev-latest`, is refused.

## When an answer from Jev is refused

This is the same for both ways to reach Jev. An answer is refused when:

- it picks something that isn't on your list;
- Jev is less than 80% sure, or another choice scored higher (to ask for more than 80% on a risky
  step, set `minimum_confidence` on that choice);
- its numbers make no sense, for example because they don't add up to 1.

Your list is refused when two choices have the same ID, when it offers a step that isn't allowed now,
or when something in it looks like a password or a key. That last check misses a lot (an email address
or a card number gets through), so leave private data out yourself. Version 0.2.0 also refuses a
number that looks like a card number, which an order number can do.

When an answer is refused, or a request fails or takes too long, Jev is asked again for about ten
minutes. If no answer is good, the finished steps are undone. In 0.2.0 they are undone after the first
one. Temporal only notes `agent driver failed`. If you
call the driver from your own code, the error's `category` also says why: too many requests (429),
request refused (any other 4xx), server error (5xx), no connection or no answer in time, or an answer
that was refused.

To run the tests for both ways, without a key or a network:

```bash
uv sync --extra jev-openrouter --extra jev --group dev
uv run pytest tests/unit/agents/test_choice.py tests/unit/agents/test_jev.py \
  tests/unit/agents/test_openrouter_decisions.py -q
```

## Another model, through Pydantic AI and OpenRouter

Use this if you want the model to fill in the inputs of a step itself, instead of picking from a list
that your app builds. It uses the same `OPENROUTER_API_KEY`.

```bash
uv sync --extra agent --group dev
```

```python
from agentic_saga.agents import OpenRouterSettings, build_openrouter_driver

driver = build_openrouter_driver(context, OpenRouterSettings.from_environment())
activities = TemporalActivities(driver, registry, context.budget)
```

`context` and `registry` are the same as in the first example.

On every turn the model is offered the steps that are allowed now. Once the final check has passed, it
can also call `finish_saga`, which says that the job is done. It has nothing to call for an undo, or
for asking a person. The workflow decides those two.

The model gets a description of each step, never the code. If it answers `charge_payment(...)`, nothing
is charged yet. The answer goes to the workflow, which checks it first and then runs the step. An
answer with two steps in it is refused.

The model has no other tools and no memory of its own, and its temperature is zero. If it answers with
plain text, or names a step it wasn't offered, it is asked once more right away. If that is no use
either, or a request fails, the question is asked again later, up to 16 times in about ten minutes. So
one step can cost up to 32 requests. In 0.2.0 it is two at most, and then the job ends.

The default model is `openai/gpt-oss-120b`. To use another one, set `OPENROUTER_MODEL`. A name that can
point to a different model tomorrow, such as `openrouter/auto`, is refused.

## Test without paying for a model

```bash
uv sync --extra agent --group dev
uv run pytest tests/unit/agents tests/unit/temporal tests/integration/temporal -q
uv run python -m examples.ecommerce.eval
```

The last command checks that 24 saved test cases are valid. None of these commands calls a model.

## Test a real model

**This costs money.** It shows the model saved situations and compares its pick with the right one. No
step is run, so it says nothing about whether payments and refunds work.

```bash
cp .env.example .env
chmod 600 .env
# Add your OPENROUTER_API_KEY to the ignored .env file.

RUN_LIVE_MODEL_EVALS=1 uv run python -m examples.ecommerce.eval \
  --live --suite smoke --samples 1 --output .artifacts/eval
```

`smoke` asks about one situation, `release` about three, and `extended` about all 18 in which the model
has something to decide. In the other six of the 24 cases the workflow decides, so there is nothing to
ask.

The report says which model you asked for, which step it picked, whether that was right, and how long
it took. Tokens and cost are not known yet: those fields are empty, and the command prints
`usage=unavailable`. A request that failed is counted apart and changes neither the model's score nor
the number of cases behind it. The report never contains your key.

It runs only when both `RUN_LIVE_MODEL_EVALS=1` and `OPENROUTER_API_KEY` are set. The ordinary tests
don't read `.env` and don't call a model.

## Who decides what

The model may:

- pick one of the steps it was offered, and, through Pydantic AI, fill in its inputs;
- say that the job is done, once the final check has passed.

Only the workflow may:

- refuse a pick that is out of date or not allowed;
- give each step the ID by which a service recognizes a repeated request;
- run a step, and send a failed one once more;
- find out what happened when a reply is lost, before the job goes on;
- remember what has to be undone, and undo it, last step first;
- wait for a person, and accept an approval after your sign-off function has checked it;
- say how the job ended.

## What to keep in mind

- A good score in the test above covers 18 saved situations. It doesn't tell you how the model does in
  yours.
- Temporal can't make sure that an outside service does something only once. The service has to
  recognize a repeated ID and be able to say whether a step happened.
- An undo is a new action, such as a refund. It can fail, and then a person has to step in.
- The report names the model you asked for. It doesn't prove which model answered.
