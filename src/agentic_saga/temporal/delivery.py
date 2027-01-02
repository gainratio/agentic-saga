"""Get one step, or the undo of one, done once, although answers get lost on the way.

Send it. When no clear answer comes back, ask the provider what became of it, and only send it again
when that is safe. What stays unclear until the patience of the run is over is for a person to say.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, cast

from temporalio import workflow
from temporalio.exceptions import ActivityError

from agentic_saga.contracts.common import JsonObject
from agentic_saga.temporal.contracts import (
    CANNOT_LOOK_UP,
    COMMAND_REJECTED,
    CONTRACT_MISMATCH,
    PROVIDER_BUSY,
    PROVIDER_PENDING,
    REPEAT_IS_SAFE,
    HumanCompensationResolution,
    ReconciliationActivityResult,
    SagaWorkflowInput,
    ToolActivityRequest,
    ToolActivityResult,
)
from agentic_saga.temporal.patience import ONE_TRY, growing_waits

BUSINESS_TOOL_ACTIVITY = "agentic_saga.execute_tool"
RECONCILIATION_ACTIVITY = "agentic_saga.reconcile"
# For this long after an answer got lost, "I found nothing" proves nothing: the provider can still
# be at work on the request. Most services give up on one within a minute. The time limit of a call
# can't stand in for it, because a short limit only makes us stop waiting, not the provider working.
_STILL_AT_WORK_SECONDS = 60
_DID_NOT_HAPPEN = "did_not_happen"
_NO_ANSWER = "no_answer"
_NOTHING_FOUND_YET = "nothing_found_yet"
_QUESTION_FAILED = "reconciliation_activity_failed"
_NOTHING_HAPPENED = ToolActivityResult.failed(_DID_NOT_HAPPEN)
# Waiting changes nothing here: the provider keeps no list, or the undo can't use the receipt.
_STAYS_THAT_WAY = {
    ("unresolved", CANNOT_LOOK_UP),
    ("failed", COMMAND_REJECTED),
    ("failed", CONTRACT_MISMATCH),
}
# What to go by when a person says so and the provider doesn't know better.
_WORD_OF_A_PERSON = {
    "did_not_happen": _NOTHING_HAPPENED,
    "give_up": ToolActivityResult.failed("given_up"),
}


@dataclass
class Delivery:
    """One step or undo on its way, and what is known about it so far."""

    request: ToolActivityRequest
    saga: SagaWorkflowInput
    record: Callable[[str, JsonObject], None]
    result: ToolActivityResult = _NOTHING_HAPPENED
    sends: int = 0
    first_sent_at: datetime | None = None
    lost_at: datetime | None = None
    check_after: datetime | None = None

    async def run(self) -> ToolActivityResult:
        """Keep at it until the outcome is clear or the patience is over."""
        await self._move()
        for seconds in growing_waits(self.saga.patience_seconds):
            if not self._waiting_helps():
                break
            await self._pause(seconds)
            await self._move()
        return self.result

    async def follow(self, person: HumanCompensationResolution) -> ToolActivityResult:
        """Do what a person decided. Before "it did not happen" counts, take a last look."""
        if person.decision == "happened":
            self.result = ToolActivityResult.succeeded(cast(JsonObject, person.receipt))
        elif person.decision in _WORD_OF_A_PERSON:
            await self._ask()
            if self.result.outcome == "succeeded" or self.result.reason_code == PROVIDER_PENDING:
                return self.result
            self.result = _WORD_OF_A_PERSON[person.decision]
        return await self.run()

    async def _move(self) -> None:
        if self._next_move() == "ask":
            await self._ask()
        if self._next_move() == "send":
            await self._send()

    def _next_move(self) -> Literal["ask", "send"] | None:
        if self.result.outcome == "succeeded":
            return None
        if self.result.outcome == "unresolved":
            return "send" if self.result.reason_code == REPEAT_IS_SAFE else "ask"
        return "send" if self._is_still_wanted() else None

    def _is_still_wanted(self) -> bool:
        """An undo is owed until it is done. A step isn't, once it is refused or the run stopped."""
        can_still_work = self.result.reason_code in {PROVIDER_BUSY, _DID_NOT_HAPPEN}
        return self.request.is_undo() or (can_still_work and not is_cancelled())

    def _waiting_helps(self) -> bool:
        may_change = (self.result.outcome, self.result.reason_code) not in _STAYS_THAT_WAY
        return may_change and self._next_move() is not None and asks_first()

    async def _pause(self, seconds: int) -> None:
        """Wait, and longer if the provider said when to ask again. A cancel ends the wait."""
        wait = timedelta(seconds=seconds)
        if self.check_after is not None:
            wait = max(wait, self.check_after - workflow.now())
        with suppress(asyncio.CancelledError):
            summary = f"{self.request.tool_name()}: {self.result.reason_code}"
            await workflow.sleep(wait, summary=summary)

    async def _send(self) -> None:
        """Send it. If the answer gets lost, ask for it at once."""
        self.sends += 1
        self.first_sent_at = self.first_sent_at or workflow.now()
        name = self.request.identity().operation_id
        try:
            self.result = await self._call(BUSINESS_TOOL_ACTIVITY, ToolActivityResult, name)
        except ActivityError:
            self.result = ToolActivityResult.unresolved(_NO_ANSWER)
        kind = "compensation_result" if self.request.is_undo() else "forward_result"
        self.record(kind, operation_details(self.request, self.result))
        if self.result.outcome == "unresolved":
            self.lost_at = workflow.now()
            await self._ask()

    async def _ask(self) -> None:
        """Ask the provider what became of it."""
        asked_at, name = workflow.now(), f"reconcile-{self.request.identity().operation_id}"
        try:
            answer = await self._call(RECONCILIATION_ACTIVITY, ReconciliationActivityResult, name)
        except ActivityError:
            self.result = ToolActivityResult.unresolved(_QUESTION_FAILED)
            return
        if answer.outcome == "confirmed_no_effect" and not self._is_proof(answer, asked_at):
            answer = ReconciliationActivityResult.unresolved("pending", _NOTHING_FOUND_YET)
        self.record("reconciliation_result", _question_details(self.request, answer))
        self.check_after = answer.check_after
        self.result = _meaning(answer)

    def _is_proof(self, nothing: ReconciliationActivityResult, asked_at: datetime) -> bool:
        """Whether "I found nothing" comes late enough to mean that it did not happen."""
        at_work = timedelta(seconds=max(_STILL_AT_WORK_SECONDS, self.saga.call_timeout_seconds))
        is_late = self.lost_at is None or asked_at >= self.lost_at + at_work
        return nothing.final or is_late or not asks_first()

    async def _call[ResultT](self, activity: str, returns: type[ResultT], name: str) -> ResultT:
        call = workflow.start_activity(
            activity,
            self._request_now(),
            result_type=returns,
            start_to_close_timeout=self.saga.call_limit(),
            retry_policy=ONE_TRY,
            activity_id=name,
        )
        return await _answer(call)

    def _request_now(self) -> ToolActivityRequest:
        in_doubt = self.result.outcome == "unresolved"
        since = self.first_sent_at if in_doubt else None
        return self.request.model_copy(
            update={"delivery_attempt": self.sends, "unproven_since": since}
        )


