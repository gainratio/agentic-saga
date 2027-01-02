# Describe the job in `saga.yaml`

`saga.yaml` is a file that describes the job for an AI model: the goal, the names of the steps it may
use, advice on staying safe, how many turns to plan for, and a few short examples. Put nothing private
in there.

**How much of it the model sees depends on how you connect the model.** A model connected through
Pydantic AI gets the whole file on every turn. Jev doesn't. Jev sees the goal you set on the job
(`SagaGoal`), what earlier steps sent and got back, the steps allowed now, and the choices your app
lists. So if you use Jev, write your advice into the `criteria` of each choice. Either way, the file
must name every step the model may be offered, and it limits how long the model may take to answer.

The file can't start a step, set the order, or undo anything. Your code and the Temporal Workflow do
that. The `checks` in it are only names, and nothing runs them (see
[What `checks` does and does not do](#what-checks-does-and-does-not-do)).

## Why keep this in a file?

A model picks better steps when the goal, the rules, and a few examples are spelled out. In a small
YAML file, the people who know the business can read and correct them without touching the code.

The split is intentional:

| Concern | Source of truth |
| --- | --- |
| Objective, guidance, examples | `saga.yaml` |
| Tool schemas and provider adapters | application code |
| Eligibility, prerequisites, proof, compensation | deterministic Temporal Workflow |
| The job's limits on turns and tool calls | `SagaWorkflowInput` |
| Durable history, retries, recovery, timers | Temporal Service |
| One next forward choice | agent adapter |

## Full shape

```yaml
schema_version: "1.0"
name: ticket_booking
version: "1.0"
objective: Book the requested itinerary or restore a verified safe state.
instructions:
  - Inspect authoritative availability before proposing an effect.
  - Choose exactly one currently eligible forward tool.
success_criteria:
  - Exactly one acceptable ticket is issued and its payment is confirmed.
autonomy:
  mode: guarded
  instructions:
    - Never guess when provider evidence is ambiguous.
budgets:
  turn_limit: 18
  tool_call_limit: 14
  elapsed_ms_limit: 120000
  token_limit: 10000
tools:
  catalog_sha256: "<digest of the selected registered descriptors>"
  allowed:
    - search_itineraries
    - hold_itinerary
    - charge_payment
    - issue_ticket
checks:
  policy:
    - fare_within_limit
    - traveler_authorized
  success:
    - payment_captured
    - ticket_issued
  compensation:
    - hold_released
    - payment_refunded
  clean_abort:
    - no_active_booking
escalation:
  conditions:
    - Compensation remains unresolved after safe retries and reconciliation.
  instructions:
    - Present redacted evidence to an authorized operator.
example_paths:
  - name: ticket issue fails after payment
    kind: compensation_path
    narrative:
      - The agent proposes forward actions from fresh evidence.
      - Failed final proof makes the Workflow compensate confirmed effects in reverse order.
```

Compensation tools may be included in the catalog digest because they are registered capabilities,
but the Workflow never advertises them as forward agent choices. The Workflow invokes the paired
compensation when recovery is required.

## What `checks` does and does not do

`checks` lists **declared labels**, not executable checks. Loading validates only that every
name is unique, sorted, and present in the `policy_checks` / `invariant_checks` inventories you
pass to `load_saga_context`; the labels then appear in `context.agent_context`, where a model
connected through Pydantic AI can read them. Nothing in the runtime evaluates `policy`,
`success`, `compensation`, or `clean_abort`, and no trace or receipt records a result for them.

The gates the Workflow **does** enforce are configured on each `WorkflowTool` and in the
Workflow itself:

| Enforced gate | Where | Effect |
| --- | --- | --- |
| `proof_for_success` | `WorkflowTool` | A read tool whose receipt must report `verified: true` before success |
| Proof freshness | Workflow | Any later effect clears recorded proof; the proof read must run again |
| `required_for_success` | `WorkflowTool` | The tool must have succeeded before success can be finished |
| `prerequisites` | `WorkflowTool` | A tool is advertised only after its prerequisite tools succeeded |
| `max_calls` | `WorkflowTool` | How often one tool may be called |
| `max_agent_turns` and `max_tool_calls` | `SagaWorkflowInput` | Turn and call limits for the whole job |
| Finish gate | Workflow | `finish_saga(succeeded_verified)` is offered only when all of the above hold |

A failed or missing proof starts reverse compensation. When the last journaled compensation
succeeds, the Workflow records a `compensation_completed` event: a statement that the
compensations ran newest-first, each with its own recorded outcome. It is not an invariant
result, and it is not a proof that the `compensation` labels hold.

## Load and validate it

Register tools and the names of your checks in application code, then load the manifest against
those exact inventories. The check inventories exist only to catch typos and drift in the declared
labels; registering a name does not make the runtime evaluate it:

```python
from pathlib import Path

from agentic_saga import SagaManifest, load_saga_context

selected_tools = (
    "charge_payment",
    "hold_itinerary",
    "issue_ticket",
    "search_itineraries",
)
digest = SagaManifest.tool_catalog_sha256(tool_registry, selected_tools)

context = load_saga_context(
    Path("saga.yaml"),
    registry=tool_registry,
    policy_checks=("fare_within_limit", "traveler_authorized"),
    invariant_checks=(
        "hold_released",
        "no_active_booking",
        "payment_captured",
        "payment_refunded",
        "ticket_issued",
    ),
)
```

Pin `digest` as `tools.catalog_sha256`. Loading fails if a selected descriptor changes without a
manifest update. `context.agent_context` is deterministic public JSON for the decision adapter,
`context.tool_descriptors` contains the validated schemas, and `context.budget` is the bounded
planning budget used by the Temporal Activities.

The executable ecommerce manifest is at
[`examples/ecommerce/saga.yaml`](../examples/ecommerce/saga.yaml). The independent
[`examples/ticket-booking/saga.yaml`](../examples/ticket-booking/saga.yaml) shows that the format is
not commerce-specific.

## How examples guide the agent

Example paths teach a decision pattern; they do not create branches. A useful compensation example
says:

```text
1. Use fresh provider evidence for the next eligible forward choice.
2. If final proof fails, stop proposing forward mutations.
3. Let the Workflow compensate the confirmed effects.
4. Require a verified human only if automatic recovery remains unresolved.
```

Do not teach the model to call rollback tools, choose compensation order, declare an unresolved
outcome safe, or self-authorize a human resolution. Those are deterministic responsibilities.

## Budgets

All four manifest budgets are positive and bounded:

- `turn_limit`: the agent decisions you plan for;
- `tool_call_limit`: the business-tool calls you plan for across the Saga;
- `elapsed_ms_limit`: divided by `turn_limit`, the longest the model may take for one turn; and
- `token_limit`: divided by `turn_limit`, the most output tokens a model connected through Pydantic AI
  may use in one turn.

These numbers are shown to the agent. A job that asks for more turns or tool calls than the first two
allow fails before its first step. So copy them over, as both examples do:

```python
max_agent_turns=context.budget.turn_limit,
max_tool_calls=context.budget.tool_call_limit,
```

In 0.2.0 these two don't stop a job. The other two are shares for one turn. Nobody adds up what a whole
job has used, and a question that is asked again may use its share again.

Provider account spend limits and end-to-end Workflow timeouts remain application and infrastructure
responsibilities.

## Fail-closed loading

The loader rejects duplicate keys, unknown YAML tags, aliases or cycles, multiple documents,
missing or extra fields, unknown tool/check names, descriptor-digest drift, credential-shaped
content, and oversized or deeply nested input.

Limits are 64 KiB of YAML, depth 16, and 4,096 nodes. Generic JSON boundaries also cap depth,
nodes, container size, string length, and encoded size.

The manifest is public by contract. Never put credentials, names, email addresses, phone numbers,
postal addresses, account identifiers, receipts, or provider data in it. Pattern checks are defense
in depth, not a general personal-data detector.

## What is left out on purpose

`saga.yaml` has no conditions, no branches, and no fixed order of steps. It has no place for Python
code, for passwords, or for the settings of a service.

- To let the model do something new, register another step in your code.
- To tell the model more, edit this file.
- What may run, and what gets undone, is decided in code.
