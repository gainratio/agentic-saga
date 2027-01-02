from __future__ import annotations

import re
from pathlib import Path
from typing import TypeAliasType, get_args

from agentic_saga import SagaWorkflowInput, temporal
from agentic_saga.contracts import common
from agentic_saga.contracts.outcomes import EffectOutcome, ReconciliationOutcome
from agentic_saga.temporal import delivery
from agentic_saga.temporal.contracts import ResolutionDecision
from agentic_saga.temporal.patience import growing_waits

ROOT = Path(__file__).parents[1]
PUBLIC_RELEASE_DOCS = (
    "README.md",
    "docs/integration.md",
    "CHANGELOG.md",
    "PROVENANCE.md",
    "SECURITY.md",
    "docs/agent-adapter.md",
    "docs/flight-recorder.md",
    "docs/operations.md",
    "docs/temporal-safety-contract.md",
)
_RETIRED = (
    "compose_runtime",
    "SagaRuntime",
    "SQLiteKernelStore",
    "agentic_saga.kernel",
    "agentic_saga.storage",
)


def _read(path: str) -> str:
    return (ROOT / path).read_text()


def _normalized(path: str) -> str:
    return " ".join(_read(path).split())


def test_public_release_docs_exist_and_hide_internal_work_status() -> None:
    for path in PUBLIC_RELEASE_DOCS:
        assert "Task " not in _read(path), path


def test_reader_paths_describe_only_the_temporal_runtime() -> None:
    for path in ("README.md", "docs/integration.md"):
        text = _read(path)
        assert "Temporal" in text, path
        assert not any(value in text for value in _RETIRED), path


def test_integration_guide_runs_the_canonical_temporal_bdd_in_one_command() -> None:
    guide = _read("docs/integration.md")

    assert (
        "uv run pytest -q -m temporal --force-enable-socket tests/bdd/steps/test_ecommerce_saga.py"
    ) in guide
    assert "WorkflowEnvironment.start_time_skipping()" in guide
    assert "temporal server start-dev" in guide
    assert "Temporal Cloud" in guide
    assert "production-ready self-hosted Temporal Service" in guide


def test_integration_guide_explains_agent_compensation_and_human_boundary() -> None:
    guide = _read("docs/integration.md")

    required = (
        "agent is the planner, not the transaction engine",
        "cancel fulfillment -> refund payment -> release inventory",
        "reconciles the same operation",
        "stale and unauthorized Updates are rejected",
    )
    assert all(value in guide for value in required)


def test_integration_guide_names_every_answer_a_step_can_give() -> None:
    guide = _read("docs/integration.md")
    answers = (*_answers(EffectOutcome), *_answers(ReconciliationOutcome))

    assert len(answers) == 9
    assert [name for name in answers if f"`{name}" not in guide] == []


def test_integration_guide_names_the_limits_of_a_receipt() -> None:
    assert (common._MAX_JSON_ENCODED_BYTES, common._MAX_JSON_NODES) == (64 * 1024, 4_096)
    assert (common._MAX_JSON_STRING_BYTES, common._MAX_JSON_CONTAINER_ITEMS) == (16 * 1024, 256)
    assert common._MAX_JSON_DEPTH == 16

    limits = (
        "64 KB and 4,096 values in all, 16 KB in one text, 256 entries in one list or object, "
        "and 16 levels"
    )
    assert limits in _normalized("docs/integration.md")
    assert limits in _normalized("CHANGELOG.md")


def _answers(outcome: TypeAliasType) -> tuple[str, ...]:
    union, *_ = get_args(outcome.__value__)
    return tuple(answer.__name__ for answer in get_args(union))


def test_temporal_safety_contract_names_the_public_functions() -> None:
    contract = _read("docs/temporal-safety-contract.md")
    required = (
        "TemporalActivities",
        "build_worker",
        "connect_client",
        "project_run_trace",
        "query_saga_state",
        "resolve_human_compensation",
    )
    assert all(value in contract for value in required)
    assert all(hasattr(temporal, value) for value in required)


