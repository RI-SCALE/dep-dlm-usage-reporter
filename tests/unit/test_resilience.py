"""RetryTransport against httpx.MockTransport (Design-001, "Resilience")."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

import httpx
import pytest

from usage_reporter.adapters.resilience import RetryTransport, retry_after_seconds

Step = httpx.Response | Exception


class Script:
    """Answers with the given steps in order and records the bodies it saw."""

    def __init__(self, *steps: Step) -> None:
        self._steps: Iterator[Step] = iter(steps)
        self.bodies: list[bytes] = []

    @property
    def calls(self) -> int:
        return len(self.bodies)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(request.read())
        step = next(self._steps)
        if isinstance(step, Exception):
            raise step
        return step


def _client(
    script: Script, attempts: int = 4, max_wait: float = 30.0
) -> tuple[httpx.Client, list[float]]:
    waits: list[float] = []
    transport = RetryTransport(
        httpx.MockTransport(script),
        attempts=attempts,
        initial_wait=0.5,
        max_wait=max_wait,
        sleep=waits.append,
    )
    return httpx.Client(base_url="https://api.test", transport=transport), waits


class TestWhatIsRetried:
    def test_a_get_after_a_connection_error(self) -> None:
        script = Script(httpx.ConnectError("refused"), httpx.Response(200))
        client, waits = _client(script)
        assert client.get("/x").status_code == 200
        assert script.calls == 2
        assert len(waits) == 1

    def test_a_post_that_never_left(self) -> None:
        script = Script(httpx.ConnectTimeout("slow"), httpx.Response(201))
        client, _ = _client(script)
        assert client.post("/x", json={"value": 1}).status_code == 201
        assert script.bodies == [b'{"value":1}', b'{"value":1}']

    @pytest.mark.parametrize("status", [429, 503])
    def test_a_post_the_server_did_not_process(self, status: int) -> None:
        script = Script(httpx.Response(status), httpx.Response(201))
        client, _ = _client(script)
        assert client.post("/x", json={}).status_code == 201
        assert script.calls == 2

    @pytest.mark.parametrize("status", [502, 504])
    def test_a_get_through_a_failing_gateway(self, status: int) -> None:
        script = Script(httpx.Response(status), httpx.Response(200))
        client, _ = _client(script)
        assert client.get("/x").status_code == 200

    def test_a_get_after_a_read_timeout(self) -> None:
        script = Script(httpx.ReadTimeout("slow"), httpx.Response(200))
        client, _ = _client(script)
        assert client.get("/x").status_code == 200

    def test_a_repeatable_post_after_a_dropped_connection(self) -> None:
        script = Script(httpx.ReadError("reset"), httpx.Response(200))
        transport = RetryTransport(
            httpx.MockTransport(script), repeatable=True, sleep=lambda _: None
        )
        client = httpx.Client(base_url="https://idp.test", transport=transport)
        assert client.post("/token", data={"grant_type": "client_credentials"}).status_code == 200
        assert script.calls == 2


class TestWhatIsNotRetried:
    @pytest.mark.parametrize("status", [502, 504])
    def test_a_post_through_a_failing_gateway_may_have_landed(self, status: int) -> None:
        script = Script(httpx.Response(status))
        client, waits = _client(script)
        assert client.post("/x", json={}).status_code == status
        assert (script.calls, waits) == (1, [])

    @pytest.mark.parametrize(
        "exc", [httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("dropped")]
    )
    def test_a_post_that_may_have_landed_is_left_to_the_caller(self, exc: Exception) -> None:
        script = Script(exc)
        client, _ = _client(script)
        with pytest.raises(type(exc)):
            client.post("/x", json={})
        assert script.calls == 1

    @pytest.mark.parametrize("status", [400, 401, 404, 500])
    def test_other_statuses(self, status: int) -> None:
        script = Script(httpx.Response(status))
        client, _ = _client(script)
        assert client.get("/x").status_code == status
        assert script.calls == 1


class TestGivingUp:
    def test_returns_the_last_response(self) -> None:
        script = Script(*(httpx.Response(503) for _ in range(3)))
        client, waits = _client(script, attempts=3)
        assert client.get("/x").status_code == 503
        assert (script.calls, len(waits)) == (3, 2)

    def test_raises_the_last_exception(self) -> None:
        script = Script(*(httpx.ConnectError("refused") for _ in range(3)))
        client, _ = _client(script, attempts=3)
        with pytest.raises(httpx.ConnectError):
            client.get("/x")
        assert script.calls == 3

    def test_one_attempt_means_no_retry(self) -> None:
        script = Script(httpx.Response(503))
        client, waits = _client(script, attempts=1)
        assert client.get("/x").status_code == 503
        assert waits == []

    def test_at_least_one_attempt_is_required(self) -> None:
        with pytest.raises(ValueError, match="attempts"):
            RetryTransport(httpx.MockTransport(Script()), attempts=0)


class TestWaiting:
    def test_backoff_grows_with_jitter_and_stays_capped(self) -> None:
        script = Script(*(httpx.ConnectError("refused") for _ in range(3)), httpx.Response(200))
        client, waits = _client(script, max_wait=30.0)
        client.get("/x")
        assert len(waits) == 3
        for n, wait in enumerate(waits):  # initial 0.5 doubling, plus up to 1s jitter
            assert 0.5 * 2**n <= wait <= 0.5 * 2**n + 1

    def test_honours_retry_after_in_seconds(self) -> None:
        script = Script(httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200))
        client, waits = _client(script)
        client.get("/x")
        assert waits == [7.0]

    def test_caps_a_long_retry_after(self) -> None:
        script = Script(httpx.Response(503, headers={"Retry-After": "600"}), httpx.Response(200))
        client, waits = _client(script, max_wait=30.0)
        client.get("/x")
        assert waits == [30.0]

    def test_an_unreadable_retry_after_falls_back_to_backoff(self) -> None:
        script = Script(httpx.Response(429, headers={"Retry-After": "soon"}), httpx.Response(200))
        client, waits = _client(script)
        client.get("/x")
        assert 0.5 <= waits[0] <= 1.5


class TestRetryAfter:
    NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

    @pytest.mark.parametrize(
        ("header", "seconds"),
        [
            ("10", 10.0),
            ("Wed, 02 Dec 2026 12:00:10 GMT", 10.0),
            ("Wed, 02 Dec 2026 11:59:00 GMT", 0.0),  # in the past: retry now
        ],
    )
    def test_reads_seconds_and_http_dates(self, header: str, seconds: float) -> None:
        response = httpx.Response(503, headers={"Retry-After": header})
        assert retry_after_seconds(response, now=lambda: self.NOW) == seconds

    @pytest.mark.parametrize("headers", [{}, {"Retry-After": "soon"}, {"Retry-After": " "}])
    def test_absent_or_unreadable_is_none(self, headers: dict[str, str]) -> None:
        assert retry_after_seconds(httpx.Response(503, headers=headers)) is None


def test_a_retry_is_logged_without_query_or_headers(caplog: pytest.LogCaptureFixture) -> None:
    script = Script(httpx.Response(503), httpx.Response(200))
    client, _ = _client(script)
    client.get("/metrics", params={"secret": "s3cr3t"}, headers={"Authorization": "Bearer t0k"})
    message = caplog.records[-1].getMessage()
    assert "GET api.test/metrics after 503" in message
    assert "s3cr3t" not in message
    assert "t0k" not in message
