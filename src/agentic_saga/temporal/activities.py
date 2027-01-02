from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Never, cast

from pydantic import AliasChoices, BaseModel, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo
from temporalio import activity
from temporalio.exceptions import ApplicationError

from agentic_saga.contracts.actions import AgentProposal, ToolCall
from agentic_saga.contracts.common import (
    JsonObject,
    JsonPayloadError,
    SerializableJson,
    thaw_json_object,
)
from agentic_saga.contracts.outcomes import (
    EffectConfirmed,
    EffectOutcome,
    NoEffectConfirmed,
    PartialEffectConfirmed,
    ReconcileConflict,
    ReconcileEffectConfirmed,
    ReconcileNoEffectConfirmed,
    ReconcilePending,
    ReconcileUnsupported,
    ReconciliationOutcome,
    generated_outcome_correlation,
)
from agentic_saga.contracts.redaction import hide_secrets
from agentic_saga.contracts.runtime import (
    AgentDriver,
    ExecutionBudget,
    SagaObservation,
    ToolDescriptor,
)
from agentic_saga.contracts.tools import (
    EffectContext,
    EffectToolDefinition,
    ReadToolDefinition,
    ReconcileContext,
    ToolRegistry,
    UnknownToolError,
)
from agentic_saga.temporal.contracts import (
    CANNOT_LOOK_UP,
    PROVIDER_BUSY,
    PROVIDER_PENDING,
    REPEAT_IS_SAFE,
    AgentDecisionRequest,
    AgentDecisionResult,
    CompensationActivityRequest,
    EarlierQuestion,
    ReconciliationActivityResult,
    ToolActivityRequest,
    ToolActivityResult,
)
from agentic_saga.temporal.delivery import BUSINESS_TOOL_ACTIVITY, RECONCILIATION_ACTIVITY
from agentic_saga.temporal.workflow import AGENT_DECISION_ACTIVITY, LIMITS_TOO_HIGH

_JSON_OBJECT: TypeAdapter[JsonObject] = TypeAdapter(JsonObject)
_NO_EFFECT = "provider_confirmed_no_effect"
_PARTIAL_EFFECT = "partial_effect_confirmed"
_UNKNOWN_EFFECT = "provider_outcome_unknown"
_CONFLICT = "provider_evidence_conflict"
_COMMAND_REJECTED = "command_rejected"
_CONTRACT_MISMATCH = "tool_contract_mismatch"
# A number the way JSON writes it. "10,00", "007" and "NaN" are not.
_NUMBER = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?")
type _Definition = ReadToolDefinition[BaseModel, BaseModel] | EffectToolDefinition[BaseModel]
type _Values = dict[str, SerializableJson]


class TemporalActivities:
    """Keep model calls and business I/O outside deterministic Workflow code."""

    def __init__(
        self, driver: AgentDriver, registry: ToolRegistry, budget: ExecutionBudget
    ) -> None:
        self._driver = driver
        self._registry = registry
        self._budget = budget

    @activity.defn(name=AGENT_DECISION_ACTIVITY)
    async def decide(self, request: AgentDecisionRequest) -> AgentDecisionResult:
        _refuse_higher_limits(request, self._budget)
        observation = _observation(request, self._budget)
        tools = _descriptors(request, self._registry)
        try:
            proposal = await self._driver.next_action(observation, tools)
            _require_runnable(proposal, request, self._registry)
            return AgentDecisionResult(proposal=proposal)
        except Exception:  # External driver boundary must not serialize provider details.
            _raise_activity_failure("agent driver failed", "AgentDriverFailure")

    @activity.defn(name=BUSINESS_TOOL_ACTIVITY)
    async def execute_tool(self, request: ToolActivityRequest) -> ToolActivityResult:
        """Carry out one step or undo, unless that could do it twice."""
        prepared = _prepare(self._registry, request)
        if isinstance(prepared, str):
            result = ToolActivityResult.failed(prepared)
        else:
            result = await _invoke_tool(request, *prepared)
        if result.outcome == "failed" and _is_in_doubt(request):
            # This "no" is about the repeat. What became of the first request is still open.
            return ToolActivityResult.unresolved(_UNKNOWN_EFFECT)
        return result

    @activity.defn(name=RECONCILIATION_ACTIVITY)
    async def reconcile(
        self, request: ToolActivityRequest | EarlierQuestion
    ) -> ReconciliationActivityResult:
        """Ask the provider what became of one step or undo. This sends nothing."""
        if isinstance(request, EarlierQuestion):
            request = request.as_request()
        prepared = _prepare(self._registry, request)
        if isinstance(prepared, str):
            return ReconciliationActivityResult.unresolved("unsupported", prepared)
        definition, command = prepared
        effect = cast(EffectToolDefinition[BaseModel], definition)
        return await _invoke_reconciliation(request, effect, command)


