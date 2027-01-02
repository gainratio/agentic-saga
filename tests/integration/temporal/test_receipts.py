"""What a step returned is what its undo gets. Everybody else sees it without the secrets."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import pytest
from pydantic import BaseModel, ConfigDict

from agentic_saga.contracts.actions import AgentProposal
from agentic_saga.contracts.common import (
    JsonObject,
    SerializableJson,
    thaw_json_object,
)
from agentic_saga.contracts.outcomes import (
    EffectConfirmed,
    EffectOutcome,
    NoEffectConfirmed,
    OutcomeUnknown,
    ReconcileEffectConfirmed,
    ReconciliationOutcome,
)
from agentic_saga.contracts.runtime import SagaObservation, SagaStatus, ToolDescriptor
from agentic_saga.contracts.tools import (
    EffectAdapter,
    EffectContext,
    ReconcileContext,
    ToolRegistry,
)
from agentic_saga.temporal import WorkflowState, project_run_trace, start_saga
from tests.support.shop import (
    Agent,
    Ledger,
    NoLookup,
    Order,
    shop_order,
    shop_step,
    shop_temporal,
    shop_worker,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.temporal]
# Sixteen digits that pass the check of a card number, as one reference in ten does.
LONG_NUMBER = 1234567812345670


class Refund(BaseModel):
    """Everything an undo could ask for. What nobody sent stays empty."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    order_id: str
    authorization_id: str | None = None
    session_id: str | None = None
    charge_id: int | None = None


@dataclass(frozen=True)
class Charges(NoLookup):
    receipt: JsonObject

    async def execute(self, command: Order, context: EffectContext) -> EffectOutcome:
        return EffectConfirmed(receipt=self.receipt)


class NothingLeftToShip(NoLookup):
    async def execute(self, command: Order, context: EffectContext) -> EffectOutcome:
        return NoEffectConfirmed(reason="out of stock")


@dataclass
class Refunds(NoLookup):
    """Remember each refund and the receipt that came with it."""

    calls: list[tuple[Refund, dict[str, SerializableJson]]] = field(default_factory=list)

    async def execute(self, command: Refund, context: EffectContext) -> EffectOutcome:
        (receipt,) = context.forward_receipts
        self.calls.append((command, thaw_json_object(receipt)))
        return EffectConfirmed(receipt={})


@dataclass
class AnswersGetLost:
    """Do the work, but only a look-up says so, and returns the receipt."""

    receipt: JsonObject
    asked_about: list[BaseModel] = field(default_factory=list)

    async def execute(self, command: BaseModel, context: EffectContext) -> EffectOutcome:
        return OutcomeUnknown(correlation="no reply")

    async def reconcile(
        self, command: BaseModel, context: ReconcileContext
    ) -> ReconciliationOutcome:
        self.asked_about.append(command)
        return ReconcileEffectConfirmed(receipt=self.receipt)


@dataclass
class CuriousAgent:
    """Take the next step, and remember every word it was shown."""

    agent: Agent
    shown: str = ""

    async def next_action(
        self, observation: SagaObservation, available_tools: Sequence[ToolDescriptor]
    ) -> AgentProposal:
        self.shown += observation.model_dump_json()
        return await self.agent.next_action(observation, available_tools)


async def _undone_order(
    receipt: JsonObject, refunds: Refunds, agent: CuriousAgent, *, order_id: str = "order_1"
) -> WorkflowState:
    return await _undone(Charges(receipt), refunds, agent, order_id)


async def _undone(
    charges: EffectAdapter[Order],
    refunds: EffectAdapter[Refund],
    agent: CuriousAgent,
    order_id: str = "order_1",
) -> WorkflowState:
    registry = ToolRegistry(
        (
            shop_step("charge", Order, charges, undo="refund"),
            shop_step("ship", Order, NothingLeftToShip(), undo="recall"),
            shop_step("refund", Refund, refunds),
            shop_step("recall", Order, NothingLeftToShip()),
        )
    )
    async with (
        await shop_temporal() as temporal,
        shop_worker(temporal.client, "shop", agent, registry),
    ):
        order = shop_order("saga_0000000000000001", order_id=order_id)
        handle = await start_saga(temporal.client, order, task_queue="shop")
        async with asyncio.timeout(30):
            return await handle.result()


