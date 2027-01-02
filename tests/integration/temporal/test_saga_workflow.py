from __future__ import annotations

import asyncio
from collections import Counter, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from itertools import count
from typing import cast

import pytest
import pytest_asyncio
from temporalio import activity
from temporalio.client import WorkflowHandle, WorkflowUpdateFailedError
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from agentic_saga.contracts.actions import AgentProposal, Finish, ToolCall
from agentic_saga.contracts.common import JsonObject
from agentic_saga.contracts.runtime import SagaGoal, SagaStatus
from agentic_saga.temporal import project_run_trace
from agentic_saga.temporal.contracts import (
    AgentDecisionRequest,
    AgentDecisionResult,
    HumanCompensationResolution,
    HumanResolutionVerificationRequest,
    HumanResolutionVerificationResult,
    ReconciliationActivityResult,
    SagaWorkflowInput,
    ToolActivityRequest,
    ToolActivityResult,
    WorkflowState,
    WorkflowTool,
)
from agentic_saga.temporal.delivery import BUSINESS_TOOL_ACTIVITY, RECONCILIATION_ACTIVITY
from agentic_saga.temporal.worker import saga_workflow_runner
from agentic_saga.temporal.workflow import (
    AGENT_DECISION_ACTIVITY,
    HUMAN_RESOLUTION_ACTIVITY,
    AgenticSagaWorkflow,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.temporal]
_IDS = count(1)
_NO_ANSWER = "no_answer"


@dataclass
class ScenarioActivities:
    decisions: deque[str]
    outcomes: dict[str, ToolActivityResult]
    fail_first: dict[str, int] = field(default_factory=dict)
    busy_first: dict[str, int] = field(default_factory=dict)
    fail_always: frozenset[str] = frozenset()
    reconciliation_fail: bool = False
    stale_decision: bool = False
    calls: list[ToolActivityRequest] = field(default_factory=list)
    decision_requests: list[AgentDecisionRequest] = field(default_factory=list)
    attempts: Counter[str] = field(default_factory=Counter)
    reconciliation_outcomes: dict[str, ReconciliationActivityResult] = field(default_factory=dict)
    reconciliation_calls: list[ToolActivityRequest] = field(default_factory=list)
    timeline: list[str] = field(default_factory=list)
    decision_arguments: dict[str, JsonObject] = field(default_factory=dict)
    verification_result: HumanResolutionVerificationResult = field(
        default_factory=lambda: HumanResolutionVerificationResult.accepted(
            trusted_actor="operator_1",
            authorization_id="authz_1234567890abcdef",
        )
    )
    verification_calls: list[HumanResolutionVerificationRequest] = field(default_factory=list)
    second_check_may_end: asyncio.Event | None = None
    time_limits: set[timedelta | None] = field(default_factory=set)

    @activity.defn(name=AGENT_DECISION_ACTIVITY)
    async def decide(self, request: AgentDecisionRequest) -> AgentDecisionResult:
        self.decision_requests.append(request)
        self.time_limits.add(activity.info().start_to_close_timeout)
        choice = self.decisions.popleft() if self.decisions else _NO_ANSWER
        if choice == _NO_ANSWER:
            raise ApplicationError("the model is busy", type="AgentDriverFailure")
        proposal_id = f"proposal_{request.saga_seq:08d}"
        based_on = request.saga_seq - 1 if self.stale_decision else request.saga_seq
        proposal: AgentProposal
        if choice == "finish":
            proposal = Finish(
                proposal_id=proposal_id,
                based_on_saga_seq=based_on,
                rationale="The requested effects are confirmed.",
                target_status="succeeded_verified",
            )
        else:
            proposal = ToolCall(
                proposal_id=proposal_id,
                tool_name=choice,
                arguments=self.decision_arguments.get(choice, {"order_id": "order_1"}),
                based_on_saga_seq=based_on,
                rationale="Choose one currently eligible effect.",
            )
        return AgentDecisionResult(proposal=proposal)

    @activity.defn(name=BUSINESS_TOOL_ACTIVITY)
    async def execute(self, request: ToolActivityRequest) -> ToolActivityResult:
        name = request.tool_name()
        self.calls.append(request)
        self.timeline.append(f"tool:{name}")
        self.attempts[name] += 1
        self.time_limits.add(activity.info().start_to_close_timeout)
        if name in self.fail_always:
            raise ApplicationError("exhausted test failure", type="PermanentToolFailure")
        if self.attempts[name] <= self.fail_first.get(name, 0):
            raise ApplicationError("retryable test failure", type="TransientToolFailure")
        if self.attempts[name] <= self.busy_first.get(name, 0):
            return ToolActivityResult.failed("provider_busy")
        return self.outcomes[name]

    @activity.defn(name=RECONCILIATION_ACTIVITY)
    async def reconcile(self, request: ToolActivityRequest) -> ReconciliationActivityResult:
        self.reconciliation_calls.append(request)
        self.timeline.append(f"reconcile:{request.tool_name()}")
        self.time_limits.add(activity.info().start_to_close_timeout)
        if self.reconciliation_fail:
            raise ApplicationError("reconciliation failed", type="ReconciliationFailure")
        return self.reconciliation_outcomes[request.tool_name()]

    @activity.defn(name=HUMAN_RESOLUTION_ACTIVITY)
    async def verify_human_resolution(
        self, request: HumanResolutionVerificationRequest
    ) -> HumanResolutionVerificationResult:
        self.verification_calls.append(request)
        self.time_limits.add(activity.info().start_to_close_timeout)
        if self.second_check_may_end is not None and len(self.verification_calls) == 2:
            await self.second_check_may_end.wait()
        return self.verification_result


