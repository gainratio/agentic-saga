# Customer-support example

A customer writes: *"I paid $79 four days ago for `order_8841` and still haven't received it — please rush a replacement or refund me."*
This example handles that message from start to finish, and undoes its own work when the original
parcel turns up. It is what `uv run poe demo` runs.

Everything outside the library is simulated, and no AI model is called: simple word matching
reads the message and a fixed script picks the steps.

## The four parts

```mermaid
flowchart LR
    U["Customer's message"] --> T["1. Read the message"]
    T -.->|"not about an order"| R["Polite reply,<br/>nothing started"]
    T -->|"about an order"| A["2. Pick the next step"]
    A --> B["3. Check it and run it<br/>(Temporal)"]
    B --> C["4. Hold, credit, book<br/>(each has an undo)"]
    C --> D["Done and checked,<br/>or undone last one first"]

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

1. **Read the message** (`triage.py`, called through `start_concern_saga`). If the message is not
   about an order, such as *"What is the weather in Seattle this weekend?"*, the customer gets a
   polite reply. No job is started and no step runs.
2. **Pick the next step** (`ResolutionAgent` in `demo.py`). It is offered only the steps allowed at
   that moment and picks one. The forward steps are `reserve_replacement`, `issue_shipping_credit`,
   `book_express_courier`, and then `verify_original_stopped`. You can replace this script with an
   AI model; see the [AI model guide](../../docs/agent-adapter.md).
3. **Run the job** (the library's `AgenticSagaWorkflow`, on Temporal). It checks each choice
   against the allowed order and the limits. If a reply is lost, it sends the same request once more
   with the same ID. If that fails too, it asks the service what happened. When
   `verify_original_stopped` finds the original parcel already on a delivery truck, it undoes the
   finished steps, last one first: `cancel_express_courier`, `reverse_shipping_credit`,
   `release_replacement`. If it can't confirm an undo, it stops in the `HUMAN_REQUIRED` state and
   waits for a person.
4. **Do the work** (the functions in `provider.py`, registered in a `ToolRegistry`). Each step
   checks its inputs, and each step that changes something is paired with the step that undoes it.
   Every call carries a fixed request ID, so a repeated call is recognized instead of done twice.

## Run it

```bash
uv run poe demo
```

This starts a throwaway Temporal server on your machine, runs the story, and opens a page in your
browser that shows each step as it happens. Each step takes about a second and a half so you can
watch it. The first run also downloads Python, the dependencies, and Temporal, which takes under a
minute.

Your terminal shows the same run. In it, "compensation" means undoing a step. Port numbers vary, and
Temporal also prints a few lines of its own, including a harmless `WARN ... Cluster Id`:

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
uv run poe demo lost-response         # the billing reply is lost; the credit is asked for twice, but given once
uv run poe demo compensation-failure  # the reply to an undo is lost, so the job waits for a support lead
```

In `lost-response`, the fake billing service recognizes the repeated ID. That is why the customer
gets one credit and not two. In `compensation-failure`, the script also plays the support lead, so
the job finishes by itself.

Add `--step-delay 0` to run at full speed, or `--temporal-address localhost:7233` to use a Temporal
server you already started with `temporal server start-dev`.
