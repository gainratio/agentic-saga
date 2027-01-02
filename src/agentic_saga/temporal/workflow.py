from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import cast

from temporalio import workflow
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from agentic_saga.contracts.actions import Finish, ToolCall
    from agentic_saga.contracts.common import Direction, JsonObject, JsonPayloadError
    from agentic_saga.contracts.redaction import hide_secrets
    from agentic_saga.contracts.runtime import SagaStatus
    from agentic_saga.temporal.contracts import (
        ActivityIdentity,
        AgentDecisionObservation,
        AgentDecisionRequest,
        AgentDecisionResult,
        ForwardActivityRequest,
        HumanCompensationResolution,
        HumanResolutionVerificationRequest,
        HumanResolutionVerificationResult,
        SagaWorkflowInput,
        ToolActivityRequest,
        ToolActivityResult,
        ToolCallCount,
        WorkflowEvent,
        WorkflowState,
        WorkflowTool,
    )
    from agentic_saga.temporal.delivery import (
        BUSINESS_TOOL_ACTIVITY,
        Delivery,
        asks_first,
        is_cancelled,
        operation_details,
    )
    from agentic_saga.temporal.journal import CompensationJournal
    from agentic_saga.temporal.patience import ONE_TRY, patient_retry

AGENT_DECISION_ACTIVITY = "agentic_saga.decide"
HUMAN_RESOLUTION_ACTIVITY = "agentic_saga.verify_human_resolution"
LIMITS_TOO_HIGH = "LimitsTooHigh"
# What 0.3.0 does differently. A run that already went the old way must replay that way, and
# Temporal tells the two apart by these names.
_FINISHED_WORK_STANDS = "finished-work-stands"  # It was undone when the agent went silent.
_LATE_ANSWERS_ARE_TOLD = "late-answers-are-told"  # The run closed while one was being checked.


