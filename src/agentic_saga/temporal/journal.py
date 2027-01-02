from __future__ import annotations

from typing import Self, cast

from pydantic import BaseModel, ConfigDict

from agentic_saga.contracts.common import Direction, JsonObject
from agentic_saga.temporal.contracts import (
    ActivityIdentity,
    CompensationActivityRequest,
    CompensationRecord,
    ForwardActivityRequest,
    ToolActivityResult,
)


class CompensationJournal(BaseModel):
    """Immutable, deterministic journal of proven forward obligations."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    entries: tuple[CompensationRecord, ...] = ()

    def record_forward(self, request: ForwardActivityRequest, receipt: JsonObject) -> Self:
        """Add a step that happened. Its undo gets the receipt."""
        if self._contains(request.identity.operation_id):
            return self
        return self.model_copy(update={"entries": (*self.entries, _record(request, receipt))})

    def next_request(self) -> CompensationActivityRequest | None:
        """Return the undo of the newest step that is not undone yet."""
        entry = next((item for item in reversed(self.entries) if item.state != "succeeded"), None)
        return None if entry is None else _request(entry)

    def record_compensation(
        self, request: CompensationActivityRequest, result: ToolActivityResult
    ) -> Self:
        """Write down what became of that undo: it is done, or a person has to look at it."""
        if request != self.next_request():
            raise ValueError("compensation result is not for the current reverse frontier")
        entries = tuple(_updated(item, request, result) for item in self.entries)
        return self.model_copy(update={"entries": entries})

    def _contains(self, operation_id: str) -> bool:
        return any(item.forward_identity.operation_id == operation_id for item in self.entries)


def _record(request: ForwardActivityRequest, receipt: JsonObject) -> CompensationRecord:
    identity = request.identity
    compensation = ActivityIdentity.create(
        identity.saga_id,
        identity.step_instance_id,
        Direction.COMPENSATION,
        identity.semantic_generation,
    )
    return CompensationRecord(
        forward_identity=identity,
        compensation_identity=compensation,
        compensation_tool=cast(str, request.declared_compensation_tool),
        compensation_arguments=request.arguments,
        forward_receipt=receipt,
    )


def _request(record: CompensationRecord) -> CompensationActivityRequest:
    return CompensationActivityRequest(
        identity=record.compensation_identity,
        tool_name=record.compensation_tool,
        arguments=record.compensation_arguments,
        compensates_operation_id=record.forward_identity.operation_id,
        forward_receipt=record.forward_receipt,
    )


def _updated(
    record: CompensationRecord, request: CompensationActivityRequest, result: ToolActivityResult
) -> CompensationRecord:
    if record.compensation_identity != request.identity:
        return record
    return record.model_copy(
        update={
            "state": "succeeded" if result.outcome == "succeeded" else "unresolved",
            "compensation_receipt": result.receipt,
            "unresolved_reason": result.reason_code,
        }
    )
