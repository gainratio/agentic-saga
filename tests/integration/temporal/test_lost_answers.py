"""When an answer gets lost: ask before sending again, and don't walk away while it is unknown.

The provider in these tests takes every request for a new one, so the number of requests whose work
it does is the number of charges on the customer's bill. Most tests run twice: once a step is in
trouble, and once an undo. Both must take the same way.
"""

from __future__ import annotations

import asyncio
import sys
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, cast

import pytest
from temporalio.client import WorkflowExecutionStatus, WorkflowUpdateFailedError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment

from agentic_saga.contracts.actions import AgentProposal
from agentic_saga.contracts.common import JsonObject, thaw_json_object
from agentic_saga.contracts.outcomes import (
    EffectOutcome,
    NoEffectConfirmed,
    ReconcileConflict,
    ReconcileNoEffectConfirmed,
    ReconcilePending,
    ReconcileUnsupported,
    ReconciliationOutcome,
)
from agentic_saga.contracts.runtime import SagaObservation, SagaStatus, ToolDescriptor
from agentic_saga.contracts.tools import EffectContext, EffectToolDefinition, ToolRegistry
from agentic_saga.temporal import (
    HumanCompensationResolution,
    SagaHandle,
    SagaWorkflowInput,
    WorkflowState,
    query_saga_state,
    resolve_human_compensation,
    start_saga,
)
from tests.support.shop import (
    Agent,
    BadProvider,
    Ledger,
    Lookup,
    Order,
    OutOfStock,
    shop_desk,
    shop_hands,
    shop_order,
    shop_step,
    shop_temporal,
    shop_worker,
    stuck_shop,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.temporal]
type Decision = Literal["happened", "did_not_happen", "try_again", "give_up"]
_REPOSITORY = Path(__file__).parents[3]
_SAGA_ID = "saga_0000000000000001"
# This only ends a test that would never end by itself. On a busy machine one can take two minutes.
_A_TEST_HANGS_AFTER_SECONDS = 300
_RECEIPT: JsonObject = {"confirmed_by": "phone", "session_id": "call-7"}
_BUSY = NoEffectConfirmed(reason="too many requests", try_again=True)
_ENDINGS = {
    "charge": SagaStatus.SUCCEEDED_VERIFIED,
    "ship": SagaStatus.SUCCEEDED_VERIFIED,
    "refund": SagaStatus.COMPENSATED_VERIFIED,
}
_first_step_or_undo = pytest.mark.parametrize("trouble", ["charge", "refund"])
_later_step_or_undo = pytest.mark.parametrize("trouble", ["ship", "refund"])


def _cannot_look_up(now: datetime) -> ReconciliationOutcome:
    return ReconcileUnsupported(reason="this provider has no list")


def _fails(now: datetime) -> ReconciliationOutcome:
    raise ConnectionError("the provider is away")


def _contradicts_itself(now: datetime) -> ReconciliationOutcome:
    return ReconcileConflict(reason="two lists, two answers")


def _turned_away_for_good(now: datetime) -> ReconciliationOutcome:
    return ReconcileNoEffectConfirmed(reason="turned away at the door", final=True)


def _in_progress(now: datetime) -> ReconciliationOutcome:
    return ReconcilePending(correlation="batch 7", check_after=now + timedelta(hours=2))


class _OrderInEuros(Order):
    """What a refund asks for when it only pays in euros. The charge never says so."""

    euros: int


@dataclass
class _Shop:
    """Four providers. They all behave well, unless a test puts in another one."""

    charge: BadProvider = field(default_factory=BadProvider)
    ship: BadProvider | OutOfStock = field(default_factory=BadProvider)
    recall: BadProvider = field(default_factory=BadProvider)
    refund: BadProvider = field(default_factory=BadProvider)
    remembers_repeats_for: int | None = None
    refund_asks_for: type[Order] = Order

    def registry(self) -> ToolRegistry:
        return ToolRegistry(
            (
                self._step("charge", self.charge, undo="refund"),
                self._step("ship", self.ship, undo="recall"),
                self._step("recall", self.recall),
                self._step("refund", self.refund, asks_for=self.refund_asks_for),
            )
        )

    def _step(
        self,
        name: str,
        provider: BadProvider | OutOfStock,
        undo: str | None = None,
        asks_for: type[Order] = Order,
    ) -> EffectToolDefinition[Order]:
        remembers = self.remembers_repeats_for
        return shop_step(name, asks_for, provider, undo=undo, remembers_repeats_for=remembers)