@pytest_asyncio.fixture(scope="module")
async def temporal_environment() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter
    ) as environment:
        yield environment


def _goal() -> SagaGoal:
    return SagaGoal(goal_id="checkout", text="Complete checkout safely.", context={})


def _effect(
    name: str,
    compensation: str,
    *,
    prerequisites: tuple[str, ...] = (),
    max_calls: int = 1,
    required: bool = True,
) -> WorkflowTool:
    return WorkflowTool(
        name=name,
        kind="effect",
        compensation_tool=compensation,
        prerequisites=prerequisites,
        max_calls=max_calls,
        required_for_success=required,
    )


def _read(
    name: str,
    *,
    proof: bool = False,
    prerequisites: tuple[str, ...] = (),
    max_calls: int = 1,
) -> WorkflowTool:
    return WorkflowTool(
        name=name,
        kind="read",
        proof_for_success=proof,
        prerequisites=prerequisites,
        max_calls=max_calls,
    )


def _input(
    *tools: WorkflowTool,
    max_agent_turns: int = 10,
    max_tool_calls: int = 10,
    require_proof: bool = False,
) -> SagaWorkflowInput:
    suffix = next(_IDS)
    return SagaWorkflowInput(
        saga_id=f"saga_{suffix:016d}",
        goal=_goal(),
        tools=tools,
        max_agent_turns=max_agent_turns,
        max_tool_calls=max_tool_calls,
        # Most scenarios model effects without a proof read; opt out explicitly.
        require_terminal_proof=require_proof,
    )


def _impatient(saga: SagaWorkflowInput) -> SagaWorkflowInput:
    """Try everything once, so that what is unclear is for a person right away."""
    return saga.model_copy(update={"patience_seconds": 0})


@asynccontextmanager
async def _running(
    environment: WorkflowEnvironment,
    activities: ScenarioActivities,
    workflow_input: SagaWorkflowInput,
) -> AsyncIterator[WorkflowHandle[AgenticSagaWorkflow, WorkflowState]]:
    task_queue = f"agentic-saga-{workflow_input.saga_id}"
    worker = Worker(
        environment.client,
        task_queue=task_queue,
        workflows=[AgenticSagaWorkflow],
        activities=[
            activities.decide,
            activities.execute,
            activities.reconcile,
            activities.verify_human_resolution,
        ],
        workflow_runner=saga_workflow_runner(),
    )
    async with worker:
        handle = await environment.client.start_workflow(
            AgenticSagaWorkflow.run,
            workflow_input,
            id=workflow_input.saga_id,
            task_queue=task_queue,
        )
        yield handle


async def test_happy_path_finishes_after_confirmed_effects(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "charge", "finish")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "charge": ToolActivityResult.succeeded({"charge": "c1"}),
        },
    )
    workflow_input = _input(_effect("reserve", "release"), _effect("charge", "refund"))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.SUCCEEDED_VERIFIED
    assert result.events[-1].after_status is SagaStatus.SUCCEEDED_VERIFIED
    decisions = [event for event in result.events if event.kind == "agent_decision"]
    assert [event.details["proposal_kind"] for event in decisions] == [
        "tool_call",
        "tool_call",
        "finish",
    ]
    assert all("rationale" not in event.details for event in decisions)
    assert [call.tool_name() for call in activities.calls] == ["reserve", "charge"]


async def test_business_failure_compensates_in_reverse_order(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "charge", "ship")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "charge": ToolActivityResult.succeeded({"charge": "c1"}),
            "ship": ToolActivityResult.failed("carrier_rejected"),
            "refund": ToolActivityResult.succeeded({"refund": "f1"}),
            "release": ToolActivityResult.succeeded({"release": "x1"}),
        },
    )
    workflow_input = _input(
        _effect("reserve", "release"),
        _effect("charge", "refund"),
        _effect("ship", "cancel_ship"),
    )

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.COMPENSATED_VERIFIED
    assert result.events[-1].after_status is SagaStatus.COMPENSATED_VERIFIED
    assert result.events[-2].kind == "compensation_completed"
    assert result.events[-2].details == {
        "compensated_operation_ids": tuple(
            entry.forward_identity.operation_id for entry in reversed(result.compensations)
        ),
        "order": "reverse_forward",
        "target_status": "compensated_verified",
    }
    assert not any(event.kind == "compensation_verified" for event in result.events)
    assert [call.tool_name() for call in activities.calls] == [
        "reserve",
        "charge",
        "ship",
        "refund",
        "release",
    ]


async def test_unknown_forward_outcome_stops_before_later_effects(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "charge")),
        outcomes={"reserve": ToolActivityResult.unresolved("provider_outcome_unknown")},
        reconciliation_outcomes={
            "reserve": ReconciliationActivityResult.unresolved("pending", "provider_still_pending")
        },
    )
    workflow_input = _impatient(_input(_effect("reserve", "release"), _effect("charge", "refund")))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        waiting = await _wait_for_human(handle)

    assert waiting.events[-1].after_status is SagaStatus.HUMAN_REQUIRED
    assert waiting.human_required_reason == "provider_still_pending"
    assert [call.tool_name() for call in activities.calls] == ["reserve"]
    assert len(activities.reconciliation_calls) == 1


