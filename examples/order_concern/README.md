# Customer-support example

A customer writes: *"I paid $79 four days ago for `order_8841` and still haven't received it — please rush a replacement or refund me."*
This example handles that message from start to finish, and undoes its own work when the original
parcel turns up. It is what `uv run poe demo` runs.

Everything outside the library is simulated, and no AI model is called: simple word matching
reads the message and a fixed script picks the steps.

## The four parts

1. **Read the message** (`triage.py`, called through `start_concern_saga`). If the message is not
   about an order, such as *"What is the weather in Seattle this weekend?"*, the customer gets a
   polite reply. No job is started and no step runs.
2. **Pick the next step** (`ResolutionAgent` in `demo.py`). It is offered only the steps allowed at
   that moment and picks one. The forward steps are `reserve_replacement`, `issue_shipping_credit`,
   `book_express_courier`, and then `verify_original_stopped`. You can replace this script with an
   AI model; see the [agent adapter guide](../../docs/agent-adapter.md).
3. **Run the job** (the library's `AgenticSagaWorkflow`, on Temporal). It checks each choice
   against the allowed order and the limits. If a reply is lost, it asks the service what happened
   before trying again. When `verify_original_stopped` finds the original parcel already on a
   delivery truck, it undoes the finished steps, last one first: `cancel_express_courier`,
   `reverse_shipping_credit`, `release_replacement`. If it can't confirm an undo, it stops in the
   `HUMAN_REQUIRED` state and waits for a person.
4. **Do the work** (the functions in `provider.py`, registered in a `ToolRegistry`). Each step
   checks its inputs, and each step that changes something is paired with the step that undoes it.
   Every call carries a fixed request ID, so a repeated call is recognized instead of done twice.

## Run it

```bash
# The original parcel is already on the truck, so the finished steps are undone
uv run poe demo

# A message that isn't about an order: a polite reply, and nothing is started
uv run poe demo not-an-order
uv run poe demo --prompt "What is the weather in Seattle this weekend?"

# The other ways the job can end
uv run poe demo happy-path
uv run poe demo lost-response
uv run poe demo compensation-failure
```