def _shop_with(trouble: str, provider: BadProvider, remembers: int | None = None) -> _Shop:
    """Put the provider where the trouble is. A refund is only needed when nothing can be sent."""
    shop = _Shop(ship=OutOfStock()) if trouble == "refund" else _Shop()
    setattr(shop, trouble, provider)
    shop.remembers_repeats_for = remembers
    return shop


@dataclass(frozen=True)
class _Run:
    temporal: WorkflowEnvironment
    handle: SagaHandle

    async def pause(self, after: WorkflowState | None = None) -> WorkflowState:
        """Wait until the run needs a person, or needs one again."""
        seen = 0 if after is None else len(after.events)
        while True:
            state = await query_saga_state(self.handle)
            if state.status is SagaStatus.HUMAN_REQUIRED and len(state.events) > seen:
                return state
            # Skip a little at a time. Whoever awaits the result skips years, past this pause.
            await self.temporal.sleep(timedelta(seconds=30))

    async def decide(
        self, pause: WorkflowState, decision: Decision, receipt: JsonObject | None = None
    ) -> WorkflowState:
        resolution = HumanCompensationResolution(
            operation_id=cast(str, pause.events[-1].details["operation_id"]),
            based_on_event_seq=len(pause.events),
            authorization_reference="authz_1234567890abcdef",
            decision=decision,
            receipt=receipt,
        )
        return await resolve_human_compensation(self.handle, resolution)

    async def until_history_has(self, what: str, times: int = 1) -> None:
        while True:
            events = self.handle.fetch_history_events()
            if sum([event.WhichOneof("attributes") == what async for event in events]) >= times:
                return
            await asyncio.sleep(0.01)


@asynccontextmanager
async def _selling(shop: _Shop, order: SagaWorkflowInput | None = None) -> AsyncIterator[_Run]:
    agent = Agent(Ledger(Path("nobody writes here")))
    async with (
        asyncio.timeout(_A_TEST_HANGS_AFTER_SECONDS),
        await shop_temporal() as temporal,
        shop_worker(temporal.client, "shop", agent, shop.registry()),
    ):
        order = order or shop_order(_SAGA_ID)
        yield _Run(temporal, await start_saga(temporal.client, order, task_queue="shop"))


async def _sell(shop: _Shop, order: SagaWorkflowInput | None = None) -> WorkflowState:
    async with _selling(shop, order) as run:
        return await run.handle.result()


@_first_step_or_undo
async def test_a_lost_answer_is_asked_for_and_the_request_is_not_sent_again(trouble: str) -> None:
    provider = BadProvider(lost=(0,))

    state = await _sell(_shop_with(trouble, provider))

    assert (provider.times_done(), len(provider.questions)) == (1, 1)
    assert state.status is _ENDINGS[trouble]


@_first_step_or_undo
@pytest.mark.parametrize(
    ("call_timeout_seconds", "done_after"), [(5, 25), (60, 35), (60, 55), (120, 90)]
)
async def test_work_that_is_done_after_the_time_limit_is_not_done_twice(
    trouble: str, call_timeout_seconds: int, done_after: int
) -> None:
    """Until then the provider says that it has nothing, and that must not be believed."""
    provider = BadProvider(lost=(done_after,))
    order = shop_order(_SAGA_ID, call_timeout_seconds=call_timeout_seconds)

    state = await _sell(_shop_with(trouble, provider), order)

    assert provider.times_done() == 1
    assert state.status is _ENDINGS[trouble]