async def test_unresolved_compensation_waits_for_validated_update_then_resumes(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "ship")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "ship": ToolActivityResult.failed("carrier_rejected"),
            "release": ToolActivityResult.unresolved("release_outcome_unknown"),
        },
        reconciliation_outcomes={
            "release": ReconciliationActivityResult.unresolved("pending", "release_outcome_unknown")
        },
    )
    workflow_input = _impatient(
        _input(_effect("reserve", "release"), _effect("ship", "cancel_ship"))
    )

    async with _running(temporal_environment, activities, workflow_input) as handle:
        state = await _wait_for_human(handle)
        unresolved = next(item for item in state.compensations if item.state == "unresolved")
        invalid = HumanCompensationResolution(
            operation_id=unresolved.compensation_identity.operation_id,
            based_on_event_seq=len(state.events) - 1,
            authorization_reference="authz_1234567890abcdef",
            receipt={"operator_confirmation": "released"},
        )
        with pytest.raises(WorkflowUpdateFailedError):
            await handle.execute_update(AgenticSagaWorkflow.resolve_compensation, invalid)
        resolution = HumanCompensationResolution(
            operation_id=unresolved.compensation_identity.operation_id,
            based_on_event_seq=len(state.events),
            authorization_reference="authz_1234567890abcdef",
            receipt={"operator_confirmation": "released"},
        )
        await handle.execute_update(AgenticSagaWorkflow.resolve_compensation, resolution)
        result = await handle.result()

    assert result.status is SagaStatus.COMPENSATED_VERIFIED
    human_event = next(event for event in result.events if event.kind == "human_resolved")
    assert human_event.details["actor"] == "operator_1"
    assert human_event.details["authorization_id"] == "authz_1234567890abcdef"
    assert len(activities.verification_calls) == 1


async def test_stale_agent_proposal_is_rejected_before_dispatch(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve",)),
        outcomes={},
        stale_decision=True,
    )
    workflow_input = _input(_effect("reserve", "release"))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.ABORTED_CLEAN
    assert result.events[-2].details["reason_code"] == "stale_agent_proposal"
    assert activities.calls == []


async def test_failed_compensation_blocks_remaining_recovery_and_proof_until_resolved(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "charge", "ship")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "charge": ToolActivityResult.succeeded({"charge": "c1"}),
            "ship": ToolActivityResult.failed("carrier_rejected"),
            "refund": ToolActivityResult.failed("provider_confirmed_no_effect"),
            "release": ToolActivityResult.succeeded({"release": "x1"}),
        },
    )
    tools = (
        _effect("reserve", "release"),
        _effect("charge", "refund"),
        _effect("ship", "cancel_ship"),
    )

    async with _running(temporal_environment, activities, _impatient(_input(*tools))) as handle:
        state = await _wait_for_human(handle)
        assert state.human_required_reason == "provider_confirmed_no_effect"
        assert [item.state for item in state.compensations] == ["pending", "unresolved"]
        assert not any(event.kind == "compensation_completed" for event in state.events)
        assert [call.tool_name() for call in activities.calls] == [
            "reserve",
            "charge",
            "ship",
            "refund",
        ]
        resolution = HumanCompensationResolution(
            operation_id=state.compensations[-1].compensation_identity.operation_id,
            based_on_event_seq=len(state.events),
            authorization_reference="authz_1234567890abcdef",
            receipt={"operator_confirmation": "refund_completed"},
        )
        await handle.execute_update(AgenticSagaWorkflow.resolve_compensation, resolution)
        result = await handle.result()

    assert result.status is SagaStatus.COMPENSATED_VERIFIED
    assert all(item.state == "succeeded" for item in result.compensations)
    assert activities.calls[-1].tool_name() == "release"
    kinds = [event.kind for event in result.events]
    assert kinds.index("human_resolved") < kinds.index("compensation_completed")
    assert len(activities.verification_calls) == 1


