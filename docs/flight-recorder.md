# Saga Flight Recorder

The Flight Recorder is the browser page that shows what a job did, step by step. This guide covers
watching a live run, replaying saved runs, and what each part of the page means. The page only
shows recordings. It never calls an AI model, runs a step, or changes a job, and it is served on
your own machine at `127.0.0.1`.

## Watch a live run

```bash
uv run poe demo
```

This is the demo from the README. `examples/order_concern/live.py` starts a throwaway local
Temporal server (`WorkflowEnvironment.start_local()`, downloaded on first use), runs one
customer-support saga with a scripted agent and simulated providers, and serves the recorder while
the workflow is still running. `uv run poe demo-checkout` does the same for the checkout example
(`examples/ecommerce/live.py`). Each time the workflow records new events, the script writes a fresh
trace under a new file name and then points `traces/index.json` at it, with `"live": true` in the
index. When the browser sees `live`, it checks every second instead of every three and shows a
plain-language page meant for anyone, not only developers (`src/components/live-explainer.tsx`): one
question as the title, two sentences on why the tool exists, a "Right now" caption that says what is
happening and why, each step in everyday words ("Book an express courier", "Cancel the express
courier"), and a plain summary at the end. The wording lives in `src/story/plain-live-story.ts`, and
a test fails if words like "saga", "workflow" or "compensation" reach that view. The full developer
recorder is folded under
**Technical details for developers**; its header reads "Agentic Saga · live run" and shows
**Running** or **Undoing earlier steps** until the outcome is recorded.

Pass a scenario name to watch another case, `--step-delay SECONDS` to change the simulated
provider latency (default 1.5), `--temporal-address HOST:PORT` to use a server you already run,
and `--no-open` to print the URL without opening a browser.

## Replay the packaged recordings

```bash
uv run --no-dev agentic-saga demo --scenario business-failure --open
```

The first dependency installation may access a package registry. The demo itself needs no
credential, model, or external runtime service. It materializes all four distribution-bound traces,
prints and flushes the actual loopback URL, waits for Ctrl-C, closes the server, and removes its
temporary site. `--scenario` selects the initial recording; all scenarios remain available in the
page. Omit `--open` when you want only the URL. The CLI explains that only the web server remains
active, and the page identifies the recordings as scripted without JEV or model calls.

With a local Temporal server running, `uv run python -m examples.ecommerce.run all --open` executes
all four scenarios and serves their fresh results. The compensation-failure example includes
simulated authorized human resolution and ends with verified rollback; the packaged recording
stops at human review to demonstrate that unresolved state.

The browser checks the catalog every three seconds and shows its last successful check. New
recordings replace older results automatically; unchanged recordings preserve your scenario and
replay position. If the server becomes unavailable, the last loaded recording stays visible with
a reconnecting status. Changes to the served JavaScript or CSS trigger an automatic page reload.
The CLI serves current packaged UI assets, so a frontend build followed by `assets:sync` is visible
without restarting the recorder server. An older tab without update detection needs one reload
to load this capability. These checks read available recordings; they do not execute new workflows.

Frontend contributors can run the source workbench and its complete browser proof:

```bash
cd web/flight-recorder
npx --yes pnpm@11.5.0 install --frozen-lockfile
npx --yes pnpm@11.5.0 gate
```

## What the first screen proves

The top strip names the scenario and its recorded outcome independently of the replay cursor,
with separate order and recovery results. Replay controls identify paused, playing, and completed
playback; **Show outcome** returns to the final recorded event. Built-in
ecommerce traces also show the business flow: check stock, reserve the item, charge payment,
arrange delivery, and verify the order. If a later step fails, a separate lane shows cancel,
refund, and release progress in the safe reverse order. This business view is enabled by explicit
catalog metadata; generic trace catalogs continue to receive the generic recorder.

The use-case summary validates all four ecommerce recordings and shows green checks only when
recorded evidence satisfies the scenario's expected safety behavior. This is separate from order
success: a rejected order can pass its recovery scenario. The bundled uncertain-refund example
can pass its safe-stop check while still requiring human review; the fresh resolved example must
also prove the matching human resolution and completed recovery. Checks remain stable during
replay and are recalculated when a recording changes. Missing or unreadable evidence is not passed.

The story is a table with **Step**, **Action**, **Responsible**, **Result**, and **Evidence** columns.
Results describe each event (completed, failed, uncertain, verified, or recorded), rather than
repeating historical workflow states. Later recovery does not rewrite an earlier failed check.

The trajectory lists stored runs. The center board keeps every durable event in history order across
Agent, Workflow guard, Effect + repair, and Proof lanes. The right inspector shows only recorded,
redacted evidence.

Select a signal with a pointer or keyboard. The board isolates all recorded events connected by
the same forward or compensation operation IDs. Every signal stays readable; visible `chain` and
`other` tags distinguish related from unrelated evidence without relying on color or dimming.
Amber dashed signals mark agent-originated activity, including the proposal lifecycle; blue is
deterministic authority/effects, the reverse arrow is compensation, teal is proof, and red plus text
marks a stop or human escalation.

`Agent proposes → Policy decides → Saga acts → Invariants prove`

## Replay and inspect

The first render shows the recorded outcome and never starts playback. Choose **Watch from start**
to return to the first event and begin immediately. One new event appears every 700 milliseconds so
a person can follow the forward work and reverse-order recovery. Use Previous, Next, Restart, or
Play for direct control; Left/Right, Home, and Space provide the same controls when focus is outside
an interactive element. Replay pauses at reconciliation, rejection, compensation, proof, and
human-review landmarks. With reduced motion enabled, automatic playback is disabled and manual
stepping remains available. Changing evidence views pauses playback; changing runs starts a fresh
local replay at that run’s recorded outcome.

This is a dynamic replay of captured evidence, not a claim that the backend is executing live. The
event projection reads only events at or before the visible cursor. The separately labeled
recorded outcome remains visible as context while the business flow and evidence show the selected
point in history.

- **Story** translates recorded event types into fixed plain-language descriptions.
- **Ledger** filters only safe identifiers and receipt references, and renders at most 25 rows per
  page. It never searches payloads or structured rationale.
- **Proof** binds each rule to its exact invariant event, version, sequence, and target state.
  A compensated run instead shows the Workflow's `compensation_completed` record and counts an
  undo step only when its own compensation outcome is confirmed; that record is not an invariant
  proof. `HUMAN_REQUIRED` is a quiescent stop, not terminal proof.

The selected event, replay cursor, and view are local browser state. Changing runs resets them
predictably; the recorder does not create stale URL deep links. Flight Path and Story cap their DOM
at the latest 200 visible events, while the source trace remains available through bounded replay.

In version 0.2.0 a long job is too big to show. With the small trip example, 25 steps fit and 30
don't: `project_run_trace` raises `JsonPayloadError`. The job itself runs, and undoes its steps, as
usual.

## Trust boundary

The browser accepts the current snake_case `RunTrace` contract projected from Temporal Workflow
state. The locked
`lossless-json` parser has no transitive dependencies and preserves numeric meaning across Python
and JavaScript. Python-generated hash goldens cover floats, exponent boundaries, negative zero,
and large integers. Strict validation rejects extra or missing fields, unsupported versions,
non-UTC or noncontiguous evidence, broken
status/time/identity chains, impossible calendar values, proof-source mismatches, evidence-hash
mismatches, and oversized, deep, cyclic, or excessively numerous values. UTC ordering uses exact
fractional units rather than millisecond browser dates. It does not synthesize an accepted-proposal
event.

The generic index accepts at most 100 unique runs. Each trace reference is one lowercase JSON file
name: absolute paths, dot segments, encoded traversal, backslashes, URL schemes, queries, and
fragments cannot match. The repository bounds streamed index and trace bodies before parsing and
verifies the trace SHA-256 from the index first. This digest detects corruption; it is not
authenticity against an attacker who can replace both the index and trace.

The package-resource materializer anchors every destination component through POSIX directory
descriptors, claims a fresh destination exclusively, bounds static/trace/index bytes, validates the
completed site, and never overwrites a competitor. The server binds only loopback, accepts GET/HEAD,
bounds paths, headers, and files, rejects symlinked content and unknown MIME, and sends a restrictive
CSP plus no-store, no-referrer, nosniff, and frame-denial headers. This protects against untrusted
data and accidental path races inside the cooperative same-user boundary; it is not a hostile
same-user filesystem sandbox.

The exact server boundary is `127.0.0.1` plus `GET` and `HEAD` only. A request must carry exactly
`Host: 127.0.0.1:<actual-port>`. `Origin` may be absent; when present, it must equal that exact
loopback origin. `Sec-Fetch-Site` may also be absent; when present, it must be `same-origin` or
`none`. At most eight handlers run concurrently, and an accepted connection has one second to
finish its request headers. Paths are capped at 240 characters, requests at 40 headers and 16 KiB
of header name/value bytes, and served files at 8 MiB. These controls are not authentication; root
or another hostile process with the same UID is outside the boundary.

Materialization requires POSIX descriptor operations, writes into a newly claimed destination, and
allows at most 200 static files and 32 MiB of static content. It never overwrites an existing
destination. Local-filesystem behavior, directory access, ACLs, same-UID mutation, retention, and
cleanup remain operator responsibilities.

Only redacted inputs, outputs, receipts, structured rationale, authority, state, and causal IDs are
displayed. Private chain-of-thought is neither expected nor rendered. The default Temporal
converter accepts only public/redacted Workflow payloads; private production history requires an
application-configured encryption codec and namespace access controls. Built-in credential and
payment-secret rules are only a floor, so applications must explicitly classify every ordinary PII
field they admit. Browser validation is defense in depth, not a secret scrubber. Generic JSON
fields entering the Python contract are capped at depth 16, 4,096 nodes, 256 items per container,
16 KiB per UTF-8 string, and 64 KiB encoded.

## Rebuild the real fixtures

The four catalog traces come from the real Temporal ecommerce Workflow with deterministic example
inputs. Regenerate the traces and their index digests from the repository root:

```bash
uv run python -m examples.ecommerce.export_flight_recorder
uv run pytest tests/integration/examples/test_flight_recorder_fixtures.py -q
```

The checked-in paths cover verified success, a lost response reconciled under the same stable
operation identity, verified compensation, and an unverifiable compensation that stops at
`HUMAN_REQUIRED`.

## Current boundary

V0.2 ships the source workbench, bundled static assets, four generated redacted traces, a
strict package-resource loader, exclusive materialization, loopback serving, the `agentic-saga demo`
entry point, a guided ecommerce flow, user-controlled Story/Ledger/Proof replay, keyboard and
reduced-motion behavior, responsive 320px layouts, and source plus packaged-wheel browser gates.
Dagger installs the built wheel in a clean venv, runs the six-test packaged-wheel Playwright suite
with its 2,000 ms fresh-navigation p95 budget, and reports the measured p95 for each Python lane.
Every release candidate requires a clean exact-commit measurement and matching hosted CI evidence.

It is not a live monitor, workflow editor, operations control plane, general web API, hosted
service, or authenticity system. It shows captured evidence only. See the
[operations and release contract](operations.md) for privacy, local exposure, retention, cleanup,
resource limits, and measurement evidence.