@_first_step_or_undo
@pytest.mark.parametrize(
    ("lookups", "at_least", "at_most"),
    [((), 60, 300), ((_turned_away_for_good,), 1, 59)],
    ids=["nothing found", "turned away for good"],
)
async def test_a_request_that_never_arrived_is_sent_again(
    trouble: str, lookups: tuple[Lookup, ...], at_least: int, at_most: int
) -> None:
    """After a minute if nothing was found, and sooner if the provider is sure."""
    provider = BadProvider(lost=(None,), lookups=deque(lookups))

    state = await _sell(_shop_with(trouble, provider))

    first, second = provider.requests
    assert timedelta(seconds=at_least) <= second - first <= timedelta(seconds=at_most)
    assert any(first <= asked <= second for asked in provider.questions), "it asks before it sends"
    assert len({context.operation_id for context in provider.contexts}) == 1
    assert [context.delivery_attempt for context in provider.contexts] == [1, 2]
    assert state.status is _ENDINGS[trouble]


@_first_step_or_undo
@pytest.mark.parametrize("no_answer", [_fails, _contradicts_itself])
async def test_a_question_without_an_answer_is_asked_again(trouble: str, no_answer: Lookup) -> None:
    provider = BadProvider(lost=(0,), lookups=deque([no_answer] * 3))

    state = await _sell(_shop_with(trouble, provider))

    assert (provider.times_done(), len(provider.questions)) == (1, 4)
    assert state.status is _ENDINGS[trouble]


@_first_step_or_undo
async def test_work_in_progress_is_asked_about_when_the_provider_says(trouble: str) -> None:
    provider = BadProvider(lost=(0,), lookups=deque([_in_progress]))

    state = await _sell(_shop_with(trouble, provider))

    first, second = provider.questions
    assert timedelta(hours=2) <= second - first < timedelta(hours=2, minutes=1)
    assert provider.times_done() == 1
    assert state.status is _ENDINGS[trouble]


@_first_step_or_undo
async def test_a_provider_that_knows_repeats_gets_the_same_request_again(trouble: str) -> None:
    """It can't look anything up, so a repeat is the only way to find out."""
    provider = BadProvider(lost=(0, 0), lookups=deque([_cannot_look_up] * 9))

    state = await _sell(_shop_with(trouble, provider, remembers=86_400))

    assert len({context.operation_id for context in provider.contexts}) == 1
    assert [context.delivery_attempt for context in provider.contexts] == [1, 2, 3]
    assert state.status is _ENDINGS[trouble]


@_first_step_or_undo
async def test_a_repeat_must_be_over_before_the_provider_forgets(trouble: str) -> None:
    """It remembers for 100 seconds and a call may take 60, so the last repeat leaves by 40."""
    provider = BadProvider(lost=(0,) * 9, lookups=deque([_cannot_look_up] * 9))

    async with _selling(_shop_with(trouble, provider, remembers=100)) as run:
        pause = await run.pause()

    assert len(provider.requests) > 2
    assert provider.requests[-1] - provider.requests[0] <= timedelta(seconds=40)
    assert pause.human_required_reason == "provider_reconciliation_unsupported"


@dataclass(kw_only=True)
class _SaysNoToARepeat(BadProvider):
    no: NoEffectConfirmed

    async def execute(self, command: Order, context: EffectContext) -> EffectOutcome:
        confirmed = await super().execute(command, context)
        return self.no if len(self.requests) == 2 else confirmed


@_first_step_or_undo
@pytest.mark.parametrize(
    "no",
    [_BUSY, NoEffectConfirmed(reason="the first one is still on its way")],
    ids=["busy", "refused"],
)
async def test_a_no_to_a_repeat_is_no_answer_about_the_first_request(
    trouble: str, no: NoEffectConfirmed
) -> None:
    provider = _SaysNoToARepeat(lost=(0,), lookups=deque([_cannot_look_up] * 9), no=no)

    state = await _sell(_shop_with(trouble, provider, remembers=86_400))

    assert len(provider.requests) == 3
    assert state.status is _ENDINGS[trouble]


@_later_step_or_undo
@pytest.mark.parametrize(
    "outage",
    [
        lambda: BadProvider(lost=(None, None)),
        lambda: _SaysNoToARepeat(lost=(None,), no=_BUSY),
    ],
    ids=["503 twice", "503, then 429"],
)
async def test_a_short_outage_does_not_undo_good_work(
    trouble: str, outage: Callable[[], BadProvider]
) -> None:
    provider = outage()

    state = await _sell(_shop_with(trouble, provider))

    assert len(provider.requests) == 3
    assert state.status is _ENDINGS[trouble]


