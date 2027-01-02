# Changelog

All notable changes to Agentic Saga are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project intends to use
[Semantic Versioning](https://semver.org/spec/v2.0.0.html) after its first public release.

## [Unreleased]

Runs that were started on 0.2.0 carry on with this version. You do not have to let them finish
first. Two exceptions:

- A question that the agent is being asked at the moment the old worker stops still gets only its
  one try.
- A run that has not begun yet, and asks for more turns or tool calls than `saga.yaml` allows, now
  fails at the start. 0.2.0 would have run it.

Update your workers first, then the programs that start runs. A 0.2.0 worker cannot read a run that
was started by this version. Such a run waits until an updated worker picks it up. Don't let old and
new workers run side by side for long: a 0.2.0 worker still leaves out part of the receipts of the
steps it runs, and then a person may have to help with an undo.

### Fixed

- **A short problem with the agent no longer undoes good work.** In 0.2.0 the agent was asked only
  once for each step. One "too many requests", a dropped connection, a wrong argument, a crash or a
  deploy at that moment, and the finished steps were undone. Now the agent is asked again, with
  growing waits that add up to ten minutes. A step that only reads something is asked again in the
  same way. This does not hold yet for a step that changes something: it gets two requests, a second
  apart, as in 0.2.0. If both fail, or the first fails and the second is told "too many requests",
  the library asks your `reconcile`. When that finds nothing, a paid order is still refunded.
- **Work that is finished and checked stays finished.** When every step is done and its proof is
  fresh, the run ends as `succeeded_verified`, even if the agent then goes silent, uses up its turns
  or picks a step that is not allowed. The run's `guard_rejected` event says which of these it was.
  In 0.2.0 a paid order was refunded here. If you work without a proof, the steps stand only when
  none of them could be taken again. One parcel booked where three are allowed may be too few, so it
  is still undone.
- **A lost answer is looked up, even if the second request is turned down.** When a charge gets no
  answer, it is sent a second time. In 0.2.0 a "no" to this second request was taken for the whole
  truth, although the first one may have gone through. The customer was charged, and the run ended
  as if nothing had happened. Now the library asks your `reconcile` what became of it. The same goes
  for an undo.
- **Two people can answer at the same moment.** The first answer counts, the second person is told
  that the run has moved on, and the run carries on. In 0.2.0 both waited in vain and the run was
  stuck. A run that is stuck this way carries on as soon as a worker with this version runs it.
- **A run can no longer ask for more turns or tool calls than `saga.yaml` allows.** If it does, it
  fails at once, before any step, and the message names both numbers. In 0.2.0 these two limits had
  no effect on it.
- **An undo step gets the whole receipt.** What a step returned now reaches its undo step unchanged.
  In 0.2.0 a field whose name looks like a secret (`authorization_id`, `session_id`) was left out,
  and an undo step that needs it was never called. An empty receipt, or one that differs from the
  step's arguments (`USD` for `usd`), stopped the undo as well. Now the receipt counts, because it
  is what the provider said: if you ask for 12.00 and the provider takes 10.00, 10.00 is refunded,
  also when the receipt says `"10.00"` as text, or `USD` for your `usd`. If the undo step can't use
  what the receipt says, for example euros where it takes only dollars, nothing is sent and a person
  decides. A run that got stuck here carries on as soon as a worker with this version runs it. But
  what 0.2.0 left out is gone: if the undo step needs it, a person decides.
- **An undo step may use field names of its own (pydantic's `alias`),** also when the provider answers
  with `orderId` and your step says `order_id`. In 0.2.0 such an undo step was never called.
- **A long order number is not taken for a card number any more.** About one in ten 16-digit numbers
  passes the check for card numbers. In 0.2.0 such a run was refused at the start, or a step got
  `[REDACTED]` instead of the number. Now only the recording hides it.
- **The Flight Recorder shows long jobs.** In 0.2.0 `project_run_trace` raised an error for a small
  job with 30 steps. Now 99 steps work, and so does undoing them.
- **The live demo does not crash on a busy computer** when Temporal says "no poller seen", and it
  says what really happens: a script picks the steps, and after a lost answer the same request is
  sent a second time before the run asks what happened.
- **The docs now say what happens when something goes wrong.** They said that a lost reply is looked up
  before anything is sent again. In fact the same request is sent once more, with the same ID, and the
  lookup comes after that. So a provider that does not recognise the ID charges twice, or refunds
  twice. That also happens when a worker is killed or replaced in the middle of a step. See
  [When something goes wrong](docs/integration.md#when-something-goes-wrong).

### Added

- `SagaWorkflowInput.call_timeout_seconds` (default 60): how long one call to the agent or to a tool
  may take. Until now this was always 30 seconds.
- `SagaWorkflowInput.patience_seconds` (default 600): how long to keep asking when there is no
  answer. `0` means ask only once. That is stricter than 0.2.0, which tried a read twice: with `0`,
  one failed read of the proof undoes a paid order.
- `NoEffectConfirmed(reason=..., try_again=True)`: how an adapter says "nothing happened, the
  provider is only busy". The same request is sent again after a wait, and nothing is undone. This
  is about a first request. When the first one got no answer, "busy" to the second one does not say
  what became of it, and your `reconcile` is asked (see above).

### Changed

- **A model that does not answer can cost more.** One step can take up to 16 calls, and up to 32
  with the Pydantic AI driver when the model answers in plain text instead of picking a step. Your
  model provider may charge for each. It takes about ten minutes until the run gives up, or about 26
  when every call runs into its time limit.
- **A question that is asked again may use its share of tokens and time again.** `token_limit` and
  `elapsed_ms_limit` in `saga.yaml` are divided among the turns. Nobody adds up what a whole run has
  used. In one test, a model that kept answering in plain text used 11,322 output tokens with a
  `token_limit` of 4,000.
- **A provider that is busy for long makes the run's history longer.** Each wait adds 11 events:
  165 for one step at the default, about 15,900 if you set the patience to a whole day. Temporal
  allows 51,200 in one run.
- **Cancelling a run no longer undoes work that is finished and proven.** If the run is only waiting
  for the agent's last word, it now ends as `succeeded_verified`.
- **A run that is refused because of its limits has used up its `saga_id`.** Start it again under a
  new one.
- **A late or outdated answer from a person** is refused with the error type `HumanResolutionStale`
  and a text that says why. It was a `ValueError`. Once the run has closed, the refusal comes from
  Temporal itself: `workflow execution already completed`.
- **Receipts are kept as the provider gave them,** in Temporal's history and in the run's
  `compensations`. In 0.2.0 what looked like a secret was taken out first. So return what the undo
  step needs, and never a password, a key or a card number. To show a run to people, use
  `project_run_trace`, which hides them.
- **The agent can read long numbers now, and so can the company that runs your language model.** It
  may need an order number for its next step. This goes for the goal, for receipts and for what a
  step reads. In 0.2.0 a number that looks like a card number was hidden from them. So never return
  a real card number.
- **A field that looks like a secret now shows as `[REDACTED]`** in the run's events and in what the
  agent reads. It used to be left out.
- **An event without room for its arguments and receipt** says `"left_out": "too big to show"`. The
  undo step still gets all of it. In 0.2.0 a run got stuck when the two were more than 64 KB.

### Removed

- Helpers in `agentic_saga.contracts.outcomes` that nothing uses any more: `normalize_*`, `safe_*`,
  `*_is_safe` and the `SAFE_*` texts. `is_safe_outcome_correlation` stays.

### Known problems

- **A receipt that is too big counts as an error, although the customer has paid.** As in 0.2.0, the
  step is sent once more and its undo is never called. A receipt may have 64 KB and 4,096 values in
  all, 16 KB in one text, 256 entries in one list or object, and 16 levels. Return only what the undo
  needs.

## [0.2.0] - 2026-12-23

### Added

- **Four-layer customer order-concern flow (#74):** free-form concern intake that politely declines
  non-order prompts before starting a Workflow, Jev-via-OpenRouter step selection over only the
  currently eligible capabilities, durable Temporal state for the four-step replacement flow, and
  deterministic paired forward/undo tools. `uv run poe demo` now runs this flow by default, with
  happy-path, lost-response, compensation-failure, and non-order scenarios in the Flight Recorder.
- `CLAUDE.md` canonical engineering instructions and `## Under the hood (for developers)` source-layout overview in `README.md`.
- `.python-version` and `UV_PYTHON=3.13` in the Poe environment, so the documented local gate uses
  Python 3.13 on hosts that also provide 3.14, including nested `uv run` calls.
- Dagger runs the six-test packaged-wheel Playwright suite after installing the built wheel in a
  clean venv, including the 2,000 ms fresh-navigation p95 budget, and reports the measured p95 for
  each Python lane.
- The scheduled Dagger security audit now audits the Dagger module's own `.dagger/uv.lock`
  environment in addition to the root Python exports and npm dependencies.

### Changed

- The package now declares Python `>=3.12,<3.14`, matching the runtimes the release wheelhouse and
  CI matrix support.
- Upgraded the evaluated optional dependencies: `pydantic-ai-slim[openrouter]` 2.84.0,
  `typesafe-sdk` 0.7.6, and `openrouter` 1.3.351; the lock also moves `temporalio` 1.38.0. The
  pinned dependency notices were updated with them.
- The Flight Recorder's current-boundary and operations documentation now describe the packaged
  browser gate and the Dagger-lock audit that CI actually runs.

### Fixed

- **The Flight Recorder no longer contradicts itself after a human resolves an uncertain undo.**
  `human_resolved` evidence now upgrades the matching unresolved compensation step to complete in
  the flow projection, so a resolved order matches the `Safely undone` header and its confirmed
  undo count instead of still showing `Checking…`.
- **The documented local gate works on a host whose default Python is 3.14.** The project-level
  Python pin and Poe environment keep the nested `uv run` calls on 3.13, avoiding the
  release-contract failure caused by a host-Python `.venv`.

### Security

- Merged dependency and security fixes after `v0.1.0`: `opentelemetry-api` 1.45.2 in the root and
  Dagger locks (#75, #76), `vite` 8.3.7 for GHSA-p4f5-76q4-ffq7 (#79), `filelock` 4.3.0 in the
  Dagger lock for its open advisories (#80), and `parse5` 8.1.1 for GHSA-wp8c-jm64-5g84 (#82).
- Scheduled Dependabot version updates were disabled (#81) in favor of reviewed, explicit
  dependency changes.

## [0.1.0] - 2026-11-10

### Fixed

- **The claimed success guarantee is now described accurately.** `proof_for_success` defaults to
  `False`, so an effect with no declared proof read can finish as `SUCCEEDED_VERIFIED` on its own
  successful call. The README and architecture now say the fresh-check guarantee applies to steps
  that declare `proof_for_success`, rather than implying every saga always proves its result.
- **`THIRD_PARTY_NOTICES.md` names the pinned optional dependencies again:** pydantic-ai-slim
  2.54.0, typesafe-sdk 0.7.2, openrouter 1.3.35 (the notice lagged at 2.45.0 / 0.7.0 / 1.2.1 while
  those files ship in every wheel and sdist).

### Added

- `uv run poe demo`: one command that starts a throwaway local Temporal server, runs a checkout
  saga with a scripted agent (no API key), and shows it live in the Flight Recorder as each step
  runs, fails, and is undone.
- `examples/quickstart/trip.py`: the smallest complete program using the library, with a test, and
  a README section cut from it verbatim.
- `docs/integration.md`: how to use the library in your own app. `QUICKSTART.md` now points to it.
- A four-scenario recorder catalog with stable outcome summaries, explicit agent provenance,
  replay status, and `python -m examples.ecommerce.run all --open` for fresh local runs.
- Automatic recording refresh, reconnect status, and page updates when a rebuilt UI is served.
- Evidence-checked use-case pass indicators and a labeled story table with per-event results.
- Temporal Python SDK integration as the sole durable Saga engine.
- One deterministic Workflow for tool eligibility, prerequisites, budgets, success proof,
  reverse compensation, and verified human recovery.
- Typed Activities for bounded agent decisions, business tools, reconciliation, and application-
  authenticated human authorization.
- Stable operation identities for provider idempotency and lost-response reconciliation.
- Four Temporal `pytest-bdd` scenarios covering verified success, automatic compensation,
  one-effect lost-response recovery, and a human-required compensation outcome.
- Pydantic AI with a pinned OpenRouter tool-calling route for optional agentic decisions.
- Optional TypeSafe AI Jev and OpenRouter Decisions adapters for bounded selection among
  application-built candidates.
- Jev through OpenRouter is now the documented default decision engine (one
  `OPENROUTER_API_KEY` shared with the Pydantic AI planner), with a runnable example that a test
  executes; the direct TypeSafe route is documented as the alternative.
- `agentic_saga.agents.failures.classify_http_status`: one HTTP status classifier shared by the
  Jev, OpenRouter Decisions, and Pydantic AI adapters, pinned by characterization tests.
- Public `saga.yaml` context manifests with bounded parsing, registered-name validation, catalog
  digests, budgets, safety guidance, and example paths.
- An accessible Flight Recorder that replays four redacted ecommerce traces with a perceptible
  forward and rollback animation.
- Interactive Archify architecture documentation, exact-package release checks, and Dagger CI.

### Changed

- Rewrote the README to the portfolio template: a plain-language tagline (now also the package
  description), a runnable 60-second example with real output, and the previous content below
  the fold. The `Development Status` classifier is now Beta, and the source archive ships
  `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, and `CITATION.cff` so every README link resolves.
- Renamed the Archify spec to `docs/architecture/runtime.architecture.json`, the portfolio
  convention.
- Compensation no longer records a hardcoded invariant result. The Workflow previously appended
  a `compensation_verified` event claiming `obligations_reversed` passed without evaluating
  anything, and the Flight Recorder showed it as a valid proof. It now records
  `compensation_completed` (the compensated operation IDs, newest first, and the target status)
  with no `all_passed`/`verified` claim, and traces no longer carry a compensation `TraceProof`.
  Legacy `compensation_verified` events project as `compensation_completed` with the claims
  stripped. The Flight Recorder verifies a compensated run from each undo step's own confirmed
  outcome instead. The event is workflow-local state (no Temporal command), so existing
  histories replay without a patch; the regenerated `business-failure` trace changed accordingly.
- Documented manifest `checks` as declared agent-context labels that the runtime does not
  evaluate, alongside the gates it does enforce; marked `TerminalRequirement`, `HumanDecision`,
  `AuthorizedToolCall`, and `ToolDescriptor.policy_constraints` as reserved and not enforced; and
  stated that traces and receipts are hash-checked but unsigned.
- Replaced the Pydantic Deep wrapper with a bare Pydantic AI `Agent`: the adapter had disabled
  every deep-agent capability, so the dependency is dropped and `DeepAgentsDriver` is now
  `PydanticAIDriver` in `agentic_saga.agents.pydanticai`.
- Replaced custom prerequisite traversal with Python's `graphlib` cycle validation and removed
  unused agent helpers and obsolete ecommerce test models.
- Limited the model surface to currently eligible forward business tools plus
  `finish_saga(succeeded_verified)` when deterministic proof permits it.
- Assigned reconciliation, compensation order, escalation, and final state exclusively to the
  Temporal Workflow.
- Made ecommerce a standalone example of the generic library rather than domain logic in core.
- Documented distinct test, local-development, and production Temporal modes.

### Fixed

- Failed compensation now waits for verified human resolution instead of claiming successful
  recovery with unresolved obligations.
- Trace projection distinguishes confirmed no-effect failures, uncertain outcomes, and reads.
- The ecommerce human-review wait accommodates real Temporal retry timing.
- Declared Workflow history public/redacted by default; private production payloads require an
  application-configured encryption codec, external KMS, and least-privilege Namespace access.

### Removed

- The unpublished custom SQLite store, append-only ledger, dispatcher, lease/fence coordinator,
  crash-recovery runtime, backup/restore layer, and compatibility surface.
- Agent-controlled `begin_compensation`, rollback tools, non-success finish targets, and
  `escalate_to_human` proposals.
- Stale design plans and tests for the retired runtime. There is no dual-write path or migration
  promise for prototype local databases.

No package has been published from this cutover. A release requires a clean exact-commit gate,
matching hosted Dagger evidence, and a separate explicit publication decision.