@workflow.defn(name="agentic_saga.workflow")
class AgenticSagaWorkflow:
    """Orchestrate bounded agent choices with deterministic Saga recovery."""

    def __init__(self) -> None:
        self._input: SagaWorkflowInput | None = None
        self._state_value: WorkflowState | None = None
        self._journal = CompensationJournal()
        self._waiting_for: ToolActivityRequest | None = None
        self._last_decision: HumanCompensationResolution | None = None
        self._successful_tools: set[str] = set()
        self._fresh_proofs: set[str] = set()
        self._tool_calls: dict[str, int] = {}
        self._agent_calls = 0

    @workflow.run
    async def run(self, saga: SagaWorkflowInput) -> WorkflowState:
        self._start(saga)
        state = await self._run_turns(saga.max_agent_turns)
        # Somebody whose approval came too late still gets told so before the run closes.
        if not workflow.all_handlers_finished() and workflow.patched(_LATE_ANSWERS_ARE_TOLD):
            await _until(workflow.all_handlers_finished)
        return state

    async def _run_turns(self, limit: int) -> WorkflowState:
        for _ in range(limit):
            if is_cancelled():
                return await self._stop("cancelled")
            terminal = await self._run_turn()
            if terminal is not None:
                return terminal
        return await self._stop("agent_turn_limit_exhausted")

    async def _run_turn(self) -> WorkflowState | None:
        proposal = await self._decide()
        if proposal is None:
            return await self._stop("agent_decision_failed")
        error = self._proposal_error(proposal)
        self._record_agent_decision(proposal, error)
        if error is not None:
            return await self._stop(error)
        if isinstance(proposal, Finish):
            return await self._finish(proposal)
        return await self._after(await self._run_step(cast(ToolCall, proposal)))

    async def _after(self, step: ToolActivityResult) -> WorkflowState | None:
        """Go on when the step is done. If it failed or a person gave it up, undo everything."""
        if step.outcome == "unresolved":
            return await self._close_as_before(cast(str, step.reason_code))
        if step.outcome == "failed" or self._was_given_up():
            return await self._undo_everything()
        return None

    def _was_given_up(self) -> bool:
        return self._last_decision is not None and self._last_decision.decision == "give_up"

    @workflow.query
    def state(self) -> WorkflowState:
        return self._state()

    @workflow.update
    async def resolve_compensation(self, resolution: HumanCompensationResolution) -> WorkflowState:
        verification = await self._verify_human_resolution(resolution)
        if not verification.verified:
            raise _refusal("human resolution authorization was rejected", "HumanResolutionRejected")
        self.validate_resolution(resolution)  # Somebody else may have answered during the check.
        self._resume(resolution, verification)
        return self._state()

    @resolve_compensation.validator
    def validate_resolution(self, resolution: HumanCompensationResolution) -> None:
        if self._waiting_for is None:
            raise _refusal("This run is not waiting for a person.")
        if resolution.based_on_event_seq != len(self._state().events):
            raise _refusal("The run has moved on. Read its state again before you decide.")
        _require_fitting(resolution, self._waiting_for)

    def _start(self, saga: SagaWorkflowInput) -> None:
        self._input = saga
        event = WorkflowEvent(
            seq=1,
            kind="started",
            details={
                "goal_id": saga.goal.goal_id,
                "terminal_proof_required": saga.require_terminal_proof,
            },
            recorded_at=workflow.now(),
            before_status=SagaStatus.RUNNING,
            after_status=SagaStatus.RUNNING,
        )
        self._state_value = WorkflowState(
            saga_id=saga.saga_id,
            status=SagaStatus.RUNNING,
            events=(event,),
            compensations=(),
        )

    async def _decide(self) -> Finish | ToolCall | object | None:
        request = self._decision_request()
        self._agent_calls += 1
        name = f"agent-decision-{request.saga_seq}"
        result = await self._ask_patiently(
            AGENT_DECISION_ACTIVITY, request, AgentDecisionResult, name
        )
        return None if result is None else result.proposal

    async def _ask_patiently[ResultT](
        self, activity: str, request: object, returns: type[ResultT], name: str
    ) -> ResultT | None:
        """Call an Activity that changes nothing, so that asking twice is harmless."""
        call = workflow.start_activity(
            activity,
            request,
            result_type=returns,
            start_to_close_timeout=self._saga().call_limit(),
            retry_policy=patient_retry(self._saga().patience_seconds),
            activity_id=name,
        )
        return await _answer_or_none(call)

    def _decision_request(self) -> AgentDecisionRequest:
        saga = self._saga()
        state = self._state()
        return AgentDecisionRequest(
            saga_id=saga.saga_id,
            saga_seq=len(state.events),
            status=state.status,
            goal=saga.goal,
            available_tools=tuple(tool.name for tool in saga.tools if self._is_eligible(tool)),
            state=self._decision_observation(),
            finish_allowed=self._terminal_ready(),
        )

    def _decision_observation(self) -> AgentDecisionObservation:
        state = self._state()
        counts = tuple(
            ToolCallCount(tool_name=name, count=count)
            for name, count in sorted(self._tool_calls.items())
        )
        return AgentDecisionObservation(
            recent_events=state.events[-20:],
            completed_tools=tuple(sorted(self._successful_tools)),
            tool_call_counts=counts,
            compensation_count=len(state.compensations),
            total_event_count=len(state.events),
            remaining_turns=self._saga().max_agent_turns - self._agent_calls,
            remaining_tool_calls=self._saga().max_tool_calls - self._tool_call_total(),
        )

    def _proposal_error(self, proposal: object) -> str | None:
        based_on = getattr(proposal, "based_on_saga_seq", None)
        if based_on != len(self._state().events):
            return "stale_agent_proposal"
        if isinstance(proposal, ToolCall) and self._eligible_tool(proposal.tool_name) is None:
            return "ineligible_agent_tool"
        if not isinstance(proposal, (ToolCall, Finish)):
            return "unsupported_agent_proposal"
        return None

    def _record_agent_decision(self, proposal: object, error: str | None) -> None:
        details = cast(
            JsonObject,
            {
                "accepted": error is None,
                "proposal_id": getattr(proposal, "proposal_id", "invalid"),
                "proposal_kind": _proposal_kind(proposal),
                "tool_name": getattr(proposal, "tool_name", None),
            },
        )
        self._record_event("agent_decision", details)

    async def _run_step(self, proposal: ToolCall) -> ToolActivityResult:
        tool = self._required_tool(proposal.tool_name)
        self._tool_calls[tool.name] = self._tool_calls.get(tool.name, 0) + 1
        step = self._forward_request(proposal, tool)
        request = ToolActivityRequest(forward=step)
        result = await (self._read(tool, request) if request.is_read() else self._settle(request))
        if result.receipt is not None:
            self._record_done(tool, step, result.receipt)
        return result

    def _record_done(
        self, tool: WorkflowTool, step: ForwardActivityRequest, receipt: JsonObject
    ) -> None:
        self._successful_tools.add(tool.name)
        if tool.kind == "effect":
            self._fresh_proofs.clear()
            self._journal = self._journal.record_forward(step, receipt)
            self._sync_compensations()
        elif tool.proof_for_success:
            self._fresh_proofs.add(tool.name)

    def _forward_request(self, proposal: ToolCall, tool: WorkflowTool) -> ForwardActivityRequest:
        return ForwardActivityRequest(
            identity=self._forward_identity(proposal),
            tool_name=proposal.tool_name,
            arguments=proposal.arguments,
            declared_kind=tool.kind,
            declared_compensation_tool=tool.compensation_tool,
        )

    async def _read(self, tool: WorkflowTool, request: ToolActivityRequest) -> ToolActivityResult:
        name = request.identity().operation_id
        answer = await self._ask_patiently(
            BUSINESS_TOOL_ACTIVITY, request, ToolActivityResult, name
        )
        failed = ToolActivityResult.failed("read_activity_failed")
        result = _normalize_proof_result(tool, answer or failed)
        self._record_event("forward_result", _read_details(tool, request, result))
        return result

    async def _settle(self, request: ToolActivityRequest) -> ToolActivityResult:
        """Get a step or an undo over with. Where the provider can't help, a person decides."""
        delivery = Delivery(request, self._saga(), self._record_event)
        result = await delivery.run()
        while _needs_a_person(request, result):
            self._ask_a_person(request, result)
            await _until(lambda: self._waiting_for is None)
            result = await delivery.follow(cast(HumanCompensationResolution, self._last_decision))
        return result

    def _ask_a_person(self, request: ToolActivityRequest, result: ToolActivityResult) -> None:
        if request.compensation is not None:
            self._journal = self._journal.record_compensation(request.compensation, result)
            self._sync_compensations()
        self._waiting_for = request
        self._set_status(
            SagaStatus.HUMAN_REQUIRED,
            result.reason_code,
            operation_id=request.identity().operation_id,
            tool_name=request.tool_name(),
        )

    def _resume(
        self,
        resolution: HumanCompensationResolution,
        verification: HumanResolutionVerificationResult,
    ) -> None:
        request = cast(ToolActivityRequest, self._waiting_for)
        self._waiting_for, self._last_decision = None, resolution
        decided = {
            "actor": verification.trusted_actor,
            "decision": resolution.decision,
            "operation_id": resolution.operation_id,
            "public_receipt": resolution.receipt,
            "tool_name": request.tool_name(),
        }
        # This only sounds like a secret. It says which approval it was, so it stays readable.
        approval = {"authorization_id": verification.authorization_id}
        details = cast(JsonObject, {**_for_show(cast(JsonObject, decided)), **approval})
        status = SagaStatus.COMPENSATING if request.is_undo() else SagaStatus.RUNNING
        self._transition_status(status, None, "human_resolved", details)

    async def _stop(self, reason: str) -> WorkflowState:
        """End a run that its agent did not finish. Work that is surely done stands."""
        why = "cancelled" if is_cancelled() else reason
        self._record_event("guard_rejected", cast(JsonObject, {"reason_code": why}))
        if self._is_surely_done() and workflow.patched(_FINISHED_WORK_STANDS):
            return self._set_status(SagaStatus.SUCCEEDED_VERIFIED)
        return await self._undo_everything()

    async def _undo_everything(self) -> WorkflowState:
        """End the run with nothing left done."""
        if not self._journal.entries:
            return self._set_status(SagaStatus.ABORTED_CLEAN)
        await self._run_compensations(SagaStatus.COMPENSATED_VERIFIED)
        return self._set_status(SagaStatus.COMPENSATED_VERIFIED)

    async def _close_as_before(self, reason: str) -> WorkflowState:
        """End a run like 0.2.0, which undid the other steps and closed when one was unclear."""
        if self._journal.entries:
            await self._run_compensations(SagaStatus.HUMAN_REQUIRED)
        return self._set_status(SagaStatus.HUMAN_REQUIRED, reason)

    async def _run_compensations(self, target: SagaStatus) -> None:
        self._set_status(SagaStatus.COMPENSATING)
        while undo := self._journal.next_request():
            result = await self._settle(ToolActivityRequest(compensation=undo))
            self._journal = self._journal.record_compensation(undo, result)
            self._sync_compensations()
        self._record_compensation_completed(target)

    def _record_compensation_completed(self, target: SagaStatus) -> None:
        # Records only what the loop above established: every journaled compensation
        # reached a succeeded state, run newest-first. No invariant is evaluated here.
        # This mutates workflow-local state only (no Temporal command), so the change
        # from the former "compensation_verified" shape is replay-safe.
        compensated = [
            entry.forward_identity.operation_id for entry in reversed(self._journal.entries)
        ]
        details = cast(
            JsonObject,
            {
                "compensated_operation_ids": compensated,
                "order": "reverse_forward",
                "target_status": target.value,
            },
        )
        self._record_event("compensation_completed", details)

    async def _verify_human_resolution(
        self, resolution: HumanCompensationResolution
    ) -> HumanResolutionVerificationResult:
        request = _human_verification_request(self._state(), resolution)
        try:
            result = await workflow.execute_activity(
                HUMAN_RESOLUTION_ACTIVITY,
                request,
                result_type=HumanResolutionVerificationResult,
                start_to_close_timeout=self._saga().call_limit(),
                retry_policy=ONE_TRY,
            )
        except ActivityError:
            failed = "HumanResolutionVerificationFailed"
            raise _refusal("human resolution verification failed", failed) from None
        return cast(HumanResolutionVerificationResult, result)

    async def _finish(self, proposal: Finish) -> WorkflowState:
        if proposal.target_status != SagaStatus.SUCCEEDED_VERIFIED.value:
            return await self._stop("unsupported_finish_target")
        if not self._terminal_ready():
            return await self._stop("terminal_proof_missing")
        return self._set_status(SagaStatus.SUCCEEDED_VERIFIED)

    def _forward_identity(self, proposal: ToolCall) -> ActivityIdentity:
        state = self._state()
        return ActivityIdentity.create(
            state.saga_id,
            f"step_{proposal.based_on_saga_seq:08d}",
            Direction.FORWARD,
            0,
        )

    def _record_event(self, kind: str, details: JsonObject) -> None:
        """Write down what happened, for people and the agent. The same again is no news."""
        state = self._state()
        event = _workflow_event(state, kind, _for_show(details), state.status)
        last = state.events[-1]
        if (event.kind, event.details) != (last.kind, last.details):
            self._state_value = state.model_copy(update={"events": (*state.events, event)})

    def _sync_compensations(self) -> None:
        self._state_value = self._state().model_copy(
            update={"compensations": self._journal.entries}
        )

    def _set_status(
        self, status: SagaStatus, reason: str | None = None, **about: str
    ) -> WorkflowState:
        details = cast(JsonObject, {"reason_code": reason, "status": status.value, **about})
        return self._transition_status(status, reason, "status_changed", details)

    def _transition_status(
        self, status: SagaStatus, reason: str | None, kind: str, details: JsonObject
    ) -> WorkflowState:
        state = self._state()
        event = _workflow_event(state, kind, details, status)
        self._state_value = state.model_copy(
            update={
                "status": status,
                "human_required_reason": reason,
                "events": (*state.events, event),
            }
        )
        return self._state()

    def _tool(self, name: str) -> WorkflowTool | None:
        return next((tool for tool in self._saga().tools if tool.name == name), None)

    def _eligible_tool(self, name: str) -> WorkflowTool | None:
        tool = self._tool(name)
        return tool if tool is not None and self._is_eligible(tool) else None

    def _is_eligible(self, tool: WorkflowTool) -> bool:
        under_tool_limit = self._tool_calls.get(tool.name, 0) < tool.max_calls
        under_global_limit = self._tool_call_total() < self._saga().max_tool_calls
        prerequisites_met = set(tool.prerequisites).issubset(self._successful_tools)
        return under_tool_limit and under_global_limit and prerequisites_met

    def _tool_call_total(self) -> int:
        return sum(self._tool_calls.values())

    def _success_requirements(self) -> frozenset[str]:
        return frozenset(tool.name for tool in self._saga().tools if tool.required_for_success)

    def _proof_requirements(self) -> frozenset[str]:
        return frozenset(tool.name for tool in self._saga().tools if tool.proof_for_success)

    def _terminal_ready(self) -> bool:
        proofs = self._proof_requirements()
        if self._saga().require_terminal_proof and not proofs:
            return False
        tools_ready = self._success_requirements().issubset(self._successful_tools)
        proofs_fresh = proofs.issubset(self._fresh_proofs)
        return tools_ready and proofs_fresh

    def _is_surely_done(self) -> bool:
        """Whether nothing is missing, although the agent never said so."""
        proven = bool(self._proof_requirements())
        return self._terminal_ready() and (proven or not self._may_repeat_a_step())

    def _may_repeat_a_step(self) -> bool:
        """Whether a step could be taken once more: one parcel booked where three are allowed."""
        return any(
            tool.kind == "effect" and 0 < self._tool_calls.get(tool.name, 0) < tool.max_calls
            for tool in self._saga().tools
        )

    def _required_tool(self, name: str) -> WorkflowTool:
        tool = self._tool(name)
        if tool is None:
            raise ValueError("tool was not advertised")
        return tool

    def _state(self) -> WorkflowState:
        if self._state_value is None:
            raise RuntimeError("workflow state is not initialized")
        return self._state_value

    def _saga(self) -> SagaWorkflowInput:
        if self._input is None:
            raise RuntimeError("workflow input is not initialized")
        return self._input


