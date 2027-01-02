from __future__ import annotations

import pytest

from agentic_saga.contracts.common import Direction
from agentic_saga.temporal.contracts import (
    ActivityIdentity,
    CompensationActivityRequest,
    ForwardActivityRequest,
    ToolActivityResult,
)
from agentic_saga.temporal.journal import CompensationJournal

SAGA_ID = "saga_1234567890abcdef"


def _forward(index: int) -> ForwardActivityRequest:
    identity = ActivityIdentity.create(
        SAGA_ID,
        f"step_{index:08d}",
        Direction.FORWARD,
        0,
    )
    return ForwardActivityRequest(
        identity=identity,
        tool_name=f"forward_{index}",
        arguments={"index": index},
        declared_kind="effect",
        declared_compensation_tool=f"undo_{index}",
    )


def _journal_of(*indexes: int) -> CompensationJournal:
    journal = CompensationJournal()
    for index in indexes:
        journal = journal.record_forward(_forward(index), {"receipt": index})
    return journal


def _next(journal: CompensationJournal) -> CompensationActivityRequest:
    request = journal.next_request()
    assert request is not None
    return request


def test_journal_unwinds_successful_receipts_in_reverse_order() -> None:
    journal = _journal_of(1, 2, 3)
    undone = []

    while (request := journal.next_request()) is not None:
        undone.append((request.tool_name, request.arguments, request.forward_receipt))
        journal = journal.record_compensation(request, ToolActivityResult.succeeded({"ok": True}))

    assert undone == [
        ("undo_3", {"index": 3}, {"receipt": 3}),
        ("undo_2", {"index": 2}, {"receipt": 2}),
        ("undo_1", {"index": 1}, {"receipt": 1}),
    ]


def test_recording_the_same_forward_operation_is_idempotent() -> None:
    assert _journal_of(1, 1) == _journal_of(1)


def test_journal_rejects_out_of_order_compensation_result() -> None:
    journal = _journal_of(1, 2)
    stale = _next(journal).model_copy(update={"tool_name": "undo_1"})

    with pytest.raises(ValueError, match="not for the current reverse frontier"):
        journal.record_compensation(stale, ToolActivityResult.succeeded({"ok": 1}))


def test_an_unclear_undo_stays_next_until_it_is_done() -> None:
    journal = _journal_of(1, 2)
    request = _next(journal)

    unclear = journal.record_compensation(request, ToolActivityResult.unresolved("no_answer"))
    done = unclear.record_compensation(request, ToolActivityResult.succeeded({"ok": 2}))

    assert unclear.next_request() == request
    assert [(entry.state, entry.unresolved_reason) for entry in unclear.entries] == [
        ("pending", None),
        ("unresolved", "no_answer"),
    ]
    assert _next(done).tool_name == "undo_1"
    last = done.entries[-1]
    assert (last.state, last.compensation_receipt, last.unresolved_reason) == (
        "succeeded",
        {"ok": 2},
        None,
    )