def _prepare(
    registry: ToolRegistry, request: ToolActivityRequest
) -> tuple[_Definition, BaseModel] | str:
    """Find the tool and fill in its command, or say why this Worker can't."""
    definition = _definition_or_none(registry, request.tool_name())
    if definition is None:
        return _COMMAND_REJECTED
    if not _request_matches_definition(request, definition):
        return _CONTRACT_MISMATCH
    command = _tool_command(registry, request)
    return _COMMAND_REJECTED if command is None else (definition, command)


def _refuse_higher_limits(request: AgentDecisionRequest, budget: ExecutionBudget) -> None:
    """Refuse a run that asks for more than its Worker allows, before there is work to undo."""
    turns, calls = request.remaining_turns, request.remaining_tool_calls
    allowed = turns <= budget.turn_limit and calls <= budget.tool_call_limit
    if allowed or request.state.total_event_count > 1:
        return
    raise ApplicationError(
        f"This run asks for {turns} turns and {calls} tool calls, but its worker allows only "
        f"{budget.turn_limit} and {budget.tool_call_limit}. Nothing was done. Lower the run's "
        "numbers, or raise the worker's, for example in saga.yaml.",
        type=LIMITS_TOO_HIGH,
        non_retryable=True,
    )


def _require_runnable(
    proposal: AgentProposal, request: AgentDecisionRequest, registry: ToolRegistry
) -> None:
    """Raise if the step is not on offer or refuses its arguments: the agent is asked again."""
    if not isinstance(proposal, ToolCall):
        return
    if proposal.tool_name not in request.available_tools:
        raise UnknownToolError(proposal.tool_name)
    _validated_command(registry, proposal.tool_name, proposal.arguments)


def _observation(request: AgentDecisionRequest, budget: ExecutionBudget) -> SagaObservation:
    return SagaObservation(
        saga_id=request.saga_id,
        saga_seq=request.saga_seq,
        state=request.status,
        goal=request.goal,
        last_action=_last_action(request),
        projection=_projection(request),
        remaining_budget=_remaining_budget(request, budget),
        finish_allowed=request.finish_allowed,
    )


def _last_action(request: AgentDecisionRequest) -> JsonObject | None:
    return request.state.events[-1].details if request.state.events else None


def _projection(request: AgentDecisionRequest) -> JsonObject:
    base = {
        "compensation_count": request.state.compensation_count,
        "completed_tools": list(request.state.completed_tools),
        "event_count": request.state.total_event_count,
        "status": request.status.value,
        "tool_call_counts": [
            item.model_dump(mode="json") for item in request.state.tool_call_counts
        ],
    }
    recent = _recent_event_evidence(request, base)
    return _JSON_OBJECT.validate_python(base | {"recent_events": recent})


def _remaining_budget(
    request: AgentDecisionRequest, configured: ExecutionBudget
) -> ExecutionBudget:
    return configured.model_copy(
        update={
            "turn_limit": request.remaining_turns,
            "tool_call_limit": request.remaining_tool_calls,
        }
    )


def _descriptors(
    request: AgentDecisionRequest, registry: ToolRegistry
) -> tuple[ToolDescriptor, ...]:
    return tuple(
        ToolDescriptor.from_definition(registry.definition(name))
        for name in request.available_tools
    )


def _definition_or_none(registry: ToolRegistry, name: str) -> _Definition | None:
    try:
        return registry.definition(name)
    except UnknownToolError:
        return None


def _request_matches_definition(request: ToolActivityRequest, definition: _Definition) -> bool:
    if request.compensation is not None:
        return isinstance(definition, EffectToolDefinition)
    forward = request.forward
    if forward is None:
        return False
    actual_kind = "effect" if isinstance(definition, EffectToolDefinition) else "read"
    actual_compensation = getattr(definition, "compensate_with", None)
    return (forward.declared_kind, forward.declared_compensation_tool) == (
        actual_kind,
        actual_compensation,
    )