async def _answer[ResultT](call: workflow.ActivityHandle[ResultT]) -> ResultT:
    """Wait for an answer that is on its way, even if somebody stops the run meanwhile."""
    try:
        return await asyncio.shield(call)
    except asyncio.CancelledError:
        if not asks_first():
            call.cancel()
        return await call


def asks_first() -> bool:
    """Tell runs that keep to the old way, because Temporal replays what they did, from all others.

    0.2.0 asked once. It took "I found nothing" for proof at once, and it closed a run whose step
    stayed unclear.
    """
    return workflow.patched("ask-before-sending-again")


def is_cancelled() -> bool:
    """Whether somebody stopped this run. 0.2.0 went on with the next step."""
    return workflow.cancellation_reason() is not None and asks_first()


def operation_details(
    request: ToolActivityRequest, result: ToolActivityResult | ReconciliationActivityResult
) -> JsonObject:
    """Say which step or undo this was about, and what came of it."""
    content, undo = request.content(), request.compensation
    details = {
        "arguments": content.arguments,
        "compensates_operation_id": undo.compensates_operation_id if undo else None,
        "operation_id": content.identity.operation_id,
        "outcome": result.outcome,
        "public_receipt": result.receipt,
        "reason_code": result.reason_code,
        "semantic_generation": content.identity.semantic_generation,
        "step_instance_id": content.identity.step_instance_id,
        "tool_name": content.tool_name,
    }
    return cast(JsonObject, details)


def _question_details(
    request: ToolActivityRequest, answer: ReconciliationActivityResult
) -> JsonObject:
    identity = request.identity()
    about = {"correlation_id": identity.operation_id, "direction": identity.direction.value}
    return cast(JsonObject, {**operation_details(request, answer), **about})


def _meaning(answer: ReconciliationActivityResult) -> ToolActivityResult:
    if answer.outcome == "confirmed_effect":
        return ToolActivityResult.succeeded(cast(JsonObject, answer.receipt))
    if answer.outcome == "confirmed_no_effect":
        return _NOTHING_HAPPENED
    return ToolActivityResult.unresolved(cast(str, answer.reason_code))
