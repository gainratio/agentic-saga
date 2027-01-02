"""A tiny shop for tests that need the real Activities: two steps, their undos, and a ledger.

The ledger is a file, so a Worker in another process can write to it and then be killed. Run as a
script, this module is such a Worker. Its agent never answers once the order is paid:

    python -m tests.support.shop HOST:PORT TASK_QUEUE LEDGER
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from temporalio import activity
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from agentic_saga.contracts.actions import AgentProposal, Finish, ToolCall
from agentic_saga.contracts.common import Reversibility
from agentic_saga.contracts.outcomes import (
    EffectConfirmed,
    EffectOutcome,
    ReconcileUnsupported,
    ReconciliationOutcome,
)
from agentic_saga.contracts.runtime import (
    AgentDriver,
    ExecutionBudget,
    SagaGoal,
    SagaObservation,
    ToolDescriptor,
)
from agentic_saga.contracts.tools import (
    EffectAdapter,
    EffectContext,
    EffectToolDefinition,
    ReconcileContext,
    ToolCapabilities,
    ToolRegistry,
)
from agentic_saga.temporal import (
    HumanResolutionVerificationRequest,
    HumanResolutionVerificationResult,
    SagaWorkflowInput,
    TemporalActivities,
    WorkflowTool,
    connect_local_client,
)
from agentic_saga.temporal.worker import saga_workflow_runner
from agentic_saga.temporal.workflow import HUMAN_RESOLUTION_ACTIVITY, AgenticSagaWorkflow

BUDGET = ExecutionBudget(
    turn_limit=5, tool_call_limit=2, elapsed_ms_limit=60_000, token_limit=1_000
)
THINKING = "thinking"


class Order(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    order_id: str


@dataclass(frozen=True)
class Ledger:
    path: Path

    def write(self, line: str) -> None:
        with self.path.open("a") as ledger:
            ledger.write(f"{line}\n")

    def lines(self) -> list[str]:
        return self.path.read_text().splitlines() if self.path.exists() else []


class NoLookup:
    async def reconcile(self, command: object, context: ReconcileContext) -> ReconciliationOutcome:
        return ReconcileUnsupported(reason="this shop keeps no list to look things up in")


@dataclass(frozen=True)
class Till(NoLookup):
    """Do the work, write it in the ledger and say so."""

    name: str
    ledger: Ledger

    async def execute(self, command: Order, context: EffectContext) -> EffectOutcome:
        self.ledger.write(self.name)
        return EffectConfirmed(receipt={"order_id": command.order_id, "by": self.name})


@dataclass(frozen=True)
class Agent:
    """Charge, ship, finish. A stuck one never answers again once the order is paid."""

    ledger: Ledger
    stuck: bool = False

    async def next_action(
        self, observation: SagaObservation, available_tools: Sequence[ToolDescriptor]
    ) -> AgentProposal:
        names = [tool.name for tool in available_tools]
        if self.stuck and "charge" not in names:
            self.ledger.write(THINKING)
            await asyncio.Event().wait()
        proposal_id = f"proposal_{observation.saga_seq:08d}"
        if not names:
            return Finish(
                proposal_id=proposal_id,
                based_on_saga_seq=observation.saga_seq,
                rationale="Paid and shipped.",
                target_status="succeeded_verified",
            )
        return ToolCall(
            proposal_id=proposal_id,
            based_on_saga_seq=observation.saga_seq,
            tool_name=names[0],
            arguments=observation.goal.context,
            rationale="Take the next step.",
        )


@activity.defn(name=HUMAN_RESOLUTION_ACTIVITY)
async def _anyone_may_decide(
    request: HumanResolutionVerificationRequest,
) -> HumanResolutionVerificationResult:
    return HumanResolutionVerificationResult.accepted(
        trusted_actor="shopkeeper", authorization_id=request.authorization_reference
    )


@asynccontextmanager
async def shop_temporal() -> AsyncIterator[Client]:
    """Start a Temporal server for one test. It skips waiting times instead of sitting them out."""
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter
    ) as environment:
        yield environment.client


def shop_worker(
    client: Client, task_queue: str, agent: AgentDriver, registry: ToolRegistry
) -> Worker:
    activities = TemporalActivities(agent, registry, BUDGET)
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[AgenticSagaWorkflow],
        activities=[
            activities.decide,
            activities.execute_tool,
            activities.reconcile,
            _anyone_may_decide,
        ],
        workflow_runner=saga_workflow_runner(),
        # Without a cache the run is replayed from its history at every step, and another Worker
        # can take it over. The test server never takes a cached run away from a dead Worker.
        max_cached_workflows=0,
    )


def shop_order(
    saga_id: str,
    *,
    order_id: str = "order_1",
    max_tool_calls: int = BUDGET.tool_call_limit,
    call_timeout_seconds: int = 60,
) -> SagaWorkflowInput:
    return SagaWorkflowInput(
        saga_id=saga_id,
        goal=SagaGoal(
            goal_id="sell_one_order",
            text="Charge the order, then ship it.",
            context={"order_id": order_id},
        ),
        tools=(
            WorkflowTool(name="charge", kind="effect", compensation_tool="refund"),
            WorkflowTool(
                name="ship", kind="effect", compensation_tool="recall", prerequisites=("charge",)
            ),
        ),
        max_agent_turns=BUDGET.turn_limit,
        max_tool_calls=max_tool_calls,
        call_timeout_seconds=call_timeout_seconds,
        require_terminal_proof=False,
    )


def honest_shop(ledger: Ledger) -> ToolRegistry:
    return ToolRegistry(
        (
            shop_step("charge", Order, Till("charge", ledger), undo="refund"),
            shop_step("ship", Order, Till("ship", ledger), undo="recall"),
            shop_step("refund", Order, Till("refund", ledger)),
            shop_step("recall", Order, Till("recall", ledger)),
        )
    )


def shop_step[CommandT: BaseModel](
    name: str,
    input_model: type[CommandT],
    adapter: EffectAdapter[CommandT],
    *,
    undo: str | None = None,
) -> EffectToolDefinition[CommandT]:
    return EffectToolDefinition(
        name=name,
        definition_version="shop-v1",
        command_schema_version="shop-v1",
        input_model=input_model,
        adapter=adapter,
        capabilities=ToolCapabilities(
            reconciliation_supported=False,
            cancellation_supported=False,
            fencing_supported=False,
            reversibility=Reversibility.SEMANTIC if undo else Reversibility.IRREVERSIBLE,
            partial_effects_possible=False,
        ),
        compensate_with=undo,
        description=f"Shop step: {name}.",
    )


async def _serve(target: str, task_queue: str, ledger: str) -> None:
    client = await connect_local_client(target)
    book = Ledger(Path(ledger))
    await shop_worker(client, task_queue, Agent(book, stuck=True), honest_shop(book)).run()


if __name__ == "__main__":
    asyncio.run(_serve(*sys.argv[1:]))