def _tool_command(registry: ToolRegistry, request: ToolActivityRequest) -> BaseModel | None:
    if request.forward is not None:
        return _command_or_none(registry, request.forward.tool_name, request.forward.arguments)
    return None if request.compensation is None else _undo_command(registry, request.compensation)


def _undo_command(registry: ToolRegistry, undo: CompensationActivityRequest) -> BaseModel | None:
    """Fill in the undo from the step's arguments and its receipt.

    Where the two differ the receipt counts, because it is what the provider said. If the undo can't
    read it, a person decides: what the step asked for need not be what was done.
    """
    model = registry.definition(undo.tool_name).input_model
    asked, said = _by_field(model, undo.arguments), _by_field(model, undo.forward_receipt)
    try:
        return model.model_validate({**asked, **said})
    except ValidationError as error:
        unreadable = [detail["loc"] for detail in error.errors()]
    for place in unreadable:
        said = _reread(said, asked, place)
    return _command_or_none(registry, undo.tool_name, cast(JsonObject, {**asked, **said}))


def _by_field(model: type[BaseModel], values: JsonObject) -> _Values:
    """Pick what the undo asks for, whichever of a field's names it comes under."""
    plain = thaw_json_object(values)
    picked: _Values = {}
    for name, field in model.model_fields.items():
        names = _names(name, field)
        found = [plain[key] for key in names if key in plain]
        if found:
            picked[names[0]] = found[0]
    return picked


def _names(name: str, field: FieldInfo) -> list[str]:
    """List the names of a field: what pydantic wants to read comes first, Python's own last."""
    alias = field.validation_alias
    choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
    return [*(choice for choice in choices if isinstance(choice, str)), name]


def _reread(said: _Values, asked: _Values, place: tuple[int | str, ...]) -> _Values:
    """Put the one value that the undo can't read into other words."""
    key = str(place[0]) if place else ""
    if key not in said:
        return said
    value, step_value = said[key], asked.get(key)
    if isinstance(value, dict):
        inside = step_value if isinstance(step_value, dict) else {}
        return {**said, key: _reread(value, inside, place[1:])}
    return {**said, key: _in_other_words(value, step_value)}


def _in_other_words(said: SerializableJson, asked: SerializableJson) -> SerializableJson:
    """Turn ``"10.00"`` into a number, and ``"USD"`` into ``"usd"`` if the step wrote it so.

    Nothing else: pydantic's own loose reading would take ``"12.00"`` for 12 cents.
    """
    if not isinstance(said, str):
        return said
    if _NUMBER.fullmatch(said):
        return cast(float, json.loads(said))
    is_same_word = isinstance(asked, str) and asked.casefold() == said.casefold()
    return asked if is_same_word else said


def _command_or_none(registry: ToolRegistry, name: str, raw: JsonObject) -> BaseModel | None:
    try:
        return _validated_command(registry, name, raw)
    except (UnknownToolError, ValidationError):
        return None


async def _invoke_tool(
    request: ToolActivityRequest, definition: _Definition, command: BaseModel
) -> ToolActivityResult:
    try:
        if isinstance(definition, ReadToolDefinition):
            result = await definition.adapter.read(command)
            return ToolActivityResult.succeeded(hide_secrets(result.model_dump(mode="json")))
        if _is_in_doubt(request) and not _repeat_is_safe(request, definition):
            return ToolActivityResult.unresolved(_UNKNOWN_EFFECT)
        return _tool_result(await definition.adapter.execute(command, _effect_context(request)))
    except Exception:  # External adapter boundary must not serialize provider details.
        _raise_activity_failure("business tool adapter failed", "BusinessToolAdapterFailure")


def _is_in_doubt(request: ToolActivityRequest) -> bool:
    """Whether it may have happened already. 0.2.0 also let Temporal send a request again."""
    is_resent = _activity_attempt() > 1 and not request.is_read()
    return is_resent or request.unproven_since is not None


def _repeat_is_safe(request: ToolActivityRequest, effect: EffectToolDefinition[BaseModel]) -> bool:
    """Whether the provider will still recognise this request at the end of one more call."""
    remembers = effect.capabilities.idempotency_retention_seconds
    if remembers is None or request.unproven_since is None:
        return False
    call = activity.info()
    ends_at = call.started_time + cast(timedelta, call.start_to_close_timeout)
    return ends_at <= request.unproven_since + timedelta(seconds=remembers)


