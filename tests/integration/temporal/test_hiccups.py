"""What a crash, a deploy or a wrong setting may do to an order: nothing.

These tests use the real Activities, and for the crash a real Worker process that is killed.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError

from agentic_saga.contracts.outcomes import (
    EffectOutcome,
    NoEffectConfirmed,
    ReconcileEffectConfirmed,
    ReconciliationOutcome,
)
from agentic_saga.contracts.runtime import SagaStatus
from agentic_saga.contracts.tools import EffectContext, ReconcileContext, ToolRegistry
from agentic_saga.temporal import start_saga
from tests.support.shop import (
    THINKING,
    Agent,
    Ledger,
    NoLookup,
    Order,
    Till,
    honest_shop,
    shop_order,
    shop_step,
    shop_temporal,
    shop_worker,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.temporal]
_REPOSITORY = Path(__file__).parents[3]


@pytest.fixture
def ledger(tmp_path: Path) -> Ledger:
    return Ledger(tmp_path / "ledger.txt")


async def _until_the_agent_thinks(ledger: Ledger) -> None:
    async with asyncio.timeout(30):
        while True:
            if THINKING in ledger.lines():
                return
            await asyncio.sleep(0.05)


async def test_a_worker_killed_while_the_agent_thinks_does_not_undo_a_paid_order(
    ledger: Ledger,
) -> None:
    async with shop_temporal() as client:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            *("-m", "tests.support.shop"),
            *(client.service_client.config.target_host, "shop", str(ledger.path)),
            cwd=_REPOSITORY,
        )
        order = shop_order("saga_0000000000000001", call_timeout_seconds=2)
        handle = await start_saga(client, order, task_queue="shop")
        await _until_the_agent_thinks(ledger)
        process.kill()
        await process.wait()

        async with shop_worker(client, "shop", Agent(ledger), honest_shop(ledger)):
            result = await handle.result()

    assert result.status is SagaStatus.SUCCEEDED_VERIFIED
    assert ledger.lines() == ["charge", THINKING, "ship"]


async def test_a_deploy_while_the_agent_thinks_does_not_undo_a_paid_order(ledger: Ledger) -> None:
    async with shop_temporal() as client:
        async with shop_worker(client, "shop", Agent(ledger, stuck=True), honest_shop(ledger)):
            order = shop_order("saga_0000000000000002")
            handle = await start_saga(client, order, task_queue="shop")
            await _until_the_agent_thinks(ledger)

        async with shop_worker(client, "shop", Agent(ledger), honest_shop(ledger)):
            result = await handle.result()

    assert result.status is SagaStatus.SUCCEEDED_VERIFIED
    assert ledger.lines() == ["charge", THINKING, "ship"]


async def test_a_run_that_asks_for_more_than_its_worker_allows_does_nothing_and_says_so(
    ledger: Ledger,
) -> None:
    async with (
        shop_temporal() as client,
        shop_worker(client, "shop", Agent(ledger), honest_shop(ledger)),
    ):
        order = shop_order("saga_0000000000000003", max_tool_calls=3)
        handle = await start_saga(client, order, task_queue="shop")
        with pytest.raises(WorkflowFailureError) as refused:
            await handle.result()

    cause = cast(ApplicationError, refused.value.cause)
    assert cause.type == "LimitsTooHigh"
    assert cause.message == (
        "This run asks for 5 turns and 3 tool calls, but its worker allows only 5 and 2. "
        "Nothing was done. Lower the run's numbers, or raise the worker's, for example in "
        "saga.yaml."
    )
    assert ledger.lines() == []


@dataclass(frozen=True)
class LosesTheReply:
    """Do the work but lose the reply. Turn the second request down. The work can be looked up."""

    name: str
    ledger: Ledger
    second_reply: NoEffectConfirmed

    async def execute(self, command: Order, context: EffectContext) -> EffectOutcome:
        if self.name in self.ledger.lines():
            return self.second_reply
        self.ledger.write(self.name)
        raise ConnectionError("the reply got lost")

    async def reconcile(self, command: Order, context: ReconcileContext) -> ReconciliationOutcome:
        return ReconcileEffectConfirmed(receipt={"by": self.name})


class OutOfStock(NoLookup):
    async def execute(self, command: Order, context: EffectContext) -> EffectOutcome:
        return NoEffectConfirmed(reason="out of stock")


@pytest.mark.parametrize(
    "second_reply",
    [
        NoEffectConfirmed(reason="too many requests", try_again=True),
        NoEffectConfirmed(reason="you have sent this already"),
    ],
    ids=["busy", "refused"],
)
@pytest.mark.parametrize("lost", ["charge", "refund"])
async def test_a_no_to_the_second_request_is_no_answer_about_the_first(
    ledger: Ledger, lost: str, second_reply: NoEffectConfirmed
) -> None:
    def till(name: str) -> Till | LosesTheReply:
        return LosesTheReply(name, ledger, second_reply) if name == lost else Till(name, ledger)

    registry = ToolRegistry(
        (
            shop_step("charge", Order, till("charge"), undo="refund"),
            shop_step("refund", Order, till("refund")),
            shop_step("ship", Order, OutOfStock(), undo="recall"),
            shop_step("recall", Order, till("recall")),
        )
    )
    async with shop_temporal() as client, shop_worker(client, "shop", Agent(ledger), registry):
        handle = await start_saga(client, shop_order("saga_0000000000000004"), task_queue="shop")
        result = await handle.result()

    assert result.status is SagaStatus.COMPENSATED_VERIFIED
    assert ledger.lines() == ["charge", "refund"]