@_later_step_or_undo
@pytest.mark.parametrize(
    ("lookups", "patience_seconds", "questions", "reason"),
    [
        ([_cannot_look_up], 600, 1, "provider_reconciliation_unsupported"),
        ([_fails] * 99, 600, 16, "reconciliation_activity_failed"),
        ([_fails] * 99, 0, 1, "reconciliation_activity_failed"),
        ([_contradicts_itself] * 99, 30, 6, "provider_evidence_conflict"),
    ],
    ids=["cannot look things up", "away for ten minutes", "no patience", "half a minute"],
)
async def test_what_stays_unknown_is_for_a_person_and_the_run_stays_open(
    trouble: str, lookups: list[Lookup], patience_seconds: int, questions: int, reason: str
) -> None:
    provider = BadProvider(lost=(0,), lookups=deque(lookups))
    shop = _shop_with(trouble, provider)

    async with _selling(shop, shop_order(_SAGA_ID, patience_seconds=patience_seconds)) as run:
        pause = await run.pause()
        status = (await run.handle.describe()).status

    assert status is WorkflowExecutionStatus.RUNNING
    assert pause.human_required_reason == reason
    assert pause.events[-1].details["tool_name"] == trouble
    assert (len(provider.requests), len(provider.questions)) == (1, questions)
    assert trouble == "refund" or shop.refund.requests == [], "the charge is not refunded yet"


@_later_step_or_undo
async def test_a_person_says_that_it_happened(trouble: str) -> None:
    provider = BadProvider(lost=(0,), lookups=deque([_cannot_look_up]))

    async with _selling(_shop_with(trouble, provider)) as run:
        await run.decide(await run.pause(), "happened", _RECEIPT)
        state = await run.handle.result()

    last = state.compensations[-1]
    receipt = last.compensation_receipt if trouble == "refund" else last.forward_receipt
    assert receipt == _RECEIPT
    (event,) = (event for event in state.events if event.kind == "human_resolved")
    shown = thaw_json_object(event.details)["public_receipt"]
    assert shown == {"confirmed_by": "phone", "session_id": "[REDACTED]"}
    assert len(provider.requests) == 1
    assert state.status is _ENDINGS[trouble]


@_later_step_or_undo
@pytest.mark.parametrize(
    ("decision", "last_look", "requests"),
    [
        ("did_not_happen", [_cannot_look_up], 2),
        ("did_not_happen", [_fails], 2),
        ("did_not_happen", [], 1),
        ("try_again", [], 1),
    ],
    ids=["nobody can check that", "the provider is away", "it did happen", "try again"],
)
async def test_a_person_gets_the_run_going_again_but_the_provider_knows_better(
    trouble: str, decision: Decision, last_look: list[Lookup], requests: int
) -> None:
    provider = BadProvider(lost=(0,), lookups=deque([_cannot_look_up, *last_look]))

    async with _selling(_shop_with(trouble, provider)) as run:
        await run.decide(await run.pause(), decision)
        state = await run.handle.result()

    assert len(provider.requests) == requests
    assert state.status is _ENDINGS[trouble]


@pytest.mark.parametrize(
    ("last_look", "recalls"),
    [([_cannot_look_up], 0), ([_fails], 0), ([], 1)],
    ids=["nobody can check that", "the provider is away", "it did happen"],
)
async def test_a_step_that_a_person_gives_up_ends_the_run_and_all_that_was_done_is_undone(
    last_look: list[Lookup], recalls: int
) -> None:
    provider = BadProvider(lost=(0,), lookups=deque([_cannot_look_up, *last_look]))
    shop = _shop_with("ship", provider)

    async with _selling(shop) as run:
        await run.decide(await run.pause(), "give_up")
        state = await run.handle.result()

    assert len(provider.requests) == 1
    assert (len(shop.recall.requests), len(shop.refund.requests)) == (recalls, 1)
    assert state.status is SagaStatus.COMPENSATED_VERIFIED