async def _answer_or_none[ResultT](call: workflow.ActivityHandle[ResultT]) -> ResultT | None:
    """Wait for an answer until the patience is over or somebody stops the run."""
    try:
        return await call
    except ActivityError as error:
        _raise_if_limits_too_high(error.cause)
    except asyncio.CancelledError:  # The answer came in together with the cancel.
        if not asks_first():
            raise
    return None


def _raise_if_limits_too_high(cause: BaseException | None) -> None:
    if isinstance(cause, ApplicationError) and cause.type == LIMITS_TOO_HIGH:
        raise cause from None


async def _until(condition: Callable[[], bool]) -> None:
    """Wait for it, also when somebody cancels the run meanwhile. 0.2.0 closed the run then."""
    while not condition():
        try:
            await workflow.wait_condition(condition)
        except asyncio.CancelledError:
            if not asks_first():
                raise


def _needs_a_person(request: ToolActivityRequest, result: ToolActivityResult) -> bool:
    """An undo has to get done. About a step it is enough to know. 0.2.0 didn't insist on that."""
    if request.is_undo():
        return result.outcome != "succeeded"
    return result.outcome == "unresolved" and asks_first()


def _require_fitting(
    resolution: HumanCompensationResolution, waiting_for: ToolActivityRequest
) -> None:
    if resolution.operation_id != waiting_for.identity().operation_id:
        raise _refusal("The run is not waiting for a decision on this operation.")
    if resolution.decision == "give_up" and waiting_for.is_undo():
        message = "An undo can't be given up: the step it undoes did happen."
        raise _refusal(message, "HumanResolutionRejected")


