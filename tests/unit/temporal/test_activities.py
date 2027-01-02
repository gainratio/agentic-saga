from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Self, cast

import pytest
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator
from temporalio.api.failure.v1 import Failure
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.exceptions import ApplicationError

from agentic_saga.contracts.actions import AgentProposal, ToolCall
from agentic_saga.contracts.common import (
    Direction,
    JsonObject,
    Reversibility,
    thaw_json_object,
)
from agentic_saga.contracts.outcomes import (
    EffectConfirmed,
    EffectOutcome,
    NoEffectConfirmed,
    OutcomeUnknown,
    PartialEffectConfirmed,
    ReconcileConflict,
    ReconcileEffectConfirmed,
    ReconcileNoEffectConfirmed,
    ReconcilePending,
    ReconcileUnsupported,
    ReconciliationOutcome,
)
from agentic_saga.contracts.runtime import (
    AgentDriver,
    ExecutionBudget,
    SagaGoal,
    SagaObservation,
    SagaStatus,
    ToolDescriptor,
)
from agentic_saga.contracts.tools import (
    EffectContext,
    EffectToolDefinition,
    ReadToolDefinition,
    ReconcileContext,
    ToolCapabilities,
    ToolRegistry,
)
from agentic_saga.temporal.activities import TemporalActivities
from agentic_saga.temporal.contracts import (
    ActivityIdentity,
    AgentDecisionObservation,
    AgentDecisionRequest,
    CompensationActivityRequest,
    ForwardActivityRequest,
    ReconciliationActivityRequest,
    ToolActivityRequest,
    ToolCallCount,
    WorkflowEvent,
)

pytestmark = pytest.mark.asyncio
SAGA_ID = "saga_0123456789abcdef"
_LONG_NUMBER = 1234567812345670  # It passes the check of a card number, as one in ten does.
_SYNTHETIC_PRIVATE_VALUE = "Bearer synthetic-provider-secret"