async def test_unadvertised_agent_tool_is_rejected_before_dispatch(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(decisions=deque(("rogue",)), outcomes={})
    workflow_input = _input(_effect("reserve", "release"))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.ABORTED_CLEAN
    assert result.events[-2].details["reason_code"] == "ineligible_agent_tool"
    assert activities.calls == []


async def test_premature_finish_is_rejected_without_terminal_proof(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(decisions=deque(("finish",)), outcomes={})
    workflow_input = _input(_effect("reserve", "release"))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.ABORTED_CLEAN
    assert result.events[-2].details["reason_code"] == "terminal_proof_missing"


_RESERVE = _effect("reserve", "release")
_BOOK_THREE = _effect("book", "cancel", max_calls=3)
_WRAP = _effect("wrap", "unwrap", required=False)
_CHECK = _read("check", proof=True)


@dataclass(frozen=True)
class _Stop:
    """One way a run can stop without its agent saying that it is done."""

    reason: str
    last_choice: tuple[str, ...] = ()
    turns_left: int = 1
    calls_left: int = 1


_ways_to_stop = pytest.mark.parametrize(
    "stop",
    [
        _Stop("ineligible_agent_tool", last_choice=("not_on_offer",)),
        _Stop("agent_decision_failed"),
        _Stop("agent_turn_limit_exhausted", turns_left=0),
        _Stop("ineligible_agent_tool", last_choice=("one_more",), calls_left=0),
    ],
    ids=["wrong pick", "silent agent", "turns used up", "calls used up"],
)


async def _run_without_a_finish(
    environment: WorkflowEnvironment,
    tools: tuple[WorkflowTool, ...],
    steps: tuple[str, ...],
    stop: _Stop,
) -> tuple[WorkflowState, list[str]]:
    names = {name for tool in tools for name in (tool.name, tool.compensation_tool or tool.name)}
    activities = ScenarioActivities(
        decisions=deque(steps + stop.last_choice),
        outcomes={name: ToolActivityResult.succeeded({"verified": True}) for name in names},
    )
    limits = {
        "max_agent_turns": len(steps) + stop.turns_left,
        "max_tool_calls": len(steps) + stop.calls_left,
    }

    async with _running(environment, activities, _impatient(_input(*tools, **limits))) as handle:
        result = await handle.result()
    return result, [call.tool_name() for call in activities.calls]


@_ways_to_stop
@pytest.mark.parametrize(
    ("tools", "steps"),
    [
        ((_RESERVE,), ("reserve",)),
        ((_RESERVE, _CHECK), ("reserve", "check")),
        ((_BOOK_THREE,), ("book", "book", "book")),
        ((_BOOK_THREE, _CHECK), ("book", "check")),
        ((_RESERVE, _WRAP), ("reserve",)),
        ((_RESERVE, _read("look", max_calls=3)), ("look", "reserve")),
    ],
    ids=[
        "every step is done",
        "done and proven",
        "done as often as allowed",
        "could be done again, but it is proven",
        "only an optional step is missing",
        "only a look could be taken again",
    ],
)
async def test_finished_work_stands_when_the_agent_does_not_finish(
    temporal_environment: WorkflowEnvironment,
    tools: tuple[WorkflowTool, ...],
    steps: tuple[str, ...],
    stop: _Stop,
) -> None:
    result, calls = await _run_without_a_finish(temporal_environment, tools, steps, stop)

    assert result.status is SagaStatus.SUCCEEDED_VERIFIED
    assert calls == list(steps)
    assert result.events[-2].details["reason_code"] == stop.reason


@_ways_to_stop
@pytest.mark.parametrize(
    ("tools", "steps", "undos"),
    [
        ((_RESERVE, _effect("charge", "refund")), ("reserve",), ("release",)),
        ((_RESERVE, _CHECK), ("reserve",), ("release",)),
        ((_RESERVE, _CHECK, _WRAP), ("reserve", "check", "wrap"), ("unwrap", "release")),
        ((_BOOK_THREE,), ("book",), ("cancel",)),
    ],
    ids=[
        "a step is missing",
        "nobody has read the proof",
        "the proof is older than the last step",
        "a step could be done again, and there is no proof",
    ],
)
async def test_unfinished_work_is_undone_when_the_agent_does_not_finish(
    temporal_environment: WorkflowEnvironment,
    tools: tuple[WorkflowTool, ...],
    steps: tuple[str, ...],
    undos: tuple[str, ...],
    stop: _Stop,
) -> None:
    result, calls = await _run_without_a_finish(temporal_environment, tools, steps, stop)

    assert result.status is SagaStatus.COMPENSATED_VERIFIED
    assert calls == [*steps, *undos]
    rejected = next(event for event in result.events if event.kind == "guard_rejected")
    assert rejected.details["reason_code"] == stop.reason


async def test_a_busy_agent_is_asked_again_and_nothing_is_undone(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", _NO_ANSWER, _NO_ANSWER, _NO_ANSWER, "charge", "finish")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "charge": ToolActivityResult.succeeded({"charge": "c1"}),
            "release": ToolActivityResult.succeeded({"release": "x1"}),
        },
    )
    tools = (_effect("reserve", "release"), _effect("charge", "refund"))

    async with _running(temporal_environment, activities, _input(*tools)) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.SUCCEEDED_VERIFIED
    assert [call.tool_name() for call in activities.calls] == ["reserve", "charge"]


@pytest.mark.parametrize(
    ("settings", "questions", "waited"),
    [({}, 16, timedelta(minutes=10)), ({"patience_seconds": 0}, 1, timedelta(0))],
    ids=["ten minutes unless told otherwise", "no patience"],
)
async def test_patience_is_how_long_a_silent_agent_is_asked_again(
    temporal_environment: WorkflowEnvironment,
    settings: dict[str, int],
    questions: int,
    waited: timedelta,
) -> None:
    activities = ScenarioActivities(decisions=deque(), outcomes={})
    workflow_input = _input(_effect("reserve", "release")).model_copy(update=settings)

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()

    assert len(activities.decision_requests) == questions
    gave_up_after = result.events[-1].recorded_at - result.events[0].recorded_at
    assert waited <= gave_up_after < waited + timedelta(minutes=1)


@pytest.mark.parametrize(
    ("settings", "limit"),
    [({}, timedelta(seconds=60)), ({"call_timeout_seconds": 5}, timedelta(seconds=5))],
)
async def test_every_call_gets_the_same_time_limit(
    temporal_environment: WorkflowEnvironment, settings: dict[str, int], limit: timedelta
) -> None:
    """The agent, a look, a step, an undo, the look-up after it, and the check of a person."""
    activities = ScenarioActivities(
        decisions=deque(("look", "reserve", "ship")),
        outcomes={
            "look": ToolActivityResult.succeeded({"seen": True}),
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "ship": ToolActivityResult.failed("carrier_rejected"),
            "release": ToolActivityResult.unresolved("release_outcome_unknown"),
        },
        reconciliation_outcomes={
            "release": ReconciliationActivityResult.unresolved("pending", "release_outcome_unknown")
        },
    )
    tools = (_read("look"), _effect("reserve", "release"), _effect("ship", "recall"))
    workflow_input = _impatient(_input(*tools)).model_copy(update=settings)

    async with _running(temporal_environment, activities, workflow_input) as handle:
        await _answer(handle, await _wait_for_human(handle))
        await handle.result()

    assert activities.time_limits == {limit}


async def test_a_read_that_does_not_answer_is_asked_again_and_nothing_is_undone(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("charge", "verify", "finish")),
        outcomes={
            "charge": ToolActivityResult.succeeded({"charge": "c1"}),
            "verify": ToolActivityResult.succeeded({"verified": True}),
            "refund": ToolActivityResult.succeeded({"refund": "f1"}),
        },
        fail_first={"verify": 3},
    )
    tools = (_effect("charge", "refund"), _read("verify", proof=True, prerequisites=("charge",)))

    async with _running(temporal_environment, activities, _input(*tools)) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.SUCCEEDED_VERIFIED
    assert activities.attempts == {"charge": 1, "verify": 4}


