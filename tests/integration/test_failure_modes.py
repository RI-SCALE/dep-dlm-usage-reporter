"""The CLI through toxiproxy: slow and unreachable dependencies (Design-001, step 7).

Small timeouts and retries keep each run to a few seconds. The cases a TCP
proxy can't target (a lost POST response, 503 then 201) are unit-tested with
httpx.MockTransport (tests/unit/test_resilience.py, test_argo_adapter.py).
"""

from __future__ import annotations

import re

import pytest

from tests.integration.conftest import RunReporter, Toxiproxy

pytestmark = [pytest.mark.integration, pytest.mark.failure_modes]

FAST = {
    "REPORTER_TIMEOUT_SECONDS": "2",
    "REPORTER_RETRY_ATTEMPTS": "2",
    "REPORTER_RETRY_MAX_WAIT_SECONDS": "1",
}


def test_latency_below_the_timeout_is_tolerated(
    toxiproxy: Toxiproxy, proxied: dict[str, str], run_reporter: RunReporter
) -> None:
    toxiproxy.latency("rucio", 500)
    run = run_reporter(FAST | proxied)
    assert run.returncode == 2, run.stderr  # as without faults: the seeded ghost is unmapped


@pytest.mark.parametrize("dependency", ["rucio", "keycloak", "argo"])
def test_an_unreachable_dependency_aborts_after_retrying(
    toxiproxy: Toxiproxy, proxied: dict[str, str], run_reporter: RunReporter, dependency: str
) -> None:
    toxiproxy.down(dependency)
    run = run_reporter(FAST | proxied | {"REPORTER_DRY_RUN": "false"})  # ARGO is called too
    assert run.returncode == 4, run.stderr
    assert "retrying" in run.stderr
    connection_lost = r"aborted: (ConnectError|ReadError|RemoteProtocolError)"
    assert re.search(connection_lost, run.stderr), run.stderr


def test_latency_beyond_the_timeout_aborts(
    toxiproxy: Toxiproxy, proxied: dict[str, str], run_reporter: RunReporter
) -> None:
    toxiproxy.latency("rucio", 5000)
    run = run_reporter(FAST | proxied)
    assert run.returncode == 4, run.stderr
    assert "aborted: ReadTimeout" in run.stderr
