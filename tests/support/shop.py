"""A tiny shop for tests that need the real Activities: two steps, their undos, and a ledger.

The ledger is a file, so a Worker in another process can write to it and then be killed. Run as a
script, this module is such a Worker. It gets stuck at one place, named last: ``agent`` never
answers once the order is paid, ``charge`` and ``refund`` do the work and never answer.

    python -m tests.support.shop HOST:PORT TASK_QUEUE LEDGER agent|charge|refund
"""

from __future__ import annotations

import asyncio
import sys
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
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
    NoEffectConfirmed,
    ReconcileEffectConfirmed,
    ReconcileNoEffectConfirmed,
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
type Lookup = Callable[[datetime], ReconciliationOutcome]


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
class StuckTill(Till):
    """Do the work and never answer. Whether it was done can be looked up in the ledger."""

    stuck: bool = False

    async def execute(self, command: Order, context: EffectContext) -> EffectOutcome:
        confirmed = await super().execute(command, context)
        if self.stuck:
            await asyncio.Event().wait()
        return confirmed

    async def reconcile(self, command: object, context: ReconcileContext) -> ReconciliationOutcome:
        if self.name in self.ledger.lines():
            return ReconcileEffectConfirmed(receipt={"by": self.name})
        return ReconcileNoEffectConfirmed(reason="not in the ledger")


class OutOfStock(NoLookup):
    async def execute(self, command: Order, context: EffectContext) -> EffectOutcome:
        return NoEffectConfirmed(reason="out of stock")


@dataclass
class BadProvider:
    """Take every request for a new one, as a provider does that knows no repeat keys.

    The answers to the first requests get lost: ``lost`` has an entry for each of them, the seconds
    until its work is done, or ``None`` if it never arrived. Later requests are answered. What was
    done can be looked up. ``lookups`` holds other answers to the first questions.
    """

    lost: tuple[int | None, ...] = ()
    lookups: deque[Lookup] = field(default_factory=deque)
    requests: list[datetime] = field(default_factory=list)
    questions: list[datetime] = field(default_factory=list)
    contexts: list[EffectContext] = field(default_factory=list)

    async def execute(self, command: Order, context: EffectContext) -> EffectOutcome:
        self.requests.append(activity.info().started_time)
        self.contexts.append(context)
        if len(self.requests) <= len(self.lost):
            raise ConnectionError("the answer got lost")
        return EffectConfirmed(receipt={"request": len(self.requests)})

    async def reconcile(self, command: Order, context: ReconcileContext) -> ReconciliationOutcome:
        self.questions.append(activity.info().started_time)
        if self.lookups:
            return self.lookups.popleft()(self.questions[-1])
        done = [number for number, at in self._done_at() if at <= self.questions[-1]]
        if done:
            return ReconcileEffectConfirmed(receipt={"request": done[0]})
        return ReconcileNoEffectConfirmed(reason="nothing found")

    def times_done(self) -> int:
        """Count how often the work is done in the end: the number on the customer's bill."""
        return len(self._done_at())

    def _done_at(self) -> list[tuple[int, datetime]]:
        seconds = (*self.lost, *[0] * len(self.requests))
        return [
            (number, came + timedelta(seconds=after))
            for number, (came, after) in enumerate(zip(self.requests, seconds, strict=False), 1)
            if after is not None
        ]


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


async def shop_temporal() -> WorkflowEnvironment:
    """Start a Temporal server for one test. It skips waiting times instead of sitting them out."""
    return await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter)


def shop_worker(
    client: Client, task_queue: str, agent: AgentDriver, registry: ToolRegistry
) -> Worker:
    return _worker(client, task_queue, [AgenticSagaWorkflow], _activities(agent, registry))


def shop_desk(client: Client, task_queue: str) -> Worker:
    """Look after the runs, and leave the work itself to ``shop_hands``."""
    return _worker(client, task_queue, [AgenticSagaWorkflow], [])


def shop_hands(
    client: Client, task_queue: str, agent: AgentDriver, registry: ToolRegistry
) -> Worker:
    return _worker(client, task_queue, [], _activities(agent, registry))


def _activities(agent: AgentDriver, registry: ToolRegistry) -> list[Callable[..., object]]:
    activities = TemporalActivities(agent, registry, BUDGET)
    return [
        activities.decide,
        activities.execute_tool,
        activities.reconcile,
        _anyone_may_decide,
    ]


def _worker(
    client: Client,
    task_queue: str,
    workflows: list[type],
    activities: list[Callable[..., object]],
) -> Worker:
    return Worker(
        client,
        task_queue=task_queue,
        workflows=workflows,
        activities=activities,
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
    patience_seconds: int = 600,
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
        patience_seconds=patience_seconds,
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


def stuck_shop(ledger: Ledger, *, stuck: str, ships: bool) -> ToolRegistry:
    """Build a shop where the ``stuck`` step does its work and never answers."""
    shipping = Till("ship", ledger) if ships else OutOfStock()
    return ToolRegistry(
        (
            shop_step(
                "charge", Order, StuckTill("charge", ledger, stuck == "charge"), undo="refund"
            ),
            shop_step("ship", Order, shipping, undo="recall"),
            shop_step("refund", Order, StuckTill("refund", ledger, stuck == "refund")),
            shop_step("recall", Order, Till("recall", ledger)),
        )
    )


def shop_step[CommandT: BaseModel](
    name: str,
    input_model: type[CommandT],
    adapter: EffectAdapter[CommandT],
    *,
    undo: str | None = None,
    remembers_repeats_for: int | None = None,
) -> EffectToolDefinition[CommandT]:
    return EffectToolDefinition(
        name=name,
        definition_version="shop-v1",
        command_schema_version="shop-v1",
        input_model=input_model,
        adapter=adapter,
        capabilities=ToolCapabilities(
            idempotency_retention_seconds=remembers_repeats_for,
            reconciliation_supported=False,
            cancellation_supported=False,
            fencing_supported=False,
            reversibility=Reversibility.SEMANTIC if undo else Reversibility.IRREVERSIBLE,
            partial_effects_possible=False,
        ),
        compensate_with=undo,
        description=f"Shop step: {name}.",
    )


async def _serve(target: str, task_queue: str, ledger: str, stuck: str) -> None:
    client = await connect_local_client(target)
    book = Ledger(Path(ledger))
    shop = stuck_shop(book, stuck=stuck, ships=stuck != "refund")
    await shop_worker(client, task_queue, Agent(book, stuck=stuck == "agent"), shop).run()


if __name__ == "__main__":
    asyncio.run(_serve(*sys.argv[1:]))