@pytest.mark.parametrize("decision", ["did_not_happen", "give_up"])
async def test_nobody_can_decide_that_work_in_progress_did_not_happen(decision: Decision) -> None:
    provider = BadProvider(lost=(0,), lookups=deque([_cannot_look_up, _in_progress]))
    shop = _shop_with("ship", provider)

    async with _selling(shop) as run:
        first = await run.pause()
        await run.decide(first, decision)
        second = await run.pause(after=first)
        refunds = len(shop.refund.requests)
        await run.decide(second, "try_again")
        state = await run.handle.result()

    assert second.human_required_reason == "provider_pending"
    assert (len(provider.requests), refunds) == (1, 0)
    assert state.status is SagaStatus.SUCCEEDED_VERIFIED


async def test_an_undo_cannot_be_given_up() -> None:
    provider = BadProvider(lost=(0,), lookups=deque([_cannot_look_up]))

    async with _selling(_shop_with("refund", provider)) as run:
        pause = await run.pause()
        with pytest.raises(WorkflowUpdateFailedError) as refused:
            await run.decide(pause, "give_up")
        await run.decide(pause, "try_again")
        state = await run.handle.result()

    assert cast(ApplicationError, refused.value.cause).message == (
        "An undo can't be given up: the step it undoes did happen."
    )
    assert state.status is SagaStatus.COMPENSATED_VERIFIED


async def test_an_undo_that_cannot_be_filled_in_is_for_a_person_at_once() -> None:
    """Waiting doesn't change what the charge returned. A fixed worker does, so try again tries."""
    shop = _shop_with("refund", BadProvider())
    shop.refund_asks_for = _OrderInEuros

    async with _selling(shop) as run:
        first = await run.pause()
        await run.decide(first, "try_again")
        second = await run.pause(after=first)
        await run.decide(second, "happened", _RECEIPT)
        state = await run.handle.result()

    refused, asked = first.events[-2:]
    assert asked.recorded_at - refused.recorded_at < timedelta(seconds=30)
    assert first.human_required_reason == "command_rejected"
    tried = [event.kind for event in second.events[len(first.events) :]]
    assert tried == ["human_resolved", "compensation_result", "status_changed"]
    assert shop.refund.requests == []
    assert state.status is SagaStatus.COMPENSATED_VERIFIED


@_later_step_or_undo
async def test_only_one_of_two_decisions_counts(trouble: str) -> None:
    provider = BadProvider(lost=(0,), lookups=deque([_cannot_look_up] * 2))

    async with _selling(_shop_with(trouble, provider)) as run:
        pause = await run.pause()
        told = await asyncio.gather(
            run.decide(pause, "happened", _RECEIPT),
            run.decide(pause, "did_not_happen"),
            return_exceptions=True,
        )
        state = await run.handle.result()

    (refusal,) = [answer for answer in told if isinstance(answer, WorkflowUpdateFailedError)]
    assert cast(ApplicationError, refusal.cause).type == "HumanResolutionStale"
    assert len(provider.requests) == (1 if refusal is told[1] else 2)
    assert state.status is _ENDINGS[trouble]


@_first_step_or_undo
async def test_a_cancel_does_not_close_a_run_that_waits_for_a_person(trouble: str) -> None:
    provider = BadProvider(lost=(0,), lookups=deque([_cannot_look_up]))
    shop = _shop_with(trouble, provider)

    async with _selling(shop) as run:
        pause = await run.pause()
        await run.handle.cancel()
        await run.decide(pause, "happened", _RECEIPT)
        state = await run.handle.result()

    assert state.status is SagaStatus.COMPENSATED_VERIFIED
    assert trouble == "refund" or (shop.ship, len(shop.refund.requests)) == (BadProvider(), 1)


@dataclass
class _TakesItsTime(BadProvider):
    is_at_work: asyncio.Event = field(default_factory=asyncio.Event)
    may_answer: asyncio.Event = field(default_factory=asyncio.Event)

    async def execute(self, command: Order, context: EffectContext) -> EffectOutcome:
        self.is_at_work.set()
        await self.may_answer.wait()
        return await super().execute(command, context)


