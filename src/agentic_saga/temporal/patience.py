"""How often to try something again, and how long to wait between two tries."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

from temporalio.common import RetryPolicy

# The waits between two tries: 1, 2, 4 ... seconds, then a minute each. A minute is soon enough for
# a person waiting for an order, and no burden on a service that is just getting back up.
_FIRST_WAIT_SECONDS = 1
_WAITS_GROW_BY = 2
_LONGEST_WAIT_SECONDS = 60

ONE_TRY = RetryPolicy(maximum_attempts=1)


def growing_waits(patience_seconds: int) -> Iterator[int]:
    """Yield one wait after the other until they fill the patience."""
    waited, wait = 0, _FIRST_WAIT_SECONDS
    while waited < patience_seconds:
        yield wait
        waited += wait
        wait = min(_WAITS_GROW_BY * wait, _LONGEST_WAIT_SECONDS)


def patient_retry(patience_seconds: int) -> RetryPolicy:
    """Let Temporal ask again and again: for calls that change nothing, so twice does no harm."""
    return RetryPolicy(
        initial_interval=timedelta(seconds=_FIRST_WAIT_SECONDS),
        backoff_coefficient=_WAITS_GROW_BY,
        maximum_interval=timedelta(seconds=_LONGEST_WAIT_SECONDS),
        maximum_attempts=1 + sum(1 for _ in growing_waits(patience_seconds)),
    )