@pytest.mark.parametrize(
    ("busy", "charge", "ending"),
    [
        (
            "charge",
            ToolActivityResult.succeeded({"charge": "c1"}),
            SagaStatus.SUCCEEDED_VERIFIED,
        ),
        (
            "release",
            ToolActivityResult.failed("provider_confirmed_no_effect"),
            SagaStatus.COMPENSATED_VERIFIED,
        ),
    ],
    ids=["a step", "an undo"],
)
async def test_a_busy_provider_is_tried_again(
    temporal_environment: WorkflowEnvironment,
    busy: str,
    charge: ToolActivityResult,
    ending: SagaStatus,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "charge", "finish")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "charge": charge,
            "release": ToolActivityResult.succeeded({"release": "x1"}),
        },
        busy_first={busy: 3},
    )
    tools = (_effect("reserve", "release"), _effect("charge", "refund"))

    async with _running(temporal_environment, activities, _input(*tools)) as handle:
        result = await handle.result()

    assert activities.attempts[busy] == 4
    assert result.status is ending


async def test_a_provider_that_stays_busy_is_tried_for_ten_minutes_with_growing_waits(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve",)), outcomes={}, busy_first={"reserve": 100}
    )
    workflow_input = _input(_effect("reserve", "release"))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()
        waits = [
            event.timer_started_event_attributes.start_to_fire_timeout.seconds
            async for event in handle.fetch_history_events()
            if event.HasField("timer_started_event_attributes")
        ]

    assert waits == [1, 2, 4, 8, 16, 32, *[60] * 9]
    assert activities.attempts["reserve"] == len(waits) + 1
    assert result.status is SagaStatus.ABORTED_CLEAN


async def test_a_cancel_while_the_provider_is_busy_undoes_the_finished_steps(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "charge")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "release": ToolActivityResult.succeeded({"release": "x1"}),
        },
        busy_first={"charge": 100},
    )
    tools = (_effect("reserve", "release"), _effect("charge", "refund"))

    async with _running(temporal_environment, activities, _input(*tools)) as handle:
        await _until_a_timer_runs(handle)
        await handle.cancel()
        result = await handle.result()

    assert result.status is SagaStatus.COMPENSATED_VERIFIED
    assert activities.timeline == ["tool:reserve", "tool:charge", "tool:release"]


async def _until_a_timer_runs(handle: WorkflowHandle[AgenticSagaWorkflow, WorkflowState]) -> None:
    async with asyncio.timeout(10):
        while True:
            async for event in handle.fetch_history_events():
                if event.HasField("timer_started_event_attributes"):
                    return
            await asyncio.sleep(0.01)


async def test_default_policy_blocks_an_unproven_success(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "finish")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "release": ToolActivityResult.succeeded({"released": True}),
        },
    )
    workflow_input = _input(_effect("reserve", "release"), require_proof=True)

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()

    assert result.status is not SagaStatus.SUCCEEDED_VERIFIED
    assert any(
        event.details.get("reason_code") == "terminal_proof_missing" for event in result.events
    )


async def test_read_or_proof_tool_creates_no_compensation_obligation(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("verify", "finish")),
        outcomes={"verify": ToolActivityResult.succeeded({"verified": True})},
    )
    workflow_input = _input(_read("verify"))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.SUCCEEDED_VERIFIED
    assert result.compensations == ()
    trace = project_run_trace(result, definition_version="read-test-v1")
    observed = next(event for event in trace.events if event.event_type == "read_observed")
    assert observed.tool_name == "verify"
    assert observed.event_type == "read_observed"
    assert observed.redacted_output is not None
    assert observed.redacted_output["kind"] == "read_observed"


async def test_next_agent_turn_receives_prior_public_result_evidence(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("verify", "finish")),
        outcomes={"verify": ToolActivityResult.succeeded({"verified": True})},
    )
    workflow_input = _input(_read("verify"))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        await handle.result()

    observation = activities.decision_requests[1]
    evidence = observation.state.events[-1].details
    receipt = cast(JsonObject, evidence["public_receipt"])
    assert receipt["verified"] is True
    assert observation.remaining_turns == workflow_input.max_agent_turns - 1