@pytest.fixture
def agent(tmp_path: Path) -> CuriousAgent:
    return CuriousAgent(Agent(Ledger(tmp_path / "ledger.txt")))


@pytest.mark.parametrize(
    "receipt",
    [
        {"authorization_id": "AUTH-20931"},
        {"session_id": "cs_a1b2c3"},
        {"charge_id": LONG_NUMBER},
        {"order_id": "ORDER_1"},
        {},
    ],
    ids=["authorization_id", "session_id", "long number", "differs from the order", "empty"],
)
async def test_an_undo_gets_the_receipt_as_the_provider_gave_it(
    receipt: JsonObject, agent: CuriousAgent
) -> None:
    refunds = Refunds()

    state = await _undone_order(receipt, refunds, agent)

    assert state.status is SagaStatus.COMPENSATED_VERIFIED
    command = Refund.model_validate({"order_id": "order_1", **receipt})
    assert refunds.calls == [(command, receipt)]


def _nested(levels: int) -> JsonObject:
    receipt: dict[str, object] = {}
    for _ in range(levels):
        receipt = {"inside": receipt}
    return cast(JsonObject, receipt)


@pytest.mark.parametrize(
    "receipt",
    [cast(JsonObject, {"pages": [*["x" * 16_000] * 4, "x" * 1_400]}), _nested(16)],
    ids=["64 KB", "16 levels deep"],
)
async def test_the_biggest_receipt_there_may_be_does_not_stop_an_undo(
    receipt: JsonObject, agent: CuriousAgent
) -> None:
    refunds = Refunds()

    state = await _undone_order(receipt, refunds, agent)

    assert state.status is SagaStatus.COMPENSATED_VERIFIED
    assert refunds.calls == [(Refund(order_id="order_1"), receipt)]
    assert "too big to show" in str(state.events)


async def test_an_order_number_that_looks_like_a_card_number_reaches_every_step(
    agent: CuriousAgent,
) -> None:
    refunds = Refunds()

    state = await _undone_order({}, refunds, agent, order_id=str(LONG_NUMBER))

    assert state.status is SagaStatus.COMPENSATED_VERIFIED
    assert refunds.calls == [(Refund(order_id=str(LONG_NUMBER)), {})]


async def test_secrets_in_a_receipt_are_hidden_from_the_agent_and_the_recording(
    agent: CuriousAgent,
) -> None:
    receipt: JsonObject = {"authorization_id": "AUTH-20931", "charge_id": LONG_NUMBER}

    state = await _undone_order(receipt, Refunds(), agent)
    recording = project_run_trace(state, definition_version="shop-v1").model_dump_json()

    assert "AUTH-20931" not in agent.shown + recording
    assert str(LONG_NUMBER) in agent.shown, "the agent may need the number for its next step"
    assert str(LONG_NUMBER) not in recording


@pytest.mark.parametrize("extra", [{}, _nested(16)], ids=["small", "too deep to show"])
async def test_a_receipt_that_had_to_be_looked_up_is_treated_the_same(
    extra: JsonObject, agent: CuriousAgent
) -> None:
    charges = AnswersGetLost(cast(JsonObject, {"authorization_id": "AUTH-20931", **extra}))
    refunds = AnswersGetLost({"authorization_id": "REFUND-77"})

    state = await _undone(charges, refunds, agent)

    assert state.status is SagaStatus.COMPENSATED_VERIFIED
    assert refunds.asked_about == [Refund(order_id="order_1", authorization_id="AUTH-20931")]
    shown = agent.shown + str(state.events)
    assert "AUTH-20931" not in shown
    assert "REFUND-77" not in shown
