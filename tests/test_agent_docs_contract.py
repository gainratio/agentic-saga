"""Keep the decision-engine docs runnable: every documented import must exist.

The default Jev-through-OpenRouter example is executed as written and then runs a whole job on
Temporal's test server. So a renamed symbol, or an example that can't finish a job, breaks a test
here instead of silently rotting the docs.
"""

from __future__ import annotations

import ast
import re
import runpy
import textwrap
from collections.abc import Mapping
from importlib import import_module
from pathlib import Path
from typing import cast

import pytest
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from agentic_saga import SagaWorkflowInput, start_saga
from agentic_saga.agents import ChoiceAgentDriver
from agentic_saga.contracts.runtime import SagaStatus
from agentic_saga.contracts.tools import ToolRegistry
from agentic_saga.manifest import SagaContext
from agentic_saga.temporal import TemporalActivities, build_worker
from examples.order_concern.demo import build_workflow_input, verify_support_lead_resolution
from examples.order_concern.domain import DEFAULT_CONCERN_PROMPT

ROOT = Path(__file__).parents[1]
DOCS = ("docs/integration.md", "docs/agent-adapter.md", "docs/operations.md")
_TASK_QUEUE = "documented-example"
_DEFAULT_BUILDER = "build_openrouter_decisions_driver("
_OWNED_PACKAGES = ("agentic_saga", "examples")


def _python_blocks(path: str) -> list[str]:
    text = (ROOT / path).read_text(encoding="utf-8")
    fenced = re.findall(r"^( *)```python\n(.*?)^\1```", text, flags=re.DOTALL | re.MULTILINE)
    return [textwrap.dedent(body) for _, body in fenced]


def _documented_imports() -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for path in DOCS:
        for block in _python_blocks(path):
            found.extend(_owned_imports(path, block))
    return found


def _owned_imports(path: str, block: str) -> list[tuple[str, str, str]]:
    nodes = (node for node in ast.walk(ast.parse(block)) if isinstance(node, ast.ImportFrom))
    owned = (node for node in nodes if (node.module or "").startswith(_OWNED_PACKAGES))
    return [(path, node.module or "", alias.name) for node in owned for alias in node.names]


def _default_example() -> str:
    blocks = _python_blocks("docs/agent-adapter.md")
    return next(block for block in blocks if _DEFAULT_BUILDER in block)


def test_should_document_real_symbols_when_docs_import_from_this_project() -> None:
    # Given
    imports = _documented_imports()
    # When
    missing = [item for item in imports if not hasattr(import_module(item[1]), item[2])]
    # Then
    assert imports
    assert missing == []


@pytest.fixture
def example(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mapping[str, object]:
    """Run the documented default example as written and return what it defines."""
    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-a-secret")
    script = tmp_path / "default_jev_example.py"
    script.write_text(_default_example(), encoding="utf-8")
    return runpy.run_path(str(script), run_name="default_jev_example")


def test_should_build_default_jev_driver_when_the_documented_example_runs(
    example: Mapping[str, object],
) -> None:
    # When
    driver = example["driver"]
    # Then
    assert isinstance(driver, ChoiceAgentDriver)
    assert driver.provider_id == "openrouter-decisions"
    assert driver.model_route == ("typesafe/jev-1.13",)
    assert isinstance(example["activities"], TemporalActivities)


@pytest.mark.asyncio
@pytest.mark.temporal
async def test_should_finish_a_whole_job_when_the_documented_example_picks_the_steps(
    example: Mapping[str, object],
) -> None:
    # Given
    job = build_workflow_input(
        cast(ToolRegistry, example["registry"]),
        cast(SagaContext, example["context"]),
        "saga_documentedexample01",
        DEFAULT_CONCERN_PROMPT,
    )
    # When
    status = await _final_status(job, cast(TemporalActivities, example["activities"]))
    # Then
    assert status is SagaStatus.SUCCEEDED_VERIFIED


async def _final_status(job: SagaWorkflowInput, activities: TemporalActivities) -> SagaStatus:
    async with (
        await WorkflowEnvironment.start_time_skipping(
            data_converter=pydantic_data_converter
        ) as env,
        build_worker(
            env.client,
            task_queue=_TASK_QUEUE,
            activities=activities,
            human_resolution_activity=verify_support_lead_resolution,
        ),
    ):
        handle = await start_saga(env.client, job, task_queue=_TASK_QUEUE)
        return (await handle.result()).status


def test_should_name_jev_via_openrouter_as_default_when_the_guide_explains_engines() -> None:
    # Given
    guide = " ".join((ROOT / "docs/agent-adapter.md").read_text(encoding="utf-8").split())
    # Then
    assert "The default is **Jev through OpenRouter**" in guide
    assert "build_openrouter_decisions_driver" in guide
    assert "OPENROUTER_API_KEY" in guide
    assert "agentic_saga.decide" in guide
    assert "build_jev_driver" in guide