async def _invoke_reconciliation(
    request: ToolActivityRequest, effect: EffectToolDefinition[BaseModel], command: BaseModel
) -> ReconciliationActivityResult:
    try:
        outcome = await effect.adapter.reconcile(command, _reconcile_context(request))
        if isinstance(outcome, ReconcileUnsupported) and _repeat_is_safe(request, effect):
            return ReconciliationActivityResult.unresolved("unsupported", REPEAT_IS_SAFE)
        return _reconciliation_result(outcome)
    except Exception:  # External adapter boundary must not serialize provider details.
        _raise_activity_failure("reconciliation adapter failed", "ReconciliationAdapterFailure")


def _raise_activity_failure(message: str, failure_type: str) -> Never:
    raise ApplicationError(message, type=failure_type) from None


def _recent_event_evidence(
    request: AgentDecisionRequest, base: dict[str, object]
) -> list[dict[str, object]]:
    recent: list[dict[str, object]] = []
    for event in reversed(request.state.events[-20:]):
        recent = _prepend_if_bounded(event.model_dump(mode="json"), recent, base)
    return recent


def _prepend_if_bounded(
    raw: object, recent: list[dict[str, object]], base: dict[str, object]
) -> list[dict[str, object]]:
    try:
        evidence = thaw_json_object(hide_secrets(raw))
        candidate = [cast(dict[str, object], evidence), *recent]
        _JSON_OBJECT.validate_python(base | {"recent_events": candidate})
    except (JsonPayloadError, ValueError):
        return recent
    return candidate


def _validated_command(registry: ToolRegistry, name: str, raw: JsonObject) -> BaseModel:
    mutable = cast(JsonObject, thaw_json_object(raw))
    return registry.validate_command(name, mutable)


def _effect_context(request: ToolActivityRequest) -> EffectContext:
    identity = request.identity()
    receipts = _forward_receipts(request.compensation)
    return EffectContext(
        saga_id=identity.saga_id,
        step_instance_id=identity.step_instance_id,
        operation_id=identity.operation_id,
        fence_token=identity.semantic_generation + 1,
        delivery_attempt=request.delivery_attempt,
        forward_receipts=receipts,
    )


def _forward_receipts(
    request: CompensationActivityRequest | None,
) -> tuple[JsonObject, ...]:
    return () if request is None else (request.forward_receipt,)


def _activity_attempt() -> int:
    try:
        return activity.info().attempt
    except RuntimeError:
        return 1


def _tool_result(outcome: EffectOutcome) -> ToolActivityResult:
    if isinstance(outcome, EffectConfirmed):
        return ToolActivityResult.succeeded(outcome.receipt)
    if isinstance(outcome, NoEffectConfirmed):
        return ToolActivityResult.failed(PROVIDER_BUSY if outcome.try_again else _NO_EFFECT)
    if isinstance(outcome, PartialEffectConfirmed):
        return ToolActivityResult.unresolved(_PARTIAL_EFFECT)
    return ToolActivityResult.unresolved(_UNKNOWN_EFFECT)


def _reconcile_context(request: ToolActivityRequest) -> ReconcileContext:
    context = _effect_context(request)
    correlation = generated_outcome_correlation(
        context.saga_id, context.operation_id, 1, "reconcile"
    )
    return ReconcileContext(**context.model_dump(), correlation=correlation)


def _reconciliation_result(outcome: ReconciliationOutcome) -> ReconciliationActivityResult:
    if isinstance(outcome, ReconcileEffectConfirmed):
        return ReconciliationActivityResult.confirmed_effect(outcome.receipt)
    if isinstance(outcome, ReconcileNoEffectConfirmed):
        return ReconciliationActivityResult.confirmed_no_effect(_NO_EFFECT, final=outcome.final)
    if isinstance(outcome, ReconcilePending):
        return ReconciliationActivityResult.unresolved(
            "pending", PROVIDER_PENDING, check_after=outcome.check_after
        )
    if isinstance(outcome, ReconcileConflict):
        return ReconciliationActivityResult.unresolved("conflict", _CONFLICT)
    return ReconciliationActivityResult.unresolved("unsupported", CANNOT_LOOK_UP)
