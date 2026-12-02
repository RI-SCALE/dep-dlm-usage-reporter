"""Local stack for integration tests: docker/docker-compose.yml through
testcontainers, or an already running stack (`make up` with
SEED_DAY=2026-11-22) when REPORTER_TEST_RUCIO_URL, REPORTER_TEST_KEYCLOAK_URL
and REPORTER_TEST_ARGO_URL are all set.

Failure-mode tests (marker `failure_modes`) also use toxiproxy from the same
stack: its API on 8474 and one proxy per dependency (Rucio 18080, Keycloak
18081, ARGO stub 18082, see docker/toxiproxy.json)."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path

import httpx
import pytest
from dotenv import dotenv_values
from testcontainers.compose import DockerCompose

DOCKER_DIR = Path(__file__).resolve().parents[2] / "docker"
LOCAL_ENV = DOCKER_DIR / "local.env"
SEED_DAY = date(2026, 11, 22)  # fixed, so tests never race midnight

TOXIPROXY_API = 8474
PROXY_PORTS = {"rucio": 18080, "keycloak": 18081, "argo": 18082}

RunReporter = Callable[[dict[str, str]], "subprocess.CompletedProcess[str]"]


@pytest.fixture(scope="session")
def stack() -> Iterator[dict[str, str]]:
    running = {
        name: os.environ.get(f"REPORTER_TEST_{name.upper()}_URL")
        for name in ("rucio", "keycloak", "argo")
    }
    if all(running.values()):
        yield {name: str(url) for name, url in running.items()}
        return
    os.environ["SEED_DAY"] = SEED_DAY.isoformat()  # read by the compose file
    with DockerCompose(DOCKER_DIR, compose_file_name="docker-compose.yml", wait=True) as compose:

        def url(service: str, port: int) -> str:
            host = compose.get_service_host(service, port)
            return f"http://{host}:{compose.get_service_port(service, port)}"

        yield {
            "rucio": url("rucio-server", 80),
            "keycloak": url("keycloak", 8080),
            "argo": url("argo-stub", 8080),
        }


@pytest.fixture(scope="session")
def rucio_url(stack: dict[str, str]) -> str:
    return stack["rucio"]


@pytest.fixture(scope="session")
def keycloak_url(stack: dict[str, str]) -> str:
    return stack["keycloak"]


@pytest.fixture(scope="session")
def argo_url(stack: dict[str, str]) -> str:
    return stack["argo"]


# ── Failure modes (toxiproxy) ────────────────────────────────────────────────


class Toxiproxy:
    """Toxiproxy's HTTP API: break a dependency for one test, then reset."""

    def __init__(self, url: str) -> None:
        self._http = httpx.Client(base_url=url, timeout=5)

    def down(self, proxy: str) -> None:
        self._http.post(f"/proxies/{proxy}", json={"enabled": False}).raise_for_status()

    def latency(self, proxy: str, ms: int) -> None:
        self._http.post(
            f"/proxies/{proxy}/toxics",
            json={"type": "latency", "stream": "downstream", "attributes": {"latency": ms}},
        ).raise_for_status()

    def reset(self) -> None:  # re-enables every proxy, removes every toxic
        self._http.post("/reset").raise_for_status()

    def close(self) -> None:
        self._http.close()


def _stack_host(stack: dict[str, str]) -> str:
    """Host the stack's ports are published on (0.0.0.0 locally, the Docker host in CI)."""
    return httpx.URL(stack["rucio"]).host


def _local_env() -> dict[str, str]:
    return {k: v for k, v in dotenv_values(LOCAL_ENV).items() if v is not None}


@pytest.fixture
def toxiproxy(stack: dict[str, str]) -> Iterator[Toxiproxy]:
    proxy = Toxiproxy(f"http://{_stack_host(stack)}:{TOXIPROXY_API}")
    proxy.reset()
    yield proxy
    proxy.reset()
    proxy.close()


@pytest.fixture
def proxied(stack: dict[str, str]) -> dict[str, str]:
    """Reporter settings that route Rucio, Keycloak and ARGO through toxiproxy.

    Token URLs keep local.env's realm and path; only host and port change.
    Keycloak's issuer is fixed (KC_HOSTNAME), so Rucio accepts these tokens.
    """
    host = _stack_host(stack)
    env = _local_env()

    def via_keycloak(key: str) -> str:
        return str(httpx.URL(env[key]).copy_with(host=host, port=PROXY_PORTS["keycloak"]))

    return {
        "REPORTER_RUCIO_HOST": f"http://{host}:{PROXY_PORTS['rucio']}",
        "REPORTER_ARGO_ENDPOINT": f"http://{host}:{PROXY_PORTS['argo']}",
        "REPORTER_RUCIO_TOKEN_URL": via_keycloak("REPORTER_RUCIO_TOKEN_URL"),
        "REPORTER_ARGO_TOKEN_URL": via_keycloak("REPORTER_ARGO_TOKEN_URL"),
    }


@pytest.fixture
def run_reporter() -> RunReporter:
    """One CLI run for SEED_DAY with docker/local.env plus the given overrides."""
    base = _local_env() | {"REPORTER_DAY": SEED_DAY.isoformat()}

    def run(overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("REPORTER_TEST_")}
        return subprocess.run(
            [sys.executable, "-m", "usage_reporter.main"],
            env=env | base | overrides,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )

    return run
