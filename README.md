# Agentic Saga

A Python library that undoes an AI agent's finished steps when a later step fails. You write the undo for each step.

**[Use it in your own app](docs/integration.md)** · **[How it works](docs/ARCHITECTURE.md)**

A customer tells your AI agent that their order never came. The agent sets a replacement aside,
gives them a $15 credit, and books a courier. Then the missing parcel turns up on a delivery truck,
so the last check fails. Now all three have to be taken back, or the shop ships twice and pays a
credit it doesn't owe.

Agentic Saga takes them back for you, last one first. This is the saga pattern. The AI suggests each
step, but it can only pick from the steps your code allows.
[Temporal](https://temporal.io), an open-source workflow engine, writes down every finished step, so
a crash doesn't lose track of what to undo.

![The demo page: three steps are done, then the first parcel is found, and all three are undone.](docs/assets/live-demo.gif)

## Try it

You need [uv](https://docs.astral.sh/uv/) and git, but no account or API key.

```bash
git clone https://github.com/gainratio/agentic-saga.git
cd agentic-saga
uv run poe demo
```

Your browser opens and plays the story. The terminal ends like this, where "compensation" means
undoing a step:

```text
  11 compensation_outcome_recorded cancel_express_courier -> compensating
  12 compensation_outcome_recorded reverse_shipping_credit -> compensating
  13 compensation_outcome_recorded release_replacement -> compensating
  …
Live run finished: compensated_verified. Press Ctrl+C to stop the page.
```

The shop, courier, and billing are fake, and a script stands in for the AI. Temporal, the rules, and
the undo are real. You can also
[try another ending](examples/order_concern/README.md#run-it), such as a lost reply.

## Use it in your own code

You list the steps and what undoes each one. This is from
[a small program that books a trip](examples/quickstart/trip.py):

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
flight.

If a step's reply gets lost, the library asks the service what happened before it sends the step
again. If nobody can tell, the job waits for a person. Version 0.2.0 sends the step again first, with
the same ID. A payment service that ignores the ID can charge twice.
[This guide](docs/integration.md) shows how to connect your services.

## When to use it

Use it when an AI agent changes things in several places, such as stock and payments, and a
half-finished job would cost you money.

You don't need it if:

- **All the changes go to one database.** Use a database transaction.
- **The steps are always the same.** Temporal alone is enough.
- **The agent only reads.** There is nothing to undo.

## What it does not do

- It can't take back something like a sent email. Send that after the job.
- It can't run a step longer than 60 seconds by default.
- For real use, you need your own Temporal server or Temporal Cloud.
- Temporal stores what goes in and out of each step, so
  [turn on encryption](SECURITY.md#encrypt-private-data) for private data.
- An AI model you connect sees the goal, what earlier steps sent and got back, and any message you
  have it read.
- It needs Python 3.12 or 3.13 on Linux or macOS. Version 0.2.0 is on GitHub, not PyPI.
- If the AI doesn't answer, it is asked again for ten minutes (not in 0.2.0). That can be 16 paid
  calls. Then the finished steps are undone.
- A computer that freezes during a step and wakes up minutes later may send it a second time. Only a
  service that recognizes repeated IDs is safe from that.

## Learn more

- [How it works](docs/ARCHITECTURE.md)
- [Connect an AI model](docs/agent-adapter.md)
- [Run it for real](docs/operations.md)
- [Work on the code](docs/GETTING_STARTED.md)
- [Report a security problem](SECURITY.md)
- [All the docs](docs/ARCHITECTURE.md#all-the-docs)

MIT licensed. See [LICENSE](LICENSE).
