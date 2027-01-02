"""The terminal lines the docs show must be lines the demo really prints."""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

import pytest
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

ROOT = Path(__file__).parents[3]
DEMO_GUIDE = "examples/order_concern/README.md"
# The server line and the port differ per run, and "…" stands for lines the docs leave out.
_VARIES = re.compile(r"Temporal: |Recorder: |\s*…$")
_DEADLINE_SECONDS = 120


def _documented_lines(doc: str, block: int) -> list[str]:
    text = (ROOT / doc).read_text(encoding="utf-8")
    shown = re.findall(r"^```text\n(.*?)^```$", text, flags=re.DOTALL | re.MULTILINE)[block]
    return [line for line in shown.splitlines() if not _VARIES.match(line)]


async def _demo_output(address: str, arguments: tuple[str, ...]) -> list[str]:
    process = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "examples.order_concern.live", *arguments),
        *("--no-open", "--step-delay", "0", "--exit-when-done", "--temporal-address", address),
        cwd=ROOT,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await asyncio.wait_for(process.communicate(), timeout=_DEADLINE_SECONDS)
    assert process.returncode == 0, output.decode()
    return output.decode().splitlines()


@pytest.mark.asyncio
@pytest.mark.temporal
@pytest.mark.parametrize(
    ("doc", "block", "arguments"),
    [
        ("README.md", 0, ()),
        (DEMO_GUIDE, 0, ()),
        (DEMO_GUIDE, 1, ("not-an-order",)),
    ],
)
async def test_documented_terminal_output_is_what_the_demo_prints(
    doc: str, block: int, arguments: tuple[str, ...]
) -> None:
    # Given the lines a doc shows and a Temporal test server
    documented = _documented_lines(doc, block)
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter
    ) as environment:
        address = environment.client.service_client.config.target_host
        # When the same demo runs
        real = await _demo_output(address, arguments)
    # Then it prints every one of those lines
    assert documented
    assert [line for line in documented if line not in real] == []
