from __future__ import annotations

import re
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated, Final, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from agentic_saga.contracts.common import JsonObject

type _BoundedText = Annotated[str, Field(min_length=1, max_length=500)]
_OPAQUE_REFERENCE = re.compile(
    r"^opaque://[a-z][a-z0-9.-]{0,63}/[A-Za-z0-9_-]{8,128}/v[1-9][0-9]*$"
)
_MAX_PARTIAL_RECEIPTS: Final[int] = 256


class EffectConfirmed(BaseModel):
    """Say that it happened, and return the provider's receipt.

    The undo step gets the receipt exactly as it is, so put in what the undo needs: a payment
    number, a booking number. Where a field is also one of the step's arguments, the receipt counts.

    The receipt stays in Temporal's history, where everybody with access can read it. Never put in a
    password, a key or a card number: the agent and the company that runs the language model can
    read long numbers.
    """

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: Literal["effect_confirmed"] = "effect_confirmed"
    receipt: JsonObject


class NoEffectConfirmed(BaseModel):
    """Say that nothing happened, for certain.

    Normally the provider refused: the step failed, and the finished steps are undone. With
    ``try_again=True`` it was only busy, for example because of a rate limit: the same request is
    sent again after a wait, and nothing is undone.
    """

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: Literal["no_effect_confirmed"] = "no_effect_confirmed"
    reason: _BoundedText
    try_again: bool = False


class PartialEffectConfirmed(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: Literal["partial_effect_confirmed"] = "partial_effect_confirmed"
    receipts: tuple[JsonObject, ...] = Field(min_length=1, max_length=_MAX_PARTIAL_RECEIPTS)


class OutcomeUnknown(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: Literal["outcome_unknown"] = "outcome_unknown"
    correlation: _BoundedText


type EffectOutcome = Annotated[
    EffectConfirmed | NoEffectConfirmed | PartialEffectConfirmed | OutcomeUnknown,
    Field(discriminator="kind"),
]


def is_safe_outcome_correlation(value: str) -> bool:
    """Return whether a provider reference is opaque and safe to persist."""
    return _OPAQUE_REFERENCE.fullmatch(value) is not None


def generated_outcome_correlation(
    saga_id: str, operation_id: str, delivery_attempt: int, category: str
) -> str:
    """Build a deterministic opaque reference from stable public execution identity."""
    material = f"{saga_id}\0{operation_id}\0{delivery_attempt}\0{category}".encode()
    return f"opaque://agentic-saga/{sha256(material).hexdigest()}/v1"


class ReconcileEffectConfirmed(BaseModel):
    """Say that it did happen. The receipt is treated like the one in ``EffectConfirmed``."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: Literal["reconcile_effect_confirmed"] = "reconcile_effect_confirmed"
    receipt: JsonObject


class ReconcileNoEffectConfirmed(BaseModel):
    """Say that it did not happen. The same request is then sent again.

    "I found nothing" is believed once it is still the answer a minute after the step's own answer
    got lost: until then the provider may be at work on the request. ``final=True`` says that it
    never will happen, for example because the provider lists the request as refused. That counts at
    once, so never use it for "I found nothing".
    """

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: Literal["reconcile_no_effect_confirmed"] = "reconcile_no_effect_confirmed"
    reason: _BoundedText
    final: bool = False


class ReconcilePending(BaseModel):
    """Say that the provider is still at work on it. It is asked again after ``check_after``."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: Literal["reconcile_pending"] = "reconcile_pending"
    correlation: _BoundedText
    check_after: AwareDatetime

    @field_validator("check_after")
    @classmethod
    def require_utc(cls, value: datetime) -> datetime:
        if value.utcoffset() != UTC.utcoffset(value):
            raise ValueError("check_after must use UTC")
        return value


class ReconcileConflict(BaseModel):
    """Say that the provider contradicts itself. It is asked again, and then a person decides."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: Literal["reconcile_conflict"] = "reconcile_conflict"
    reason: _BoundedText


class ReconcileUnsupported(BaseModel):
    """Say that this provider can't look anything up.

    The request is only sent again if ``idempotency_retention_seconds`` says that the provider
    recognises it. Otherwise a person decides.
    """

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: Literal["reconcile_unsupported"] = "reconcile_unsupported"
    reason: _BoundedText


type ReconciliationOutcome = Annotated[
    ReconcileEffectConfirmed
    | ReconcileNoEffectConfirmed
    | ReconcilePending
    | ReconcileConflict
    | ReconcileUnsupported,
    Field(discriminator="kind"),
]