def test_temporal_safety_contract_maps_claims_to_existing_evidence() -> None:
    contract = _read("docs/temporal-safety-contract.md")
    paths = re.findall(r"`((?:tests/)[^`]+\.py)`", contract)

    assert paths
    assert all((ROOT / path).is_file() for path in paths)


def test_operations_freezes_delivery_and_human_resolution_boundaries() -> None:
    operations = _normalized("docs/operations.md")
    required = (
        "runs at most once for each request",
        "stable idempotency key",
        "asks the adapter's `reconcile` before it sends anything again",
        "automatically compensates confirmed effects in reverse dependency order",
        "A Query returns a read-only",
        "A validated Update binds the decision",
    )
    assert all(value in operations for value in required)


def test_operations_names_every_decision_a_person_can_make() -> None:
    operations = _read("docs/operations.md")
    decisions = get_args(ResolutionDecision.__value__)

    assert len(decisions) == 4
    assert [name for name in decisions if f'`"{name}"`' not in operations] == []


def test_docs_promise_the_retries_and_the_time_limit_the_workflow_uses() -> None:
    settings = SagaWorkflowInput.model_fields
    assert settings["call_timeout_seconds"].default == 60
    assert settings["patience_seconds"].default == 600
    assert list(growing_waits(600)) == [1, 2, 4, 8, 16, 32, *[60] * 9]
    assert delivery._STILL_AT_WORK_SECONDS == 60

    readme = _normalized("README.md")
    guide = _normalized("docs/integration.md")
    assert "asks the service what happened before it sends the step again" in readme
    assert "If the AI doesn't answer, it is asked again for ten minutes" in readme
    assert "That can be 16 paid calls" in readme
    assert "It can't run a step longer than 60 seconds" in readme
    assert "believed only when it is still the answer 60 seconds after the reply got lost" in guide
    assert "after 1, 2, 4, 8, 16, and 32 seconds, and then once a minute" in guide
    assert "up to 16 calls for one step" in guide
    assert "takes longer than 60 seconds" in guide


def test_security_requires_encryption_kms_and_namespace_access_for_private_data() -> None:
    security = _read("SECURITY.md")
    required = (
        "public-safe payloads",
        "Payload Codec",
        "external KMS",
        "least-privilege roles",
        "namespace-scoped API keys or mTLS identities",
    )
    assert all(value in security for value in required)


def test_openrouter_setup_uses_only_the_secret_free_template() -> None:
    for path in ("docs/integration.md", "SECURITY.md", "docs/operations.md"):
        text = _read(path)
        assert "cp .env.example .env" in text, path
        assert "OPENROUTER_API_KEY to your own key" in text, path
        assert not re.search(r"OPENROUTER_API_KEY=[A-Za-z0-9_-]{12,}", text), path


def test_release_docs_separate_deterministic_proof_from_live_model_quality() -> None:
    provenance = _normalized("PROVENANCE.md")
    operations = _normalized("docs/operations.md")

    assert "Model-quality evidence is not release-correctness evidence" in provenance
    assert "Ordinary tests" in operations
    assert "make no paid model call" in operations


def test_owned_document_links_resolve() -> None:
    paths = (
        "docs/ARCHITECTURE.md",
        "docs/integration.md",
        "docs/agent-adapter.md",
        "docs/context-manifest.md",
        "SECURITY.md",
        "PROVENANCE.md",
        "docs/operations.md",
        "docs/temporal-safety-contract.md",
        "examples/order_concern/README.md",
    )
    for path in paths:
        _assert_relative_links_resolve(ROOT / path)


def _assert_relative_links_resolve(path: Path) -> None:
    links = re.findall(r"\[[^]]*\]\(([^)]+)\)", path.read_text())
    relative = (link.split("#", 1)[0] for link in links if not _external(link))
    assert all((path.parent / link).exists() for link in relative), path


def _external(link: str) -> bool:
    return link.startswith(("http://", "https://", "mailto:", "#"))