async def _wait_for_human(
    handle: WorkflowHandle[AgenticSagaWorkflow, WorkflowState],
    after: WorkflowState | None = None,
) -> WorkflowState:
    seen = 0 if after is None else len(after.events)
    async with asyncio.timeout(10):
        while True:
            state = await handle.query(AgenticSagaWorkflow.state)
            if state.status is SagaStatus.HUMAN_REQUIRED and len(state.events) > seen:
                return state
            await asyncio.sleep(0.01)


async def test_activity_retry_reuses_the_same_idempotency_identity(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "finish")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "release": ToolActivityResult.succeeded({"released": True}),
        },
        fail_first={"reserve": 1},
        reconciliation_outcomes={
            "reserve": ReconciliationActivityResult.confirmed_no_effect("not_found")
        },
    )
    workflow_input = _input(_effect("reserve", "release"))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()

    identities = [call.identity().idempotency_key for call in activities.calls]
    assert result.status is SagaStatus.SUCCEEDED_VERIFIED
    assert len(identities) == 2
    assert len(set(identities)) == 1


async def test_lost_response_reconciles_once_without_duplicate_effect(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("charge", "finish")),
        outcomes={"charge": ToolActivityResult.unresolved("provider_outcome_unknown")},
        reconciliation_outcomes={
            "charge": ReconciliationActivityResult.confirmed_effect({"charge": "c1"})
        },
    )
    workflow_input = _input(_effect("charge", "refund"))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.SUCCEEDED_VERIFIED
    assert [call.tool_name() for call in activities.calls] == ["charge"]
    assert len(activities.reconciliation_calls) == 1
    assert result.compensations[0].forward_receipt["charge"] == "c1"


async def test_nothing_is_undone_while_nobody_knows_whether_a_step_happened(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "charge")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "charge": ToolActivityResult.unresolved("provider_outcome_unknown"),
        },
        reconciliation_outcomes={
            "charge": ReconciliationActivityResult.unresolved(
                "conflict", "provider_evidence_conflicts"
            )
        },
    )
    workflow_input = _impatient(_input(_effect("reserve", "release"), _effect("charge", "refund")))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        waiting = await _wait_for_human(handle)

    assert waiting.human_required_reason == "provider_evidence_conflicts"
    assert activities.timeline == ["tool:reserve", "tool:charge", "reconcile:charge"]
    assert waiting.compensations[0].state == "pending"


async def test_confirmed_no_effect_compensates_prior_proven_work(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "charge")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "charge": ToolActivityResult.unresolved("provider_outcome_unknown"),
            "release": ToolActivityResult.succeeded({"release": "r1"}),
        },
        reconciliation_outcomes={
            "charge": ReconciliationActivityResult.confirmed_no_effect("declined", final=True)
        },
    )
    workflow_input = _impatient(_input(_effect("reserve", "release"), _effect("charge", "refund")))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.COMPENSATED_VERIFIED
    assert activities.timeline == [
        "tool:reserve",
        "tool:charge",
        "reconcile:charge",
        "tool:release",
    ]


async def test_confirmed_no_effect_clean_aborts_without_prior_work(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("charge",)),
        outcomes={"charge": ToolActivityResult.unresolved("provider_outcome_unknown")},
        reconciliation_outcomes={
            "charge": ReconciliationActivityResult.confirmed_no_effect("declined", final=True)
        },
    )
    workflow_input = _impatient(_input(_effect("charge", "refund")))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.ABORTED_CLEAN
    assert activities.timeline == ["tool:charge", "reconcile:charge"]


async def test_exhausted_effect_activity_reconciles_same_identity(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("charge", "finish")),
        outcomes={},
        fail_always=frozenset({"charge"}),
        reconciliation_outcomes={
            "charge": ReconciliationActivityResult.confirmed_effect({"charge": "c1"})
        },
    )
    workflow_input = _input(_effect("charge", "refund"))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.SUCCEEDED_VERIFIED
    (sent,), (asked,) = activities.calls, activities.reconciliation_calls
    assert asked.identity() == sent.identity()


async def test_exhausted_read_activity_is_a_definite_failure(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("lookup",)),
        outcomes={},
        fail_always=frozenset({"lookup"}),
    )

    async with _running(temporal_environment, activities, _input(_read("lookup"))) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.ABORTED_CLEAN
    assert activities.reconciliation_calls == []


async def test_reconciliation_activity_failure_requires_human(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("charge",)),
        outcomes={"charge": ToolActivityResult.unresolved("provider_outcome_unknown")},
        reconciliation_fail=True,
    )

    workflow_input = _impatient(_input(_effect("charge", "refund")))

    async with _running(temporal_environment, activities, workflow_input) as handle:
        waiting = await _wait_for_human(handle)

    assert waiting.human_required_reason == "reconciliation_activity_failed"


async def test_nothing_is_undone_while_the_question_about_a_step_fails(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "charge")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "charge": ToolActivityResult.unresolved("provider_outcome_unknown"),
        },
        reconciliation_fail=True,
    )
    tools = (_effect("reserve", "release"), _effect("charge", "refund"))

    async with _running(temporal_environment, activities, _impatient(_input(*tools))) as handle:
        waiting = await _wait_for_human(handle)

    assert waiting.human_required_reason == "reconciliation_activity_failed"
    assert activities.timeline == ["tool:reserve", "tool:charge", "reconcile:charge"]
    assert waiting.compensations[0].state == "pending"