@_first_step_or_undo
async def test_a_cancel_waits_for_an_answer_that_is_on_its_way(trouble: str) -> None:
    provider = _TakesItsTime()
    shop = _shop_with(trouble, provider)

    async with _selling(shop) as run:
        await provider.is_at_work.wait()
        await run.handle.cancel()
        await query_saga_state(run.handle)  # By the time this answers, the run knows of the cancel.
        provider.may_answer.set()
        state = await run.handle.result()

    assert (len(provider.requests), len(provider.questions)) == (1, 0)
    assert len(shop.refund.requests) == 1
    assert state.status is SagaStatus.COMPENSATED_VERIFIED


async def test_a_cancel_while_a_step_is_unclear_undoes_it_once_it_turns_up() -> None:
    shop = _shop_with("charge", BadProvider(lost=(25,)))

    async with _selling(shop) as run:
        await run.until_history_has("timer_started_event_attributes")
        await run.handle.cancel()
        state = await run.handle.result()

    assert (len(shop.charge.requests), len(shop.refund.requests)) == (1, 1)
    assert shop.ship == BadProvider(), "nothing new is started"
    assert state.status is SagaStatus.COMPENSATED_VERIFIED


@dataclass(frozen=True)
class _ThinksAboutTheParcel(Agent):
    is_thinking: asyncio.Event = field(default_factory=asyncio.Event)
    may_answer: asyncio.Event = field(default_factory=asyncio.Event)

    async def next_action(
        self, observation: SagaObservation, available_tools: Sequence[ToolDescriptor]
    ) -> AgentProposal:
        if "charge" not in {tool.name for tool in available_tools}:
            self.is_thinking.set()
            await self.may_answer.wait()
        return await super().next_action(observation, available_tools)


async def test_a_cancel_that_comes_in_together_with_an_answer_still_undoes_the_charge() -> None:
    shop, agent = _Shop(), _ThinksAboutTheParcel(Ledger(Path("nobody writes here")))

    async with (
        asyncio.timeout(_A_TEST_HANGS_AFTER_SECONDS),
        await shop_temporal() as temporal,
        shop_hands(temporal.client, "shop", agent, shop.registry()),
    ):
        async with shop_desk(temporal.client, "shop"):
            handle = await start_saga(temporal.client, shop_order(_SAGA_ID), task_queue="shop")
            await agent.is_thinking.wait()
        # Nobody looks after the run now. The next Worker hears the answer and the cancel at once.
        agent.may_answer.set()
        run = _Run(temporal, handle)
        await run.until_history_has("activity_task_completed_event_attributes", times=3)
        await handle.cancel()
        async with shop_desk(temporal.client, "shop"):
            state = await handle.result()

    assert (len(shop.charge.requests), len(shop.refund.requests)) == (1, 1)
    assert shop.ship == BadProvider(), "nothing new is started"
    assert state.status is SagaStatus.COMPENSATED_VERIFIED


@pytest.mark.parametrize(
    ("stuck", "ledger_in_the_end"),
    [("charge", ["charge", "ship"]), ("refund", ["charge", "refund"])],
)
async def test_a_worker_killed_before_it_heard_the_answer_does_not_make_it_happen_twice(
    tmp_path: Path, stuck: str, ledger_in_the_end: list[str]
) -> None:
    ledger = Ledger(tmp_path / "ledger.txt")
    async with asyncio.timeout(_A_TEST_HANGS_AFTER_SECONDS), await shop_temporal() as temporal:
        client = temporal.client
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            *("-m", "tests.support.shop"),
            *(client.service_client.config.target_host, "shop", str(ledger.path), stuck),
            cwd=_REPOSITORY,
        )
        order = shop_order(_SAGA_ID, call_timeout_seconds=2)
        handle = await start_saga(client, order, task_queue="shop")
        while True:
            if stuck in ledger.lines():
                break
            await asyncio.sleep(0.05)
        process.kill()
        await process.wait()

        healthy = stuck_shop(ledger, stuck="nothing", ships=stuck != "refund")
        async with shop_worker(client, "shop", Agent(ledger), healthy):
            state = await handle.result()

    assert ledger.lines() == ledger_in_the_end
    assert state.status is _ENDINGS[stuck]
