# Run Agentic Saga for real

In short: for real use you need a real Temporal service, either Temporal Cloud or one you run
yourself. You also run the workers, the processes that carry out the steps. Give every step a way to
look up whether it happened. Finished steps are undone automatically, last one first. A job waits for
a person when nobody can tell whether a step happened, or when an undo doesn't get done.

This page is for the people who keep it running. It says what Agentic Saga takes care of, what
Temporal takes care of, and what is left to you. Before you go live, also read
[When something goes wrong](integration.md#when-something-goes-wrong). It says what happens when a
step, an undo, a worker, or the AI fails, and what the library can't do yet.

## Runtime modes

| Environment | Mode | What it means |
| --- | --- | --- |
| Production | Temporal Cloud or a production-ready self-hosted Temporal Service | Externally operated durable service; application-owned Workers run Workflow and Activity code. |
| Local development | `temporal server start-dev` | Disposable local service and Web UI; convenient, not production. |
| Integration tests | `WorkflowEnvironment.start_time_skipping()` | Isolated test-server process with virtual time; test-only. |
| Unit tests | No Temporal service | Test schemas, policies, ordering, and pure decision logic directly. |

Temporal's official [production guide](https://docs.temporal.io/production-deployment) makes the
same production/local distinction. Its
[Python testing guide](https://docs.temporal.io/develop/python/best-practices/testing-suite)
documents time skipping and history replay.

## Responsibility boundary

Agentic Saga owns:

- typed goals, observations, proposals, tools, receipts, and outcomes;
- deterministic eligibility and decision validation;
- the bounded agent-decision Activity;
- mapping forward effects to compensation tools;
- reverse compensation order and terminal proof rules;
- reconciliation contracts and human-escalation policy; and
- the redacted Flight Recorder projection.

Temporal owns:

- durable Event History and Workflow state recovery;
- task delivery, timers, retries, timeouts, and Worker coordination;
- long waits for external or human input;
- Queries and Updates; and
- replay and safe Worker rollout mechanisms.

There is no compatibility path or second runtime.

## Deterministic Workflow, bounded agent

The Workflow decides only from recorded state and Temporal APIs. It does not call a model, provider,
filesystem, secret manager, or wall clock directly. Those operations run as Activities.

The agent-decision Activity receives a public observation, the currently eligible tool schemas,
and a bounded execution budget. The agent proposes; it does not execute. The Workflow accepts only
a current, typed, eligible proposal.

## Effect-delivery contract

An Activity that changes something runs at most once for each request the Workflow sends: Temporal
doesn't retry it. A timeout can occur after the provider accepted an operation but before the Worker
recorded the response. So the Workflow asks the adapter's `reconcile` before it sends anything again,
with the same operation ID. Temporal durability alone cannot make a payment, reservation, booking, or
email exactly once.

Every side-effecting adapter must provide:

1. a stable idempotency key for the logical operation;
2. a typed receipt containing the provider reference needed to compensate;
3. reconciliation by that stable identity;
4. its own timeout, shorter than the 60 seconds the Workflow allows a step (30 in v0.2.0); and
5. a clear answer when the provider refuses a command (`NoEffectConfirmed`), instead of an error.

If the provider proves success, the job continues from the confirmed receipt. If it finds nothing, and
still finds nothing 60 seconds after the response got lost, the Workflow sends the request again. If
the outcome stays unknown for about ten minutes, the job waits for a person. Version 0.2.0 works
differently: see the [changelog](../CHANGELOG.md).

## When a job waits for a person

When the goal can't be reached any more, the Workflow automatically compensates confirmed effects in
reverse dependency order. In plain words: it undoes the finished steps, last one first. That is how a
job normally fails, and nobody has to do anything.

A job waits for a person, as `human_required`, in two cases:

- **Nobody can tell whether a step or an undo happened.** Your `reconcile` gave no clear answer for
  about ten minutes, or the service can't look anything up.
- **An undo doesn't get done.** The service has refused it for about ten minutes, or the undo can't use
  what the step returned.

The job stays open until somebody has decided, however long that takes, and `handle.result()` waits
as long. Nothing else is done or undone meanwhile.

### Find the jobs that wait

Nothing tells you by itself, so look every few minutes. A Worker has to be running, because it is the
Worker that answers:

```python
from agentic_saga.temporal import get_saga_handle, query_saga_state

open_jobs = "WorkflowType = 'agentic_saga.workflow' AND ExecutionStatus = 'Running'"
async for job in client.list_workflows(open_jobs):
    state = await query_saga_state(get_saga_handle(client, job.id))
    if state.status == "human_required":
        print(job.id, state.human_required_reason)
```

### Answer a job that waits

Look the step up at the service, for example on your payment service's own page. Then tell the job
what you found:

```python
from agentic_saga.temporal import (
    HumanCompensationResolution,
    get_saga_handle,
    query_saga_state,
    resolve_human_compensation,
)

handle = get_saga_handle(client, saga_id)
state = await query_saga_state(handle)
question = state.events[-1].details  # Also has the "tool_name" and the "reason_code".
answer = HumanCompensationResolution(
    operation_id=question["operation_id"],
    based_on_event_seq=len(state.events),
    authorization_reference=reference,
    decision="happened",
    receipt={"refunded_by_hand": "yes"},
)
await resolve_human_compensation(handle, answer)
```

| `decision` | What it says | What the job does |
| --- | --- | --- |
| `"happened"` | It happened, or you did it by hand. Needs a `receipt`: for a step, with what its undo needs | Goes on from there. This is the default |
| `"did_not_happen"` | It did not happen | Asks your `reconcile` one last time. If that doesn't know better, sends it again |
| `"try_again"` | You don't know either, or the service works again | Keeps trying for another ten minutes |
| `"give_up"` | It did not happen, and it shouldn't be tried again. Only for a step, not for an undo | Asks one last time. Then undoes the finished steps, and this one too if it did happen |

Your app makes the `reference` after it has checked who is approving. It has to start with `authz_`,
followed by 16 to 128 letters, digits, `_` or `-`. The Workflow then calls the sign-off function you
gave to `build_worker`, and that function decides whether the reference is good for this decision. The
demo has a working one: `verify_support_lead_resolution` in
[`examples/order_concern/demo.py`](../examples/order_concern/demo.py).

- A Query returns a read-only view of the job. That is what `query_saga_state` uses.
- A validated Update binds the decision to one step or undo, and to the job as the person saw it. That
  is what `resolve_human_compensation` sends. If the job has moved on since then, the decision is
  refused.
- A decision your sign-off function doesn't accept is refused too, and the job keeps waiting.
- Version 0.2.0 waits only for an undo, and the only decision is that it happened. When a step's result
  stays unknown there, or the agent fails before anything was done, the job ends as `human_required`
  and no Update can resume it. Look the step up at the provider and settle it there.

### Two approvals at once

The first one counts. The second is refused with the error type `HumanResolutionStale`, and the job
carries on. Show that person the new state of the job.

**Version 0.2.0 can't do this yet.** There, a second approval that arrives while the first is still
being checked, such as a double click, jams the job. Its state can't be read any more. So disable the
button after the first click, and let one person answer.

To free a jammed job, give it a Worker from the `main` branch: the job then carries on by itself. If
you can't do that, take the job back to just before the first approval. This uses the
[Temporal CLI](https://docs.temporal.io/cli), and `ID` is the `saga_id`:

1. List what happened with `temporal workflow show --workflow-id ID`.
2. Find the first of the two approvals. Its line says `WorkflowExecutionUpdateAccepted`. Then find the
   nearest `WorkflowTaskCompleted` above it. `N` is the number of that line.
3. Take the job back:

   ```bash
   temporal workflow reset --workflow-id ID --event-id N \
     --reapply-exclude Update --reason "two approvals"
   ```

4. Approve once.

If your server isn't on this machine, add `--address` and `--namespace` to both commands. If the next
undo had already been sent, it is sent again with the same ID.

## Privacy and data handling

Temporal keeps what goes into a step and what comes out, and the library's own clients don't encrypt
it. Anyone who can search the Namespace can also see Search Attributes. So put in only what others may
see: IDs that say nothing about a person, and the few facts that a step needs. Keep credentials, access
tokens, private documents, and raw errors from a service out of it.

If a job needs private data, encrypt it on every Client and Worker, with keys from an external KMS.
[Encrypt private data](../SECURITY.md#encrypt-private-data) shows how. Keep each old key for as long
as Temporal keeps a job that was encrypted with it. Give each Worker and each person only the rights
they need in the Namespace. See Temporal's
[Cloud security model](https://docs.temporal.io/evaluate/cloud/security).

Do not put sensitive values in Search Attributes. Secure any Codec Server separately; access to
the Temporal Web UI is not permission to decrypt private business payloads.

## Production runbook

1. **Provision Temporal.** Choose Temporal Cloud or operate a production-ready self-hosted service.
   Create a dedicated Namespace, retention policy, scoped identities, network controls, audit
   export, backup policy, and alerts.
2. **Deploy compatible Workers.** Pin the application artifact and task queue. Replay representative
   retained histories before rollout. Use Temporal's supported Worker/versioning strategy when a
   change would alter Workflow commands. Update the Workers first, then the programs that start jobs.
   You can replace a Worker at any time: the next one asks the agent again, and looks up a step that
   was under way. In v0.2.0 that can undo the finished steps, or send one a second time, so deploy it
   when few jobs are running.
3. **Inject secrets into Activities.** Resolve OpenRouter and provider credentials from the
   deployment secret manager. Never pass them through Workflow history.
4. **Observe.** Alert on failed Activities, compensation failures, every job at `human_required` (it
   waits until somebody decides), task-queue backlog, schedule-to-start latency, Workflow-task
   failures, and Namespace capacity.
5. **Recover provider ambiguity.** Look the step up at the provider by its operation ID. Never infer
   success from a missing response and never create a new idempotency key for the same logical effect.
6. **Resolve a human pause.** Show minimized evidence through a Query-backed application view.
   Authenticate, authorize, validate, and submit one decision through an Update. Never edit history
   or persistence directly.
7. **Rotate credentials and encryption keys.** Keep decryption compatibility for retained history;
   test recovery before retiring an old key.
8. **Delete data deliberately.** Apply Namespace retention and application deletion rules to
   Temporal history, exported traces, logs, provider data, backups, and external object references.
9. **Stop local tools.** `temporal server start-dev` and the Flight Recorder are disposable local
   processes. Do not expose them as production services.

## OpenRouter setup

```bash
cp .env.example .env
chmod 600 .env
# Edit .env and set OPENROUTER_API_KEY to your own key.
```

`.env` is ignored by Git. The committed template contains no secret. The host application chooses
whether to load it. Ordinary tests, the deterministic BDD example, release measurement, and the
recorded demo make no paid model call.

## Known limits

- External effects are not atomic with Temporal history.
- Exactly-once business behavior depends on provider idempotency and reconciliation.
- A human pause has no automatic recovery-time objective.
- Agentic Saga does not meter provider money or enforce account spend. An AI model that doesn't answer
  can be called up to 16 times for one step, or 32 times through Pydantic AI.
- A service that is away for long makes a job's history longer: 11 to 17 events for each wait, so up to
  260 in ten minutes. Temporal allows 51,200 events in one job.
- The Flight Recorder is loopback-only and not a multi-user operations console.
- The library does not operate Temporal or secure the host application's Activities.

See the [Temporal safety contract](temporal-safety-contract.md) for claim-to-test evidence.
