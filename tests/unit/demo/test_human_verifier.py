from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from agentic_saga.temporal.contracts import (
    HumanResolutionVerificationRequest,
    HumanResolutionVerificationResult,
)
from examples.ecommerce import demo as checkout
from examples.order_concern import demo as order_concern

_SAGA_ID = "saga_1234567890abcdef"
_OPERATION_ID = f"op_{'a' * 64}"
type _Authorize = Callable[[str, str, int, str], str]
type _Verify = Callable[
    [HumanResolutionVerificationRequest], Awaitable[HumanResolutionVerificationResult]
]


@pytest.mark.parametrize(
    ("authorize", "verify"),
    [
        (checkout._demo_authorization, checkout.verify_demo_human_resolution),
        (order_concern._support_authorization, order_concern.verify_support_lead_resolution),
    ],
    ids=["checkout", "order concern"],
)
@pytest.mark.parametrize(
    "something_else",
    [{"operation_id": f"op_{'b' * 64}"}, {"decision": "give_up", "receipt": None}],
    ids=["another step", "another decision"],
)
@pytest.mark.asyncio
async def test_an_approval_is_good_for_one_decision_about_one_step(
    authorize: _Authorize, verify: _Verify, something_else: dict[str, object]
) -> None:
    request = HumanResolutionVerificationRequest(
        saga_id=_SAGA_ID,
        operation_id=_OPERATION_ID,
        based_on_event_seq=7,
        authorization_reference=authorize(_SAGA_ID, _OPERATION_ID, 7, "happened"),
        decision="happened",
        receipt={"operator_confirmation": "refund_verified"},
    )

    assert (await verify(request)).verified is True
    assert (await verify(request.model_copy(update=something_else))).verified is False