class Command(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    amount: int = Field(strict=True, gt=0)


class ReadResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    available: int = Field(strict=True, ge=0)


class CompensationCommand(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    charge_id: str


class RefundInDollars(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    amount: float
    currency: Literal["usd"]


class Price(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    value: str
    currency: Literal["usd"]


class RefundOfPrice(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    price: Price


class RefundOfAnotherApi(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    amount: str = Field(alias="refundAmount")
    payment: str = Field(validation_alias=AliasChoices("paymentId", "id"))


class PartialRefund(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    amount: int
    charged: int

    @model_validator(mode="after")
    def refund_no_more_than_was_charged(self) -> Self:
        if self.amount > self.charged:
            raise ValueError("no single field is to blame")
        return self


class Recall(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    sent: list[str]
    answered: list[str]


class RecordingAgent:
    def __init__(self) -> None:
        self.calls: list[tuple[SagaObservation, tuple[ToolDescriptor, ...]]] = []

    async def next_action(
        self, observation: SagaObservation, available_tools: Sequence[ToolDescriptor]
    ) -> AgentProposal:
        tools = tuple(available_tools)
        self.calls.append((observation, tools))
        return ToolCall(
            proposal_id="proposal_12345678",
            tool_name=tools[0].name,
            arguments={"amount": 1},
            based_on_saga_seq=observation.saga_seq,
            rationale="Use the eligible capability.",
        )


@dataclass(frozen=True)
class CarelessAgent:
    tool_name: str
    arguments: JsonObject

    async def next_action(
        self, observation: SagaObservation, available_tools: Sequence[ToolDescriptor]
    ) -> AgentProposal:
        del available_tools
        return ToolCall(
            proposal_id="proposal_12345678",
            tool_name=self.tool_name,
            arguments=self.arguments,
            based_on_saga_seq=observation.saga_seq,
            rationale="Use a capability in a way it does not work.",
        )


class ExplodingAgent:
    async def next_action(
        self, observation: SagaObservation, available_tools: Sequence[ToolDescriptor]
    ) -> AgentProposal:
        del observation, available_tools
        raise RuntimeError(_SYNTHETIC_PRIVATE_VALUE)


class ReadAdapter:
    async def read(self, command: Command) -> ReadResult:
        return ReadResult(available=command.amount)


class Booking(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    booking_id: int
    session_id: str


class BookingDesk:
    async def read(self, command: Command) -> Booking:
        return Booking(booking_id=1234567812345670, session_id="cs_a1b2c3")


class RecordingEffectAdapter:
    def __init__(self, outcome: EffectOutcome | ReconciliationOutcome | None) -> None:
        self.outcome = outcome
        self.calls: list[tuple[Command, EffectContext]] = []
        self.reconciliations: list[tuple[Command, ReconcileContext]] = []

    async def execute(self, command: Command, context: EffectContext) -> EffectOutcome:
        self.calls.append((command, context))
        return cast(EffectOutcome, self.outcome)

    async def reconcile(self, command: Command, context: ReconcileContext) -> ReconciliationOutcome:
        self.reconciliations.append((command, context))
        return cast(ReconciliationOutcome, self.outcome)


class ExplodingEffectAdapter(RecordingEffectAdapter):
    def __init__(self) -> None:
        super().__init__(None)

    async def execute(self, command: Command, context: EffectContext) -> EffectOutcome:
        del command, context
        raise RuntimeError(_SYNTHETIC_PRIVATE_VALUE)

    async def reconcile(self, command: Command, context: ReconcileContext) -> ReconciliationOutcome:
        del command, context
        raise RuntimeError(_SYNTHETIC_PRIVATE_VALUE)


class CompensationAdapter:
    def __init__(self) -> None:
        self.calls: list[tuple[BaseModel, EffectContext]] = []

    async def execute(self, command: BaseModel, context: EffectContext) -> EffectOutcome:
        self.calls.append((command, context))
        return EffectConfirmed(receipt={"refunded": True})

    async def reconcile(
        self, command: BaseModel, context: ReconcileContext
    ) -> ReconciliationOutcome:
        del command, context
        return ReconcileUnsupported(reason="unsupported")


def _capabilities() -> ToolCapabilities:
    return ToolCapabilities(
        idempotency_retention_seconds=86_400,
        reconciliation_supported=True,
        cancellation_supported=False,
        fencing_supported=True,
        reversibility=Reversibility.EXACT,
        partial_effects_possible=True,
    )


def _effect(
    name: str,
    adapter: RecordingEffectAdapter,
    compensation: str | None = None,
) -> EffectToolDefinition[Command]:
    return EffectToolDefinition(
        name=name,
        definition_version="1",
        command_schema_version="1",
        input_model=Command,
        adapter=adapter,
        capabilities=_capabilities(),
        compensate_with=compensation,
    )


def _registry(adapter: RecordingEffectAdapter) -> ToolRegistry:
    read = ReadToolDefinition("lookup", Command, ReadResult, ReadAdapter())
    return ToolRegistry((read, _effect("charge", adapter, "refund"), _effect("refund", adapter)))


def _compensation_registry(
    adapter: CompensationAdapter, input_model: type[BaseModel] = CompensationCommand
) -> ToolRegistry:
    refund = EffectToolDefinition(
        name="refund",
        definition_version="1",
        command_schema_version="1",
        input_model=input_model,
        adapter=adapter,
        capabilities=_capabilities(),
        compensate_with=None,
    )
    return ToolRegistry((refund,))


def _budget() -> ExecutionBudget:
    return ExecutionBudget(
        turn_limit=10,
        tool_call_limit=10,
        elapsed_ms_limit=30_000,
        token_limit=5_000,
    )


def _decision_request() -> AgentDecisionRequest:
    event = WorkflowEvent(
        seq=1,
        kind="started",
        details={"public": "evidence"},
        recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
        before_status=SagaStatus.RUNNING,
        after_status=SagaStatus.RUNNING,
    )
    state = AgentDecisionObservation(
        recent_events=(event,),
        completed_tools=(),
        tool_call_counts=(ToolCallCount(tool_name="lookup", count=1),),
        compensation_count=0,
        total_event_count=1,
        remaining_turns=4,
        remaining_tool_calls=3,
    )
    return AgentDecisionRequest(
        saga_id=SAGA_ID,
        saga_seq=1,
        status=SagaStatus.RUNNING,
        goal=SagaGoal(goal_id="checkout", text="Complete checkout.", context={}),
        available_tools=("lookup", "charge"),
        state=state,
        finish_allowed=False,
    )


def _identity(direction: Direction) -> ActivityIdentity:
    return ActivityIdentity.create(SAGA_ID, "step_00000001", direction, 0)


def _forward(name: str = "charge") -> ToolActivityRequest:
    kind: Literal["read", "effect"] = "read" if name == "lookup" else "effect"
    request = ForwardActivityRequest(
        identity=_identity(Direction.FORWARD),
        tool_name=name,
        arguments={"amount": 7},
        declared_kind=kind,
        declared_compensation_tool=None if kind == "read" else "refund",
    )
    return ToolActivityRequest(forward=request)


def _serialized_failure(error: BaseException) -> Failure:
    failure = Failure()
    pydantic_data_converter.failure_converter.to_failure(
        error,
        pydantic_data_converter.payload_converter,
        failure,
    )
    return failure


def _assert_sanitized_failure(
    error: ApplicationError, *, expected_message: str, expected_type: str
) -> None:
    failure = _serialized_failure(error)
    assert failure.message == expected_message
    assert failure.application_failure_info.type == expected_type
    assert not failure.HasField("cause")
    assert _SYNTHETIC_PRIVATE_VALUE.encode() not in failure.SerializeToString()


async def test_decision_receives_bounded_public_evidence_and_exact_descriptors() -> None:
    driver = RecordingAgent()
    activities = TemporalActivities(driver, _registry(RecordingEffectAdapter(None)), _budget())

    result = await activities.decide(_decision_request())

    observation, tools = driver.calls[0]
    assert isinstance(result.proposal, ToolCall)
    assert result.proposal.tool_name == "lookup"
    assert observation.last_action == {"public": "evidence"}
    assert observation.remaining_budget.turn_limit == 4
    assert observation.remaining_budget.tool_call_limit == 3
    assert observation.finish_allowed is False
    assert [tool.name for tool in tools] == ["lookup", "charge"]
    assert [tool.kind for tool in tools] == ["read", "effect"]


@pytest.mark.parametrize(("turns", "tool_calls"), [(3, 3), (4, 2)])
async def test_a_run_that_asks_for_more_than_its_worker_allows_is_refused_at_the_start(
    turns: int, tool_calls: int
) -> None:
    driver = RecordingAgent()
    budget = _budget().model_copy(update={"turn_limit": turns, "tool_call_limit": tool_calls})
    activities = TemporalActivities(driver, _registry(RecordingEffectAdapter(None)), budget)

    with pytest.raises(ApplicationError, match="Nothing was done") as refused:
        await activities.decide(_decision_request())

    assert refused.value.type == "LimitsTooHigh"
    assert refused.value.non_retryable
    assert "asks for 4 turns and 3 tool calls" in str(refused.value)
    assert f"allows only {turns} and {tool_calls}" in str(refused.value)
    assert driver.calls == []


@pytest.mark.parametrize(("turns", "tool_calls"), [(4, 3), (5, 4)])
async def test_a_run_may_ask_for_what_its_worker_allows_or_less(
    turns: int, tool_calls: int
) -> None:
    driver = RecordingAgent()
    budget = _budget().model_copy(update={"turn_limit": turns, "tool_call_limit": tool_calls})
    activities = TemporalActivities(driver, _registry(RecordingEffectAdapter(None)), budget)

    await activities.decide(_decision_request())

    assert len(driver.calls) == 1


async def test_a_run_that_has_begun_is_not_refused_when_its_new_worker_allows_less() -> None:
    driver = RecordingAgent()
    budget = _budget().model_copy(update={"turn_limit": 1, "tool_call_limit": 1})
    activities = TemporalActivities(driver, _registry(RecordingEffectAdapter(None)), budget)
    request = _decision_request()
    begun = request.state.model_copy(update={"total_event_count": 2})

    await activities.decide(request.model_copy(update={"state": begun}))

    assert len(driver.calls) == 1


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("charge", {"amount": "1.00 USD"}),
        ("charge", {"amount": 1, "note": "x"}),
        ("refund", {"amount": 1}),
    ],
    ids=["wrong type", "extra field", "a step that is not on offer"],
)
async def test_a_step_that_cannot_be_run_is_no_answer_so_the_agent_is_asked_again(
    tool_name: str, arguments: JsonObject
) -> None:
    activities = TemporalActivities(
        CarelessAgent(tool_name, arguments), _registry(RecordingEffectAdapter(None)), _budget()
    )

    with pytest.raises(ApplicationError) as refused:
        await activities.decide(_decision_request())

    assert refused.value.type == "AgentDriverFailure"
    assert not refused.value.non_retryable


async def test_driver_exception_is_sanitized_before_temporal_serialization() -> None:
    activities = TemporalActivities(
        ExplodingAgent(), _registry(RecordingEffectAdapter(None)), _budget()
    )

    with pytest.raises(ApplicationError) as raised:
        await activities.decide(_decision_request())

    _assert_sanitized_failure(
        raised.value,
        expected_message="agent driver failed",
        expected_type="AgentDriverFailure",
    )


async def test_decision_shows_the_agent_what_happened_but_no_secrets() -> None:
    driver = RecordingAgent()
    activities = TemporalActivities(driver, _registry(RecordingEffectAdapter(None)), _budget())
    request = _decision_request()
    read = WorkflowEvent(
        seq=2,
        kind="forward_result",
        details=cast(
            JsonObject,
            {
                "outcome": "succeeded",
                "public_receipt": {"order": _LONG_NUMBER, "session_id": "cs_a1b2c3"},
                "tool_name": "lookup",
            },
        ),
        recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
        before_status=SagaStatus.RUNNING,
        after_status=SagaStatus.RUNNING,
    )
    state = request.state.model_copy(
        update={"recent_events": (*request.state.recent_events, read), "total_event_count": 2}
    )

    await activities.decide(request.model_copy(update={"saga_seq": 2, "state": state}))

    projection = thaw_json_object(driver.calls[0][0].projection)
    recent = cast(list[dict[str, object]], projection["recent_events"])
    details = cast(dict[str, object], recent[-1]["details"])
    assert details["public_receipt"] == {"order": _LONG_NUMBER, "session_id": "[REDACTED]"}


async def test_finish_is_advertised_only_when_workflow_allows_it() -> None:
    driver = RecordingAgent()
    activities = TemporalActivities(driver, _registry(RecordingEffectAdapter(None)), _budget())

    await activities.decide(_decision_request().model_copy(update={"finish_allowed": True}))

    assert driver.calls[0][0].finish_allowed is True


async def test_read_command_is_strictly_validated_and_public() -> None:
    activities = TemporalActivities(
        RecordingAgent(), _registry(RecordingEffectAdapter(None)), _budget()
    )

    result = await activities.execute_tool(_forward("lookup"))

    assert result.outcome == "succeeded"
    assert result.receipt == {"available": 7}


async def test_a_read_keeps_long_numbers_and_hides_secrets() -> None:
    booking = ReadToolDefinition("find_booking", Command, Booking, BookingDesk())
    activities = TemporalActivities(RecordingAgent(), ToolRegistry((booking,)), _budget())
    request = ForwardActivityRequest(
        identity=_identity(Direction.FORWARD),
        tool_name="find_booking",
        arguments={"amount": 1},
        declared_kind="read",
    )

    result = await activities.execute_tool(ToolActivityRequest(forward=request))

    assert result.receipt == {"booking_id": 1234567812345670, "session_id": "[REDACTED]"}


async def test_effect_uses_stable_identity_and_returns_the_whole_receipt() -> None:
    receipt: JsonObject = {"authorization_id": "AUTH-20931", "charge_id": 1234567812345670}
    adapter = RecordingEffectAdapter(EffectConfirmed(receipt=receipt))
    activities = TemporalActivities(RecordingAgent(), _registry(adapter), _budget())

    result = await activities.execute_tool(_forward())

    context = adapter.calls[0][1]
    assert context.operation_id == _identity(Direction.FORWARD).operation_id
    assert context.step_instance_id == "step_00000001"
    assert result.outcome == "succeeded"
    assert result.receipt == receipt


async def test_effect_adapter_exception_is_sanitized_before_temporal_serialization() -> None:
    activities = TemporalActivities(
        ExplodingAgent(), _registry(ExplodingEffectAdapter()), _budget()
    )

    with pytest.raises(ApplicationError) as raised:
        await activities.execute_tool(_forward())

    _assert_sanitized_failure(
        raised.value,
        expected_message="business tool adapter failed",
        expected_type="BusinessToolAdapterFailure",
    )


@pytest.mark.parametrize(
    ("outcome", "expected", "reason"),
    [
        (NoEffectConfirmed(reason="declined"), "failed", "provider_confirmed_no_effect"),
        (NoEffectConfirmed(reason="rate limited", try_again=True), "failed", "provider_busy"),
        (
            PartialEffectConfirmed(receipts=({"provider_reference": "one"},)),
            "unresolved",
            "partial_effect_confirmed",
        ),
        (
            OutcomeUnknown(correlation="opaque://provider/reference_12345678/v1"),
            "unresolved",
            "provider_outcome_unknown",
        ),
    ],
)
async def test_effect_outcomes_fail_closed(
    outcome: EffectOutcome, expected: str, reason: str
) -> None:
    activities = TemporalActivities(
        RecordingAgent(), _registry(RecordingEffectAdapter(outcome)), _budget()
    )

    result = await activities.execute_tool(_forward())

    assert result.outcome == expected
    assert result.reason_code == reason
    assert result.receipt is None


async def test_compensation_receives_exact_receipt_and_stable_identity() -> None:
    adapter = RecordingEffectAdapter(EffectConfirmed(receipt={"refunded": True}))
    activities = TemporalActivities(RecordingAgent(), _registry(adapter), _budget())
    forward = _identity(Direction.FORWARD)
    request = CompensationActivityRequest(
        identity=_identity(Direction.COMPENSATION),
        tool_name="refund",
        arguments={"amount": 7},
        compensates_operation_id=forward.operation_id,
        forward_receipt={"charge_id": "charge_1"},
    )

    result = await activities.execute_tool(ToolActivityRequest(compensation=request))

    context = adapter.calls[0][1]
    assert result.outcome == "succeeded"
    assert context.operation_id == request.identity.operation_id
    assert context.forward_receipts == ({"charge_id": "charge_1"},)


async def test_compensation_command_uses_receipt_and_drops_forward_only_fields() -> None:
    adapter = CompensationAdapter()
    activities = TemporalActivities(RecordingAgent(), _compensation_registry(adapter), _budget())
    request = CompensationActivityRequest(
        identity=_identity(Direction.COMPENSATION),
        tool_name="refund",
        arguments={"amount": 7, "expected_version": 2},
        compensates_operation_id=_identity(Direction.FORWARD).operation_id,
        forward_receipt={"charge_id": "charge_1"},
    )

    await activities.execute_tool(ToolActivityRequest(compensation=request))

    assert adapter.calls[0][0] == CompensationCommand(charge_id="charge_1")


_ASKED: JsonObject = {"amount": 12.0, "currency": "usd"}
_ASKED_IN_ONE = cast(JsonObject, {"price": {"value": "12.00", "currency": "usd"}})


@pytest.mark.parametrize(
    ("undo", "arguments", "receipt"),
    [
        (CompensationCommand, {"amount": 7}, {"provider_reference": "no charge_id"}),
        (PartialRefund, {"amount": 7}, {"charged": 5}),
        (CompensationCommand, {"charge_id": "ch_1"}, {"charge_id": 2}),
        (RefundInDollars, _ASKED, {"amount": 10.0, "currency": "EUR"}),
        (RefundOfPrice, _ASKED_IN_ONE, {"price": {"value": "10.00", "currency": "EUR"}}),
        (RefundInDollars, _ASKED, {"amount": {"value": "10.00", "currency": "USD"}}),
        (RefundInDollars, _ASKED, {"amount": None}),
        (RefundInDollars, _ASKED, {"amount": True}),
        (RefundInDollars, _ASKED, {"amount": "NaN"}),
        (Command, {"amount": 1200}, {"amount": "12.00"}),
        (Command, {"amount": 1200}, {"amount": -1200}),
    ],
    ids=[
        "a field is missing",
        "a rule about two fields is broken",
        "another charge than the step named",
        "another currency",
        "another currency, inside the price",
        "an amount in a shape of its own",
        "no amount",
        "yes instead of an amount",
        "not a number",
        "dollars for an undo that takes cents",
        "an amount below zero",
    ],
)
async def test_compensation_fails_closed_when_it_cannot_be_filled_in(
    undo: type[BaseModel], arguments: JsonObject, receipt: JsonObject
) -> None:
    adapter = CompensationAdapter()
    registry = _compensation_registry(adapter, undo)
    activities = TemporalActivities(RecordingAgent(), registry, _budget())
    request = CompensationActivityRequest(
        identity=_identity(Direction.COMPENSATION),
        tool_name="refund",
        arguments=arguments,
        compensates_operation_id=_identity(Direction.FORWARD).operation_id,
        forward_receipt=receipt,
    )

    result = await activities.execute_tool(ToolActivityRequest(compensation=request))

    assert result.outcome == "failed"
    assert result.reason_code == "command_rejected"
    assert adapter.calls == []


@pytest.mark.parametrize(
    ("receipt", "charge_id"),
    [({"charge_id": "ch_2"}, "ch_2"), ({}, "ch_1")],
    ids=["the provider's word counts", "an empty receipt"],
)
async def test_a_receipt_that_differs_from_the_arguments_does_not_stop_an_undo(
    receipt: JsonObject, charge_id: str
) -> None:
    adapter = CompensationAdapter()
    activities = TemporalActivities(RecordingAgent(), _compensation_registry(adapter), _budget())
    request = CompensationActivityRequest(
        identity=_identity(Direction.COMPENSATION),
        tool_name="refund",
        arguments={"charge_id": "ch_1"},
        compensates_operation_id=_identity(Direction.FORWARD).operation_id,
        forward_receipt=receipt,
    )

    result = await activities.execute_tool(ToolActivityRequest(compensation=request))

    command, context = adapter.calls[0]
    assert result.outcome == "succeeded"
    assert command == CompensationCommand(charge_id=charge_id)
    assert context.forward_receipts == (receipt,)


_LONG_LETTER = ["x" * 16_000] * 3
_TEN_BACK_FOR_PAY_1 = RefundOfAnotherApi.model_validate({"refundAmount": "10.00", "id": "pay_1"})


@pytest.mark.parametrize(
    ("arguments", "receipt", "command"),
    [
        (
            _ASKED,
            {"amount": "15.00", "currency": "USD"},
            RefundInDollars(amount=15.0, currency="usd"),
        ),
        ({"amount": 1200}, {"amount": "1000"}, Command(amount=1000)),
        (
            _ASKED_IN_ONE,
            {"price": {"value": "10.00", "currency": "USD"}},
            RefundOfPrice(price=Price(value="10.00", currency="usd")),
        ),
        (
            {"refundAmount": "12.00"},
            {"refundAmount": "10.00", "paymentId": "pay_1"},
            _TEN_BACK_FOR_PAY_1,
        ),
        (
            {"amount": "12.00", "payment": "pay_0"},
            {"amount": "10.00", "payment": "pay_1"},
            _TEN_BACK_FOR_PAY_1,
        ),
        (
            {"amount": "12.00"},
            {"refundAmount": "10.00", "id": "pay_1"},
            _TEN_BACK_FOR_PAY_1,
        ),
        (
            {"sent": _LONG_LETTER},
            {"answered": _LONG_LETTER},
            Recall(sent=_LONG_LETTER, answered=_LONG_LETTER),
        ),
    ],
    ids=[
        "a number written as text, and a currency in capitals",
        "whole cents written as text",
        "amount and currency in one object",
        "a field's name in JSON",
        "a field's name in Python",
        "the step uses Python's name, the provider JSON's",
        "too long for one receipt",
    ],
)
async def test_an_undo_is_filled_in_field_by_field(
    arguments: JsonObject, receipt: JsonObject, command: BaseModel
) -> None:
    adapter = CompensationAdapter()
    registry = _compensation_registry(adapter, type(command))
    activities = TemporalActivities(RecordingAgent(), registry, _budget())
    request = CompensationActivityRequest(
        identity=_identity(Direction.COMPENSATION),
        tool_name="refund",
        arguments=arguments,
        compensates_operation_id=_identity(Direction.FORWARD).operation_id,
        forward_receipt=receipt,
    )

    result = await activities.execute_tool(ToolActivityRequest(compensation=request))

    assert result.outcome == "succeeded"
    assert [called for called, _ in adapter.calls] == [command]


@pytest.mark.parametrize(
    ("outcome", "expected", "reason"),
    [
        (ReconcileEffectConfirmed(receipt={"auth_token": "t1"}), "confirmed_effect", None),
        (
            ReconcileNoEffectConfirmed(reason="not_found"),
            "confirmed_no_effect",
            "provider_confirmed_no_effect",
        ),
        (
            ReconcilePending(correlation="pending", check_after=datetime(2026, 1, 1, tzinfo=UTC)),
            "pending",
            "provider_pending",
        ),
        (ReconcileConflict(reason="mismatch"), "conflict", "provider_evidence_conflict"),
        (
            ReconcileUnsupported(reason="unsupported"),
            "unsupported",
            "provider_reconciliation_unsupported",
        ),
    ],
)
async def test_reconciliation_maps_every_provider_outcome(
    outcome: ReconciliationOutcome, expected: str, reason: str | None
) -> None:
    adapter = RecordingEffectAdapter(outcome)
    activities = TemporalActivities(RecordingAgent(), _registry(adapter), _budget())
    identity = _identity(Direction.FORWARD)
    request = ReconciliationActivityRequest(
        forward_identity=identity,
        tool_name="charge",
        arguments={"amount": 7},
        correlation_id=identity.operation_id,
        declared_kind="effect",
        declared_compensation_tool="refund",
    )

    result = await activities.reconcile(request)

    context = adapter.reconciliations[0][1]
    assert result.outcome == expected
    assert result.reason_code == reason
    assert result.receipt == getattr(outcome, "receipt", None)
    assert context.operation_id == identity.operation_id


async def test_reconciliation_exception_is_sanitized_before_temporal_serialization() -> None:
    activities = TemporalActivities(
        ExplodingAgent(), _registry(ExplodingEffectAdapter()), _budget()
    )
    identity = _identity(Direction.FORWARD)
    request = ReconciliationActivityRequest(
        forward_identity=identity,
        tool_name="charge",
        arguments={"amount": 7},
        correlation_id=identity.operation_id,
        declared_kind="effect",
        declared_compensation_tool="refund",
    )

    with pytest.raises(ApplicationError) as raised:
        await activities.reconcile(request)

    _assert_sanitized_failure(
        raised.value,
        expected_message="reconciliation adapter failed",
        expected_type="ReconciliationAdapterFailure",
    )


async def test_invalid_command_never_reaches_business_adapter() -> None:
    adapter = RecordingEffectAdapter(EffectConfirmed(receipt={"ok": True}))
    activities = TemporalActivities(RecordingAgent(), _registry(adapter), _budget())
    request = ForwardActivityRequest(
        identity=_identity(Direction.FORWARD),
        tool_name="charge",
        arguments={"amount": "7"},
        declared_kind="effect",
        declared_compensation_tool="refund",
    )

    result = await activities.execute_tool(ToolActivityRequest(forward=request))

    assert result.outcome == "failed"
    assert result.reason_code == "command_rejected"
    assert adapter.calls == []


@pytest.mark.parametrize(
    ("kind", "compensation"),
    [("read", None), ("effect", "arbitrary_compensation")],
)
async def test_declared_tool_contract_mismatch_never_calls_adapter(
    kind: str, compensation: str | None
) -> None:
    adapter = RecordingEffectAdapter(EffectConfirmed(receipt={"ok": True}))
    activities = TemporalActivities(RecordingAgent(), _registry(adapter), _budget())
    request = ForwardActivityRequest(
        identity=_identity(Direction.FORWARD),
        tool_name="charge",
        arguments={"amount": 7},
        declared_kind=cast(Literal["read", "effect"], kind),
        declared_compensation_tool=compensation,
    )

    result = await activities.execute_tool(ToolActivityRequest(forward=request))

    assert result.outcome == "failed"
    assert result.reason_code == "tool_contract_mismatch"
    assert adapter.calls == []


async def test_unknown_tool_is_a_definite_command_rejection() -> None:
    adapter = RecordingEffectAdapter(EffectConfirmed(receipt={"ok": True}))
    activities = TemporalActivities(RecordingAgent(), _registry(adapter), _budget())
    request = ForwardActivityRequest(
        identity=_identity(Direction.FORWARD),
        tool_name="missing",
        arguments={"amount": 7},
        declared_kind="read",
    )

    result = await activities.execute_tool(ToolActivityRequest(forward=request))

    assert result.outcome == "failed"
    assert result.reason_code == "command_rejected"
    assert adapter.calls == []


async def test_recording_agent_satisfies_driver_contract() -> None:
    assert isinstance(RecordingAgent(), AgentDriver)
