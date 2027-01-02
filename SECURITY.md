# Security policy

In short: Temporal keeps a copy of everything that goes into a step and everything that comes out,
and anyone who can open your Temporal namespace can read it. So never put passwords, keys, or private
customer data in there as they are. If a job needs private data, [encrypt it](#encrypt-private-data)
before it reaches Temporal, with keys from your own key management service (KMS), and limit who can
open the namespace. When a person has to decide something, your app must check who they are first.

## Supported version

Security support covers the newest version, `0.2.x`.

## Report a vulnerability

Email [harish.seshadri@gmail.com](mailto:harish.seshadri@gmail.com). Do not open a public issue for
a suspected vulnerability. We aim to acknowledge a report within 72 hours.

Include the affected version or commit, reproduction steps, and sanitized logs. Never send an API
key, access token, raw prompt, private receipt, or unredacted customer payload.

## Security boundary

Agentic Saga provides typed orchestration rules on top of Temporal. It does not sandbox installed
Python code, make an external API transactional, or turn at-least-once Activity execution into
universal exactly-once delivery.

Treat agent decisions, provider responses, Workflow history, human-resolution requests, manifest
YAML, trace JSON, CLI arguments, and loopback HTTP requests as untrusted. Application Activities,
tool adapters, and agent drivers run with the Worker's process authority. Isolate hostile or
third-party code in a separate process, container, account, or service.

## Public-safe payload contract

Temporal Event History can contain Workflow inputs, Activity inputs and results, failure details,
and Update arguments. Search Attributes and Memos have their own visibility paths. Assume all of
them are durable records.

The built-in `connect_client` helper and Pydantic data converter are for public-safe payloads:

- use opaque business identifiers instead of names, emails, addresses, or account numbers;
- store references to secrets and documents, not the secret or document itself;
- resolve provider credentials inside Activities from a secret manager;
- reduce provider receipts to the minimum fields needed for reconciliation or compensation;
- turn raw exceptions into bounded, typed, non-sensitive failures before they leave an Activity;
- never put secrets or sensitive data in Search Attributes; and
- apply the same minimization to logs, traces, Queries, and the Flight Recorder.

Redaction is defense in depth for projections. It does not erase values already written to
Temporal history. It hides passwords, keys, and tokens from the agent, but not long numbers, because
the agent may need an order number. So a card number in a goal or a receipt reaches the company that
runs your language model. Version 0.2.0 hides it from them.

## Encrypt private data

With the library's own `connect_local_client` and `connect_cloud_client`, Temporal stores everything
as it is. If a job needs private data, connect with Temporal's own `Client` and give it a
Payload Codec. That is the piece of code that encrypts what goes to Temporal and decrypts what comes
back:

```python
import dataclasses

from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter

client = await Client.connect(
    "localhost:7233",  # Temporal Cloud also needs namespace=, api_key= and tls=True
    data_converter=dataclasses.replace(pydantic_data_converter, payload_codec=MyCodec()),
)
```

`MyCodec` is the part you write. You can start from
[Temporal's sample](https://github.com/temporalio/samples-python/tree/main/encryption), but don't
keep the test key that is in it. Use this client everywhere: for `build_worker`, for `start_saga`,
and where your app reads a job or sends an approval. The `saga_id` is not encrypted, so never put a
name in it.

Keep the keys in an external KMS and change them on a schedule. Keep each old key for as long as
Temporal keeps a job that was encrypted with it. Temporal's
[data handling guide](https://docs.temporal.io/develop/python/data-handling) has the details.

Encryption doesn't decide who may open the namespace. For real use you also need:

- a dedicated Temporal Namespace with least-privilege roles for Workers, Clients, operators, and
  visibility users;
- namespace-scoped API keys or mTLS identities, stored outside Workflow history;
- retention matched to deletion and legal obligations;
- audit-log monitoring and credential rotation; and
- a separately secured Codec Server only if authorized operators need decrypted payloads in the
  Temporal Web UI.

Temporal documents Namespace isolation, scoped authentication, roles, and client-side encryption
in its [Cloud security model](https://docs.temporal.io/evaluate/cloud/security). Self-hosted
operators must provide equivalent authentication, authorization, encryption, audit, backup, and
network controls.

## Model and OpenRouter boundary

Ordinary tests and the recorded demo make no model call. A live model path is opt-in.

```bash
cp .env.example .env
chmod 600 .env
# Edit .env and set OPENROUTER_API_KEY to your own key.
```

`.env` is ignored by Git; `.env.example` contains no secret. Never put `OPENROUTER_API_KEY` in a
manifest, Workflow input, Activity argument, trace, log, or test fixture. The library does not
enforce provider spend. Configure provider-side budget and rate limits before a live run.

## Activity delivery and external effects

A provider can complete an effect although its response gets lost. The library asks the provider what
happened before it sends anything again. Version 0.2.0 sends every failed step once more first, with
the same operation ID, so a provider that doesn't recognize a repeated ID can charge or refund twice.
With any version, a computer that freezes during a step and wakes up minutes later may send that step
a second time. Only a provider that recognizes the ID is safe from that.

Every side-effecting tool needs that stable ID as its idempotency key, a typed receipt, a
reconciliation that gives the provider's own answer, and its own timeout, shorter than the 60 seconds
a step may take (30 in version 0.2.0). Report "no effect" as final only when you are sure. The
[integration guide](docs/integration.md#when-something-goes-wrong) says what happens when a step or an
undo fails.

## Human actions

A Workflow Query is read-only. A human decision enters through a typed, validated Workflow Update.
The surrounding application must authenticate the person, authorize access to that Saga, bind the
decision to the current event sequence and operation, and reject stale or replayed decisions. If two
decisions arrive at once, the first counts and the second is refused. In version 0.2.0 the second one
jams the job ([how to free it](docs/operations.md#two-approvals-at-once)). Temporal messaging is not
the application's identity provider.

## Workflow safety

Workflow code must remain deterministic. Network calls, filesystem access, model calls, secret
lookups, and provider I/O belong in Activities. Replay representative production histories before
deploying changed Workflow code, and use a compatible Worker/versioning strategy for retained
executions.

## Local Flight Recorder

The Flight Recorder is a loopback-only, read-only viewer, not an authenticated multi-user service.
It binds to `127.0.0.1` and serves packaged, redacted evidence. Same-user or root access is outside
its boundary. Exported traces persist until the operator deletes every copy.

Traces and receipts are unsigned. Trace validation checks internal consistency and content hashes,
not authorship: anyone who can edit a trace file can rewrite it into another valid trace.

Read the [operations contract](docs/operations.md) and
[Temporal safety contract](docs/temporal-safety-contract.md) before production use.