async def test_prerequisites_and_global_budget_are_enforced_before_dispatch(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "charge")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "release": ToolActivityResult.succeeded({"released": True}),
        },
    )
    tools = (
        _effect("reserve", "release"),
        _effect("charge", "refund", prerequisites=("reserve",)),
    )

    async with _running(
        temporal_environment, activities, _input(*tools, max_tool_calls=1)
    ) as handle:
        result = await handle.result()

    assert activities.decision_requests[0].available_tools == ("reserve",)
    assert activities.decision_requests[1].remaining_tool_calls == 0
    assert result.status is SagaStatus.COMPENSATED_VERIFIED


async def test_false_proof_cannot_finish(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("verify", "finish")),
        outcomes={"verify": ToolActivityResult.succeeded({"verified": False})},
    )

    async with _running(
        temporal_environment, activities, _input(_read("verify", proof=True))
    ) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.ABORTED_CLEAN


async def test_effect_invalidates_prior_proof_and_finish_control(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("verify", "charge", "finish")),
        outcomes={
            "verify": ToolActivityResult.succeeded({"verified": True}),
            "charge": ToolActivityResult.succeeded({"charge": "c1"}),
            "refund": ToolActivityResult.succeeded({"refunded": True}),
        },
    )
    tools = (_read("verify", proof=True), _effect("charge", "refund"))

    async with _running(temporal_environment, activities, _input(*tools)) as handle:
        result = await handle.result()

    assert activities.decision_requests[1].finish_allowed is False
    assert activities.decision_requests[2].finish_allowed is False
    assert result.status is SagaStatus.COMPENSATED_VERIFIED


async def test_failed_proof_compensates_prior_effect(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("charge", "verify")),
        outcomes={
            "charge": ToolActivityResult.succeeded({"charge": "c1"}),
            "verify": ToolActivityResult.succeeded({"verified": False}),
            "refund": ToolActivityResult.succeeded({"refund": "r1"}),
        },
    )
    tools = (
        _effect("charge", "refund"),
        _read("verify", proof=True, prerequisites=("charge",)),
    )

    async with _running(temporal_environment, activities, _input(*tools)) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.COMPENSATED_VERIFIED
    assert activities.timeline == ["tool:charge", "tool:verify", "tool:refund"]


async def test_fresh_proof_after_effect_allows_finish(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("charge", "verify", "finish")),
        outcomes={
            "charge": ToolActivityResult.succeeded({"charge": "c1"}),
            "verify": ToolActivityResult.succeeded({"verified": True}),
        },
    )
    tools = (
        _effect("charge", "refund"),
        _read("verify", proof=True, prerequisites=("charge",)),
    )

    async with _running(temporal_environment, activities, _input(*tools)) as handle:
        result = await handle.result()

    assert activities.decision_requests[-1].finish_allowed is True
    assert result.status is SagaStatus.SUCCEEDED_VERIFIED
    proof_event = next(
        event
        for event in result.events
        if event.kind == "forward_result" and event.details["tool_name"] == "verify"
    )
    assert proof_event.details["proof_for_success"] is True
    assert proof_event.details["verified"] is True
    assert result.events[-1].after_status is SagaStatus.SUCCEEDED_VERIFIED
    assert result.events[-1].recorded_at.utcoffset() is not None


async def test_exhausted_compensation_activity_waits_for_verified_human(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "ship")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "ship": ToolActivityResult.failed("carrier_rejected"),
        },
        fail_always=frozenset({"release"}),
        reconciliation_outcomes={
            "release": ReconciliationActivityResult.unresolved(
                "pending", "compensation_not_yet_proven"
            )
        },
    )
    tools = (_effect("reserve", "release"), _effect("ship", "cancel_ship"))

    async with _running(temporal_environment, activities, _impatient(_input(*tools))) as handle:
        state = await _wait_for_human(handle)
        unresolved = next(item for item in state.compensations if item.state == "unresolved")
        resolution = HumanCompensationResolution(
            operation_id=unresolved.compensation_identity.operation_id,
            based_on_event_seq=len(state.events),
            authorization_reference="authz_1234567890abcdef",
            receipt={"operator_confirmation": "released"},
        )
        await handle.execute_update(AgenticSagaWorkflow.resolve_compensation, resolution)
        result = await handle.result()

    assert state.human_required_reason == "compensation_not_yet_proven"
    assert activities.attempts["release"] == 1
    assert result.status is SagaStatus.COMPENSATED_VERIFIED


async def test_lost_compensation_response_reconciles_and_continues_unwind(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "charge", "ship")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "charge": ToolActivityResult.succeeded({"payment": "p1"}),
            "ship": ToolActivityResult.failed("carrier_rejected"),
            "release": ToolActivityResult.succeeded({"released": True}),
        },
        fail_always=frozenset({"refund"}),
        reconciliation_outcomes={
            "refund": ReconciliationActivityResult.confirmed_effect({"refunded": True})
        },
    )
    tools = (
        _effect("reserve", "release"),
        _effect("charge", "refund", prerequisites=("reserve",)),
        _effect("ship", "cancel_ship", prerequisites=("charge",)),
    )

    async with _running(temporal_environment, activities, _input(*tools)) as handle:
        result = await handle.result()

    assert result.status is SagaStatus.COMPENSATED_VERIFIED
    assert activities.attempts["refund"] == 1
    assert activities.attempts["release"] == 1
    assert [call.tool_name() for call in activities.reconciliation_calls] == ["refund"]
    event = next(item for item in result.events if item.kind == "reconciliation_result")
    assert event.details["direction"] == "compensation"
    assert event.details["compensates_operation_id"] is not None