def _refusal(message: str, kind: str = "HumanResolutionStale") -> ApplicationError:
    return ApplicationError(message, type=kind, non_retryable=True)


def _for_show(details: JsonObject) -> JsonObject:
    """Hide the secrets, and leave out what is too big. Temporal's history still has it all."""
    try:
        return hide_secrets(details)
    except JsonPayloadError:  # Arguments and a receipt that are each fine can be too much together.
        left_out = {"arguments": None, "public_receipt": None, "left_out": "too big to show"}
        return cast(JsonObject, {**details, **left_out})


def _read_details(
    tool: WorkflowTool, request: ToolActivityRequest, result: ToolActivityResult
) -> JsonObject:
    about = {
        "declared_kind": "read",
        "proof_for_success": tool.proof_for_success,
        "verified": _receipt_verified(result.receipt),
    }
    return cast(JsonObject, {**operation_details(request, result), **about})


def _workflow_event(
    state: WorkflowState,
    kind: str,
    details: JsonObject,
    after_status: SagaStatus,
) -> WorkflowEvent:
    return WorkflowEvent(
        seq=len(state.events) + 1,
        kind=kind,
        details=details,
        recorded_at=workflow.now(),
        before_status=state.status,
        after_status=after_status,
    )


def _receipt_verified(receipt: JsonObject | None) -> bool:
    return receipt is not None and receipt.get("verified") is True


def _proposal_kind(proposal: object) -> str:
    if isinstance(proposal, ToolCall):
        return "tool_call"
    if isinstance(proposal, Finish):
        return "finish"
    return "invalid"


def _normalize_proof_result(tool: WorkflowTool, result: ToolActivityResult) -> ToolActivityResult:
    if (
        tool.proof_for_success
        and result.outcome == "succeeded"
        and not _receipt_verified(result.receipt)
    ):
        return ToolActivityResult.failed("terminal_proof_failed")
    return result


def _human_verification_request(
    state: WorkflowState,
    resolution: HumanCompensationResolution,
) -> HumanResolutionVerificationRequest:
    return HumanResolutionVerificationRequest(
        saga_id=state.saga_id,
        operation_id=resolution.operation_id,
        based_on_event_seq=resolution.based_on_event_seq,
        authorization_reference=resolution.authorization_reference,
        decision=resolution.decision,
        receipt=resolution.receipt,
    )
