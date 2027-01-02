# Checkout example

This example checks out one order. Stock, payment, and delivery are three separate systems, so no
database transaction can cover them all. If a later step fails, the finished ones are undone, last
one first:

```text
reserve stock → charge payment → schedule delivery → verify the order
      ↓                ↓                 ↓
 release stock ← refund payment ← cancel delivery
```

The agent picks the next step. Everything else is decided by the Temporal Workflow, which is ordinary
code: which steps are allowed and how many, the final check, when a step is sent again, how a lost
reply is looked up, and the order of the undo.

## Run it

To watch one run live in your browser, with Temporal started for you:

```bash
uv run poe demo-checkout        # business-failure; or pass happy-path, lost-response, ...
```

To run against a Temporal server you start yourself:

Start Temporal's lightweight local development server in one terminal:

```bash
temporal server start-dev
```

Run a scenario in another terminal:

```bash
uv run python -m examples.ecommerce.run happy-path
uv run python -m examples.ecommerce.run business-failure
uv run python -m examples.ecommerce.run lost-response
uv run python -m examples.ecommerce.run compensation-failure
```

Run all four and open their recorded results together in the Flight Recorder:

```bash
uv run python -m examples.ecommerce.run all --open
```

The commands execute real Temporal Workflows using a deterministic `CheckoutAgent` and simulated
providers. They do not call an AI model. With `--open`, execution finishes before the browser
opens; only the read-only recorder server remains active until Ctrl+C.

The example CLI is intentionally local-only and connects to `localhost:7233` by default. An
alternate loopback port is supported:

```bash
uv run python -m examples.ecommerce.run happy-path \
  --temporal-address 127.0.0.1:7333
```

For Temporal Cloud or another remote service, use the library's typed `TemporalCloudConfig` and
`connect_cloud_client` helpers shown in
[the guide](../../docs/integration.md#3-run-temporal-for-real); the local connector refuses plaintext
remote targets.

The automated acceptance tests need no separately installed server. Temporal's time-skipping test
environment starts a lightweight test service for the duration of each test:

```bash
uv run pytest tests/bdd/steps/test_ecommerce_saga.py -q
```

## What the agent controls

[`saga.yaml`](./saga.yaml) tells the agent:

- the goal, with the order, the item, and the price;
- the steps it may choose from;
- a few examples of good choices;
- how many turns and steps it has.

The agent is never offered an undo, and it can't ask for one, or for a person. When the order can't be
completed, the Workflow undoes the confirmed steps itself: `cancel_fulfillment`, then
`refund_payment`, then `release_inventory`.

## The four stories

1. **Healthy checkout:** every step works, and the last check confirms the order.
2. **Delivery rejected:** the last check finds that the order was rejected, so the delivery, the
   payment, and the stock are taken back, last one first.
3. **Payment reply lost:** the card is charged but the reply is lost, twice, so the Workflow asks the
   payment service what happened, and the customer is charged once.
4. **Refund reply lost:** the refund goes through but nobody can confirm it, so the job waits for a
   person, and goes on only after an approval that is up to date and signed off.

Only the fourth story needs a person.

## Files to read

| File | Responsibility |
| --- | --- |
| `saga.yaml` | Agent goal, public context, forward tools, budgets, and examples. |
| `domain.py` | Strict ecommerce commands and provider state. |
| `provider.py` | In-memory idempotent provider simulation and tool registry. |
| `demo.py` | Driver, registry-derived Workflow declarations, worker, and four scenarios. |
| `run.py` | Real local-Temporal command-line runner. |
| `export_flight_recorder.py` | Projects Temporal state into checked-in Flight Recorder traces. |
| `tests/bdd/features/ecommerce_saga.feature` | The four plain-language acceptance stories. |

## Flight Recorder

Every run is projected through `agentic_saga.temporal.project_run_trace`. Regenerate all four traces:

```bash
uv run python -m examples.ecommerce.export_flight_recorder
```

The JSON files in `flight-recorder/traces/` drive the existing replay UI. They contain public,
redacted workflow evidence: effects, reconciliation, proof, compensation, human resolution, and
terminal state.

For a ready-made catalog without a running Temporal server, use
`uv run agentic-saga demo --open`. All four recordings are available in one page. The bundled
compensation-failure recording deliberately ends at human review; the example runner demonstrates
the authorized resolution too, so its fresh recording ends with verified compensation.

## With a real model

This example uses a scripted agent, `CheckoutAgent`. It plugs in the same way a model does, costs
nothing, and always picks the same steps. To see how well a real model picks steps,
[test one](../../docs/agent-adapter.md#test-a-real-model). If it picks badly, the Workflow still
applies the same rules.

The stock, payment, and delivery services are simulated in memory. In your own app, pass the operation
ID on to the real service, make sure the service remembers it for as long as a job can take, and write
a `reconcile` function that asks the service what really happened.
