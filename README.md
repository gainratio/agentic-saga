# Agentic Saga

A Python library for AI agents that do multi-step jobs: if a step fails, the finished steps are undone for you.

**[Watch the video](https://open-source.gainratio.com/agentic-saga/)** · **[Use it in your code](docs/integration.md)** · **[How it works](docs/ARCHITECTURE.md)**

A customer tells your AI agent that their order never came. The agent sets a replacement aside,
gives them a $15 credit, and books a courier. Then the missing parcel turns up on a delivery
truck. Now all three have to be taken back, or the shop ships twice and pays a credit it doesn't
owe.

Agentic Saga does that for you. You write the code for each step and name the step that undoes it.
The AI suggests the next step, and it can only pick from the steps your code allows. If something
goes wrong halfway, the finished steps are undone, last one first. This is known as the saga
pattern. If an undo can't be confirmed, the job stops and waits for a person.

[Temporal](https://temporal.io), an open-source workflow engine, saves the progress, so a crash
doesn't lose track of what was done.

![The demo page. Three steps turn to Done: the replacement, the $15 credit, and the courier. The depot finds the first parcel on a truck. Then all three are undone, last one first.](docs/assets/live-demo.gif)

## Try it

You need [uv](https://docs.astral.sh/uv/) and git. No account and no API key.

```bash
git clone https://github.com/gainratio/agentic-saga.git
cd agentic-saga
uv run poe demo
```

Your browser opens and plays the story, one step at a time. The terminal ends like this, where
"compensation" means undoing a step:

```text
  11 compensation_outcome_recorded cancel_express_courier -> compensating
  12 compensation_outcome_recorded reverse_shipping_credit -> compensating
  13 compensation_outcome_recorded release_replacement -> compensating
  …
Live run finished: compensated_verified. Press Ctrl+C to stop the page.
```

The shop, courier, and billing are fake, and a fixed script stands in for the AI. Temporal, the
rules, and the undo steps are real. You can
[try other endings](examples/order_concern/README.md#run-it), such as a lost reply.

In your own code, you list the steps and what undoes each one. This is from a
[small program that books a trip](examples/quickstart/trip.py):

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

The last step checks that the trip is really booked. If it isn't, the hotel is cancelled, then the
flight. [This guide](docs/integration.md) shows how to connect your own services.

## When to use it

Use it when an AI agent changes things in more than one place, such as stock, payments, and
bookings, and a half-finished job would cost you money.

You don't need it if:

- **All the changes go to one database.** Use a database transaction.
- **The steps are always the same, in the same order.** Temporal on its own is enough.
- **The agent only reads things or writes drafts.** There is nothing to undo.

## What it does not do

- It can't make another service safe to call twice. Your payment or stock service has to recognize
  a repeated request.
- It can't take back something like a sent email. Send it after the job is done.
- It can't run slow steps. Each one has 30 seconds.
- It can't tell you whether your AI model chooses well.
- For real use, you need a Temporal server: your own or Temporal Cloud.
- What goes in and out of each step is stored in Temporal, so
  [turn on encryption](SECURITY.md) for private data.
- If you connect an AI model, it is sent the goal, the current facts, the allowed steps, and any
  customer message you have it read.
- It needs Python 3.12 or 3.13 on Linux or macOS. Version 0.2.0 is on GitHub, not PyPI.

## Learn more

- [Use it in your own app](docs/integration.md)
- [Connect an AI model](docs/agent-adapter.md)
- [Run it for real](docs/operations.md)
- [Work on the code](docs/GETTING_STARTED.md)
- [Report a security problem](SECURITY.md)
- [All the docs](docs/ARCHITECTURE.md#all-the-docs)

MIT licensed. See [LICENSE](LICENSE).
