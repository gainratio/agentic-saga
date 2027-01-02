"""Runs that were started on an older version must still replay.

Each file is the history of a real run, recorded with that released version on Temporal's test
server (``handle.fetch_history()`` and ``to_json()``). Two things are left out: the names of the
computer it ran on, and what the run itself sent out. A replay checks what was called and in which
order, not with what.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from temporalio.client import WorkflowHistory
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Replayer

from agentic_saga.temporal.worker import saga_workflow_runner
from agentic_saga.temporal.workflow import AgenticSagaWorkflow

_HISTORIES = Path(__file__).parents[2] / "fixtures" / "histories"
_RUNS = {
    f"{path.parent.name}/{path.stem}": path.read_text()
    for path in sorted(_HISTORIES.glob("*/*.json"))
}


@pytest.mark.asyncio
@pytest.mark.parametrize("run", _RUNS)
async def test_a_run_started_on_an_older_version_still_replays(run: str) -> None:
    replayer = Replayer(
        workflows=[AgenticSagaWorkflow],
        data_converter=pydantic_data_converter,
        workflow_runner=saga_workflow_runner(),
    )

    await replayer.replay_workflow(WorkflowHistory.from_json("stored-run", _RUNS[run]))


def test_there_are_stored_runs_to_replay() -> None:
    assert list(_RUNS) == [
        "v0.2.0/answered_by_a_person",
        "v0.2.0/cancelled_during_a_step",
        "v0.2.0/cancelled_just_when_the_agent_answered",
        "v0.2.0/cancelled_while_it_waited_for_a_person",
        "v0.2.0/cancelled_while_the_agent_was_choosing",
        "v0.2.0/closed_because_a_step_stayed_unclear",
        "v0.2.0/closed_while_a_second_answer_was_checked",
        "v0.2.0/refunded_after_everything_was_done",
        "v0.2.0/undone_because_nothing_was_found",
    ]
