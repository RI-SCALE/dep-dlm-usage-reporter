"""Retries for transient HTTP failures (Design-001, "Resilience").

`RetryTransport` wraps an httpx transport, so every adapter (Rucio, ARGO and
the token endpoints) gets the same policy without changing its own error
handling:

- Not sent (connect error or connect timeout), 429 and 503: retried for every
  method, the server did not process the request.
- Maybe sent (read or write timeout, dropped connection), 502 and 504:
  retried for idempotent methods only. A POST may have landed; ArgoSink looks
  the record up again instead, never a blind retry.
- Waits grow exponentially with jitter; Retry-After (seconds or HTTP date)
  wins when present, capped at `max_wait`.
- After the last attempt the last response is returned, or the last
  exception raised, so the adapters' own status handling decides (record
  error, or abort).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import cast

import httpx
from tenacity import (
    RetryCallState,
    Retrying,
    retry_if_exception,
    retry_if_result,
    stop_after_attempt,
    wait_exponential_jitter,
)

log = logging.getLogger(__name__)

IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout)
MAYBE_SENT = (httpx.ReadTimeout, httpx.WriteTimeout, httpx.ReadError, httpx.RemoteProtocolError)
RETRY_ALWAYS = frozenset({429, 503})
RETRY_IF_IDEMPOTENT = frozenset({502, 504})


def retry_after_seconds(
    response: httpx.Response,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> float | None:
    """Retry-After as seconds from now; None if absent or unreadable."""
    value = response.headers.get("Retry-After", "").strip()
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - now()).total_seconds())


class RetryTransport(httpx.BaseTransport):
    """httpx transport that retries transient failures, then hands over."""

    def __init__(
        self,
        inner: httpx.BaseTransport | None = None,
        *,
        attempts: int = 4,
        initial_wait: float = 0.5,
        max_wait: float = 30.0,
        repeatable: bool = False,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """`repeatable`: every request may be sent again, POST included (token endpoints:
        asking for a token has no side effect)."""
        if attempts < 1:
            raise ValueError("attempts must be at least 1")
        self._inner = inner or httpx.HTTPTransport()
        self._attempts = attempts
        self._max_wait = max_wait
        self._backoff = wait_exponential_jitter(multiplier=initial_wait, max=max_wait)
        self._sleep = sleep
        self._repeatable = repeatable

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        idempotent = self._repeatable or request.method in IDEMPOTENT_METHODS
        retrying = Retrying(
            stop=stop_after_attempt(self._attempts),
            retry=(
                retry_if_exception(lambda exc: _retry_exception(exc, idempotent))
                | retry_if_result(lambda response: _retry_status(response, idempotent))
            ),
            wait=self._wait,
            sleep=self._sleep,
            before_sleep=_log_retry(request),
            retry_error_callback=_last_outcome,
        )
        return retrying(self._inner.handle_request, request)

    def close(self) -> None:
        self._inner.close()

    def _wait(self, state: RetryCallState) -> float:
        outcome = state.outcome
        if outcome is not None and not outcome.failed:
            after = retry_after_seconds(outcome.result())
            if after is not None:
                return min(after, self._max_wait)
        return float(self._backoff(state))


def _retry_exception(exc: BaseException, idempotent: bool) -> bool:
    return isinstance(exc, NOT_SENT) or (idempotent and isinstance(exc, MAYBE_SENT))


def _retry_status(response: httpx.Response, idempotent: bool) -> bool:
    status = response.status_code
    return status in RETRY_ALWAYS or (idempotent and status in RETRY_IF_IDEMPOTENT)


def _last_outcome(state: RetryCallState) -> httpx.Response:
    """Out of attempts: the last response, or the last exception raised."""
    outcome = state.outcome
    if outcome is None:  # pragma: no cover - tenacity always sets it
        raise RuntimeError("no attempt was made")
    return cast(httpx.Response, outcome.result())


def _log_retry(request: httpx.Request) -> Callable[[RetryCallState], None]:
    target = f"{request.method} {request.url.host}{request.url.path}"  # no query, no headers

    def before_sleep(state: RetryCallState) -> None:
        outcome = state.outcome
        if outcome is None:  # pragma: no cover - tenacity always sets it
            return
        if outcome.failed:
            reason = type(outcome.exception()).__name__
        else:
            response: httpx.Response = outcome.result()
            reason = str(response.status_code)
            response.close()  # its connection goes back to the pool before the retry
        wait = state.next_action.sleep if state.next_action else 0.0
        log.warning(
            "retrying %s after %s (attempt %d, waiting %.1fs)",
            target,
            reason,
            state.attempt_number,
            wait,
        )

    return before_sleep
