"""Keep the encryption steps in SECURITY.md true.

The documented client is built as written, with a stand-in codec. What a job puts into Temporal
through it can't be read there, but anyone can still see the job's saga_id.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import pytest
from temporalio.api.common.v1 import Payload
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.converter import PayloadCodec
from temporalio.testing import WorkflowEnvironment

from agentic_saga import SagaWorkflowInput, start_saga
from agentic_saga.temporal import TemporalActivities, build_worker
from examples.quickstart.trip import (
    BUDGET,
    TASK_QUEUE,
    ScriptedAgent,
    build_registry,
    no_human_operator,
    trip_saga,
)

SECURITY = Path(__file__).parents[1] / "SECURITY.md"
_DOCUMENTED_ADDRESS = "localhost:7233"
_MASK = 0xA5


class _MaskCodec(PayloadCodec):
    """Stand in for the codec a reader writes: what it stores can't be read as it is."""

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return [Payload(data=_mask(item.SerializeToString())) for item in payloads]

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return [Payload.FromString(_mask(item.data)) for item in payloads]


def _mask(data: bytes) -> bytes:
    return bytes(byte ^ _MASK for byte in data)


@pytest.mark.asyncio
@pytest.mark.temporal
async def test_should_hide_all_but_the_saga_id_when_a_job_uses_the_documented_client() -> None:
    # Given
    job = trip_saga()
    private = str(job.goal.context["trip_id"]).encode()
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter
    ) as env:
        encrypting = await _documented_client(env.client.service_client.config.target_host)
        # When
        plain = await _stored_bytes(env.client, trip_saga())
        encrypted = await _stored_bytes(encrypting, job)
        seen_without_codec = await env.client.get_workflow_handle(job.saga_id).describe()
    # Then
    assert private in plain
    assert private not in encrypted
    assert seen_without_codec.id == job.saga_id


async def _documented_client(address: str) -> Client:
    example = re.findall(r"```python\n(.*?)```", SECURITY.read_text(encoding="utf-8"), re.DOTALL)
    source = "".join(example)
    assert _DOCUMENTED_ADDRESS in source
    namespace: dict[str, object] = {"MyCodec": _MaskCodec}
    code = compile(
        source.replace(_DOCUMENTED_ADDRESS, address),
        str(SECURITY),
        "exec",
        flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
    )
    await eval(code, namespace)  # noqa: S307 - our own example, run as written
    return cast(Client, namespace["client"])


async def _stored_bytes(client: Client, job: SagaWorkflowInput) -> bytes:
    activities = TemporalActivities(ScriptedAgent(), build_registry([], []), BUDGET)
    async with build_worker(
        client,
        task_queue=TASK_QUEUE,
        activities=activities,
        human_resolution_activity=no_human_operator,
    ):
        handle = await start_saga(client, job, task_queue=TASK_QUEUE)
        await handle.result()
    history = await handle.fetch_history()
    return b"".join(event.SerializeToString() for event in history.events)
