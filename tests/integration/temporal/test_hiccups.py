"""What a crash, a deploy or a wrong setting may do to an order: nothing.

These tests use the real Activities, and for the crash a real Worker process that is killed.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import cast

import pytest
from temporalio.client import WorkflowFailureError
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment

from agentic_saga.contracts.runtime import SagaStatus
from agentic_saga.temporal import start_saga
from tests.support.shop import THINKING, Agent, Ledger, shop_order, shop_worker

pytestmark = [pytest.mark.asyncio, pytest.mark.temporal]
_REPOSITORY = Path(__file__).parents[3]


@pytest.fixture
def ledger(tmp_path: Path) -> Ledger:
    return Ledger(tmp_path / "ledger.txt")


@asynccontextmanager
async def _temporal() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter
    ) as environment:
        yield environment


async def _until_the_agent_thinks(ledger: Ledger) -> None:
    async with asyncio.timeout(30):
        while True:
            if THINKING in ledger.lines():
                return
            await asyncio.sleep(0.05)


async def test_a_worker_killed_while_the_agent_thinks_does_not_undo_a_paid_order(
    ledger: Ledger,
) -> None:
    async with _temporal() as environment:
        client = environment.client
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

        async with shop_worker(client, "shop", Agent(ledger)):
            result = await handle.result()

    assert result.status is SagaStatus.SUCCEEDED_VERIFIED
    assert ledger.lines() == ["charge", THINKING, "ship"]


async def test_a_deploy_while_the_agent_thinks_does_not_undo_a_paid_order(ledger: Ledger) -> None:
    async with _temporal() as environment:
        client = environment.client
        async with shop_worker(client, "shop", Agent(ledger, stuck=True)):
            order = shop_order("saga_0000000000000002")
            handle = await start_saga(client, order, task_queue="shop")
            await _until_the_agent_thinks(ledger)

        async with shop_worker(client, "shop", Agent(ledger)):
            result = await handle.result()

    assert result.status is SagaStatus.SUCCEEDED_VERIFIED
    assert ledger.lines() == ["charge", THINKING, "ship"]


async def test_a_run_that_asks_for_more_than_its_worker_allows_does_nothing_and_says_so(
    ledger: Ledger,
) -> None:
    async with _temporal() as environment:
        client = environment.client
        async with shop_worker(client, "shop", Agent(ledger)):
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
