# Temporal safety contract

This page lists the exact rules the library keeps, and the test behind each one. It is written for
developers who know Temporal.

In short: the agent can only pick from the steps allowed right now. The Temporal Workflow checks the
pick, records it, runs the step as an Activity, and undoes finished steps in reverse order. It waits
for a person when nobody can tell whether a step happened, or when an undo doesn't get done. Your app
has to check who that person is.
[When something goes wrong](integration.md#when-something-goes-wrong) says what happens when a step,
an undo, a worker, or the AI fails, and what the library can't do yet.

## Exact v0.2 claims

Agentic Saga provides:

- one deterministic Temporal Workflow for Saga control flow;
- typed and bounded Workflow, Activity, Query, and Update contracts;
- a bounded agent-decision Activity;
- deterministic tool eligibility and proposal validation;
- a stable operation identity, and at most one execution of an effect for each request;
- after a lost answer, reconciliation before anything is sent again or undone;
- reverse-order compensation for confirmed effects;
- authenticated, sequence-bound human resolution; and
- a redacted, domain-neutral trace projection.

It does not provide universal exactly-once effects, atomic commit across Temporal and an external
provider, a sandbox for installed code, automatic resolution of an opaque provider outcome, or a
production Temporal Service.

## Workflow versus Activities

Workflow code is deterministic. It can inspect its recorded state and use Temporal Workflow APIs.
It cannot perform network or filesystem I/O, call a model, read secrets, use unmanaged randomness,
or depend on wall-clock time.

Activities own all I/O:

- the agent-decision Activity calls a deterministic driver or model adapter;
- tool Activities call business providers;
- reconciliation Activities ask providers what happened; and
- the human-verification Activity validates an authorization reference through application-owned
  identity and policy systems.

The model proposes an action. It never receives an executable provider adapter, Temporal Client,
credential, idempotency key, or human authorization token.

## State machine

```mermaid
flowchart TD
    F["forward work"] -->|"when final proof succeeds"| S["succeeded_verified"]
    F -->|"when the goal becomes unreachable"| C["compensation in reverse dependency order"]
    F -->|"when it does, and nothing was done"| A["aborted_clean"]
    F -->|"when a step's result stays unknown"| H["human_required, waiting"]
    H -->|"when a person has decided about the step"| F
    C -->|"when every journaled undo has a confirmed outcome"| CV["compensated_verified"]
    C -->|"when an undo doesn't get done"| H
    H -->|"when a person has decided about the undo"| C
```

A confirmed outcome is a provider receipt, a reconciliation that confirms the undo, or a verified
human resolution. `compensated_verified` rests on those per-step outcomes; the
`compensation_completed` event that precedes it records that the journaled compensations ran in
reverse order and is not an invariant evaluation.

An ordinary business failure does not require a human. The Workflow compensates automatically. It
waits for a human when its patience (ten minutes by default) was not enough to learn whether a step
happened, or to get an undo done. `human_required` always means that the Workflow is open and waits.
Version 0.2.0 also closed Workflows as `human_required`, and nothing can resume those.

## At-least-once boundary

Temporal delivers an effect Activity at most once for each request, but the Workflow may send a
request again. The Activity request carries stable Saga, tool, and operation identity. A provider
adapter must treat the same identity plus the same command as the same logical effect and reject
identity reuse with a different command.

A successful effect returns a typed receipt. If an Activity fails or its reply is lost, the Workflow
reconciles before it does anything else. Reconciliation can establish that:

- the effect occurred, so the job continues with the receipt;
- no effect occurred, so the same request is sent again with the same identity; or
- the result remains unknown, so the Workflow asks again with growing waits, and then waits for a
  person.

"I found nothing" proves that no effect occurred only when it is still the answer 60 seconds after the
reply got lost, or when the adapter marks it as `final`. A "no" to a repeated request says nothing
about the first one, so the Workflow reconciles again.

The same rules hold for a compensation. The difference is that a compensation is owed until it is
done: a refusal doesn't end it, and it can't be given up.

## Human boundary

`query_saga_state` reads the durable typed state and cannot mutate it.
`resolve_human_compensation` submits a typed Workflow Update.

Before an Update is accepted, the application-owned verifier must authenticate the person,
authorize access to the Saga, and bind the decision to the unresolved operation. The Workflow
rejects stale event sequences and state-incompatible decisions. An accepted decision is recorded
in history and resumes the Workflow. If two arrive at once, the first counts and the second is refused.
In version 0.2.0 the second one jams the Workflow
([how to free it](operations.md#two-approvals-at-once)).

## Data boundary

The default contracts are public-safe. Workflow inputs, Activity inputs/results, failures, and
Update values may remain in Temporal history for the Namespace retention period. Use opaque IDs and
minimum necessary facts. Never include credentials, authorization tokens, raw private documents,
or unbounded provider errors.

Private production payloads require the same client-side encrypted Data Converter/Payload Codec on
all Clients and Workers, keys managed in an external KMS, and least-privilege Namespace access.
Search Attributes must remain non-sensitive. See [Security](../SECURITY.md).

## Runtime modes

- Production: Temporal Cloud or a production-ready self-hosted Temporal Service.
- Local development: `temporal server start-dev` with its disposable local Web UI.
- Integration tests: `WorkflowEnvironment.start_time_skipping()` only.
- Pure unit tests: no service.

The test server is not an in-process production database and must never be presented as one.

## Executable evidence

| Claim | Evidence |
| --- | --- |
| Workflow determinism and typed state | `tests/integration/temporal/test_saga_workflow.py` |
| Compensation journal and reverse order | `tests/unit/temporal/test_journal.py` and `tests/integration/temporal/test_saga_workflow.py` |
| Activity identity and retry behavior | `tests/unit/temporal/test_activities.py` |
| Typed client Query and Update operations | `tests/unit/temporal/test_client.py` |
| Worker registration and sandbox | `tests/unit/temporal/test_worker.py` |
| Happy path, compensation, lost response, and human pause | `tests/bdd/features/ecommerce_saga.feature` and `tests/bdd/steps/test_ecommerce_saga.py` |
| Lost answers, killed Workers, and every decision a person can make | `tests/integration/temporal/test_lost_answers.py` |
| Replay of Workflows that version 0.2.0 started | `tests/integration/temporal/test_stored_histories.py` |
| Generic trace projection | `tests/unit/temporal/test_trace.py` |
| Public API and removal of retired runtime | `tests/test_public_api.py` and `tests/test_repository_contract.py` |

Run the Python and Temporal evidence gate:

```bash
uv run poe gate
```

The gate includes `pytest -m temporal --force-enable-socket`. Its release-contract tests verify that
Temporal is a runtime dependency, retired runtime packages are absent, and the installed-artifact
checks fail closed. Run `uv run poe release-candidate` from a clean exact commit to build and install
the real wheel before making a release claim.

## Replay and versioning contract

Workflow histories are durable compatibility inputs. Before a production rollout:

1. export representative recent open and closed histories for every affected task queue;
2. replay them against the candidate Workflow code;
3. fail CI on nondeterminism;
4. use a compatible Worker/versioning or patching strategy for changed control flow; and
5. retain old code and encryption keys while retained histories still need them.

Temporal's [Python testing guide](https://docs.temporal.io/develop/python/best-practices/testing-suite)
documents time-skipping tests and history replay.

## Supported imports

The root package exposes the curated typed client and contract surface: `SagaGoal`,
`SagaWorkflowInput`, `WorkflowState`, `WorkflowTool`, `start_saga`, `get_saga_handle`,
`query_saga_state`, and `resolve_human_compensation`, plus the manifest contracts and related typed
results.

The `agentic_saga.temporal` package additionally exposes what you need to connect your app:
`TemporalActivities`, `build_worker`, `connect_local_client`, `connect_cloud_client`,
`TemporalCloudConfig`, and `project_run_trace`. The compatibility name `connect_client` is
local-development only and rejects remote targets.

Advanced pre-1.0 module paths are not compatibility promises merely because repository code can
import them.

## Deliberate clean break

The unpublished pre-1.0 durability implementation and its compatibility APIs were removed.
Temporal is the sole durability engine. There is no dual write, migration utility, or fallback
runtime.

See [Operations](operations.md) for deployment, privacy, monitoring, and incident handling, and
[PROVENANCE.md](../PROVENANCE.md) for how a release is checked.