async def test_returned_unknown_compensation_reconciles_before_human(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "ship")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "ship": ToolActivityResult.failed("carrier_rejected"),
            "release": ToolActivityResult.unresolved("provider_outcome_unknown"),
        },
        reconciliation_outcomes={
            "release": ReconciliationActivityResult.confirmed_effect({"released": True})
        },
    )
    tools = (_effect("reserve", "release"), _effect("ship", "cancel_ship"))

    async with _running(temporal_environment, activities, _input(*tools)) as handle:
        async with asyncio.timeout(10):
            result = await handle.result()

    assert result.status is SagaStatus.COMPENSATED_VERIFIED
    assert activities.timeline == [
        "tool:reserve",
        "tool:ship",
        "tool:release",
        "reconcile:release",
    ]
    (question,) = activities.reconciliation_calls
    assert question.is_undo()
    assert question.identity() == result.compensations[0].compensation_identity


async def test_unverified_human_resolution_is_rejected_and_remains_waiting(
    temporal_environment: WorkflowEnvironment,
) -> None:
    activities = ScenarioActivities(
        decisions=deque(("reserve", "ship")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "ship": ToolActivityResult.failed("carrier_rejected"),
            "release": ToolActivityResult.unresolved("release_outcome_unknown"),
        },
        reconciliation_outcomes={
            "release": ReconciliationActivityResult.unresolved("pending", "release_outcome_unknown")
        },
        verification_result=HumanResolutionVerificationResult.rejected("authorization_rejected"),
    )
    tools = (_effect("reserve", "release"), _effect("ship", "cancel_ship"))

    async with _running(temporal_environment, activities, _impatient(_input(*tools))) as handle:
        state = await _wait_for_human(handle)
        unresolved = next(item for item in state.compensations if item.state == "unresolved")
        resolution = HumanCompensationResolution(
            operation_id=unresolved.compensation_identity.operation_id,
            based_on_event_seq=len(state.events),
            authorization_reference="authz_1234567890abcdef",
            receipt={"operator_confirmation": "released"},
        )
        with pytest.raises(WorkflowUpdateFailedError):
            await handle.execute_update(AgenticSagaWorkflow.resolve_compensation, resolution)
        waiting = await handle.query(AgenticSagaWorkflow.state)

    assert waiting.status is SagaStatus.HUMAN_REQUIRED
    assert waiting.events[-1].after_status is SagaStatus.HUMAN_REQUIRED


@pytest.mark.parametrize("meanwhile", ["nothing", "the next pause", "the run is done"])
async def test_the_second_of_two_answers_is_refused_and_the_run_carries_on(
    temporal_environment: WorkflowEnvironment, meanwhile: str
) -> None:
    """The check of the second answer ends at once, in the next pause, or after the last undo."""
    unclear = ToolActivityResult.unresolved("outcome_unknown")
    activities = ScenarioActivities(
        decisions=deque(("reserve", "charge", "ship")),
        outcomes={
            "reserve": ToolActivityResult.succeeded({"reservation": "r1"}),
            "charge": ToolActivityResult.succeeded({"charge": "c1"}),
            "ship": ToolActivityResult.failed("carrier_rejected"),
            "refund": unclear,
            "release": unclear,
        },
        reconciliation_outcomes={
            name: ReconciliationActivityResult.unresolved("pending", "outcome_unknown")
            for name in ("refund", "release")
        },
        second_check_may_end=asyncio.Event(),
    )
    tools = (_RESERVE, _effect("charge", "refund"), _effect("ship", "recall"))
    second_check_ends = cast(asyncio.Event, activities.second_check_may_end).set

    async with _running(temporal_environment, activities, _impatient(_input(*tools))) as handle:
        async with asyncio.timeout(20):
            first_pause = await _wait_for_human(handle)
            answers = [asyncio.create_task(_answer(handle, first_pause)) for _ in range(2)]
            if meanwhile == "nothing":
                second_check_ends()
            second_pause = await _wait_for_human(handle, after=first_pause)
            if meanwhile == "the next pause":
                second_check_ends()
                await asyncio.wait(answers)
            await _answer(handle, second_pause)
            await _until_done(handle)
            second_check_ends()
            told = await asyncio.gather(*answers, return_exceptions=True)
            result = await handle.result()

    refusals = [answer for answer in told if isinstance(answer, WorkflowUpdateFailedError)]
    assert [cast(ApplicationError, refusal.cause).type for refusal in refusals] == [
        "HumanResolutionStale"
    ]
    assert len([event for event in result.events if event.kind == "human_resolved"]) == 2
    assert result.status is SagaStatus.COMPENSATED_VERIFIED


async def _until_done(handle: WorkflowHandle[AgenticSagaWorkflow, WorkflowState]) -> None:
    while True:
        state = await handle.query(AgenticSagaWorkflow.state)
        if state.status is SagaStatus.COMPENSATED_VERIFIED:
            return
        await asyncio.sleep(0.01)


async def _answer(
    handle: WorkflowHandle[AgenticSagaWorkflow, WorkflowState], pause: WorkflowState
) -> WorkflowState:
    unresolved = next(item for item in pause.compensations if item.state == "unresolved")
    resolution = HumanCompensationResolution(
        operation_id=unresolved.compensation_identity.operation_id,
        based_on_event_seq=len(pause.events),
        authorization_reference="authz_1234567890abcdef",
        receipt={"operator_confirmation": "released"},
    )
    return await handle.execute_update(AgenticSagaWorkflow.resolve_compensation, resolution)
