# Design-001: Usage reporter implementation

- **Status:** Proposed
- **Owner:** DEP DLM
- **Related ADR(s):** [ADR-010](https://github.com/RI-SCALE/dep-dlm-testbed/blob/main/docs/adrs/adr-010-report-transfer-usage-to-argo.md) (report daily transfer usage to ARGO) and [Design-009](https://github.com/RI-SCALE/dep-dlm-testbed/blob/main/docs/design/design-doc-009-dep-dlm-transfer-usage-reporter-for-argo-accounting.md)
  (the reporter's behaviour), both in the DEP DLM testbed docs. Those say *what* the job
  does; this doc says *how* this repository builds it. Agreed ARGO facts
  (IDs, auth, milestones) are in [argo-integration.md](argo-integration.md).

## Problem

Design-009 defines a daily job that reads finished transfers from Rucio, maps
accounts to DEP and use case, and reports each day's totals to ARGO Accounting
once.
This repository is empty apart from the README. Before writing code we need to
fix:

- **Language and layout**, so the code stays small and testable.
- **Failure handling** against two external APIs. The ARGO metric POST
  (`POST /accounting-system/installations/{id}/metrics`) is not idempotent, so a
  blind retry after a timeout can create duplicates.
- **A local test stack.** There is no public ARGO image, and Rucio only moves
  requests into `requests_history` after real transfers (FTS), so integration
  tests need seeded data and a stub.
- **Development order.** The ARGO client credentials are still pending, and
  should not block development.

## Goals

- Python 3.12, about 600–800 lines of source, with no web framework.
- A pure core (time window, aggregation, mapping rules) covered by unit tests
  written first.
- Bounded, observable failure: timeouts, retries on transient errors, and an
  abort that a re-run for the missed day recovers.
- One `make up` / `make test` stack that runs the whole job locally.

## Non-goals

- **A long-running service, HTTP API, or OpenAPI codegen.** It's a CronJob.
- **A full OpenTelemetry stack.** Structured logs and exit codes are enough for
  a daily job; add metrics later if operations need them.
- **A stateful circuit breaker.** There is no state that outlives one run; see
  Design.
- **Testing against a real ARGO instance locally.** That happens in staging
  against ARGO devel.

## Design

### Language

Python. Startup time and throughput don't matter for one run a day; the DLM
team and the sibling authz-service already use Python, ruff, mypy, pytest and
testcontainers, so tooling and hand-over carry over. Go would only buy a static
binary.

### Tooling

[uv](https://docs.astral.sh/uv/) manages Python 3.12, the virtual environment
and dependencies: runtime dependencies in `[project]`, tools in the `dev`
dependency group, all pinned in a committed `uv.lock`. The build backend is
`uv_build`. The Makefile is a thin index over `uv run` (lint, typecheck, test,
up/down), so the target names match authz-service. CI installs uv with
`astral-sh/setup-uv` and runs `make sync` (`uv sync --locked`). `make audit`
runs pip-audit on the locked runtime dependencies; ruff's `S` rules cover
SAST.

### Layout

Follows the authz-service structure, without the web parts:

```
src/usage_reporter/
  core/
    model.py        # Transfer, Group, UsageRecord, AggregateResult, ReportOutcome
    ports.py        # TransferSource, GroupMapping, AccountingSink (Protocols)
    window.py       # window(), day_bounds(), as_utc()
    mapping.py      # group_from_attributes(attributes, known_projects)
    aggregate.py    # aggregate(transfers, mapping, days) -> AggregateResult
    report.py       # report_usage(source, mapping, sink, days) -> RunSummary; failure budget
  adapters/
    rucio.py        # RucioRestSource, RucioAttributeMapping (httpx)
    argo.py         # ArgoSink: look up, then POST once (httpx)
    token.py        # client-credentials tokens (ARGO per project, Rucio), refreshed on 401
    resilience.py   # RetryTransport: one retry policy for every HTTP client
    stdout.py       # StdoutSink for dry-run
  settings.py       # pydantic-settings, secrets from env vars only
  main.py           # composition root and CLI entry point
tests/unit/  tests/integration/  (failure_modes marker: toxiproxy)
docker/  docker-compose.yml  rucio.cfg  idpsecrets.json  rucio-seed.py  realm.json  argo-stubs/  local.env
Dockerfile  .dockerignore  Makefile  pyproject.toml  uv.lock
.github/workflows/  ci.yml  release.yml
```

Both APIs are called with `httpx` directly, each with an OIDC
client-credentials token from its IdP: Rucio needs two endpoints (request
history, account attributes), ARGO two (list an installation's metrics,
POST). The Rucio client and `argo-acc-library` would add weight. The ARGO
contract is the devel OpenAPI spec (3.1.0):
[open-api](https://api.devel.acc.argo.grnet.gr/open-api), browsable in
[Swagger UI](https://api.devel.acc.argo.grnet.gr/swagger-ui/). The published
1.0.0 spec on GitHub is older and lacks `group_id`; don't use it.

import-linter enforces `core` → nothing, `adapters` → `core`, `main` → all.

### Core signatures

```python
def window(today: date, lookback_days: int) -> list[date]: ...

def aggregate(
    transfers: Iterable[Transfer],
    mapping: Mapping[str, Group | None],
    days: Sequence[date],
) -> AggregateResult:  # records, unmapped bytes per account, skipped rows
    ...

class AccountingSink(Protocol):
    def report(self, record: UsageRecord) -> ReportOutcome: ...  # CREATED, EXISTS, DRY_RUN
```

### Resilience

| Concern | Behaviour |
| --- | --- |
| Timeouts | Connect and read timeouts on every call (config) |
| Transient errors | `RetryTransport` (`tenacity`) wraps every HTTP client, Rucio, ARGO and both token endpoints. Not sent (connect error or timeout), 429 and 503: retried for every method. Maybe sent (read or write timeout, dropped connection), 502 and 504: retried for idempotent methods only, and for the token endpoints (`repeatable`: a client-credentials POST only asks for a token). Exponential backoff with jitter; `Retry-After` (seconds or HTTP date) wins, capped. After the last attempt the last response or exception goes to the adapter, whose handling below applies. |
| Per-run budget | After N records in a row are rejected, `report_usage` aborts (exit `4`); a success resets the count. This is the circuit breaker, scoped to the run. |
| ARGO POST timeout | Never retry blindly: look the record up again, POST only if it is missing |
| 401 mid-run | Fetch a new token once, retry once |
| Other 4xx | Fail that record, continue, non-zero exit at the end |
| ARGO 5xx, 401 or 403 after refresh | Abort the run (exit `4`) |

Exit codes: `0` ok, `2` warnings (unmapped accounts), `3` some records failed,
`4` aborted (dependency down), `1` config error.

### Configuration

Non-secret settings in a ConfigMap, secrets as environment variables from a
Kubernetes Secret (synced from Vault where available). ARGO credentials are
per accounting project, so each project carries its installation and its own
client:

```
REPORTER_RUCIO_HOST
REPORTER_RUCIO_TOKEN_URL, REPORTER_RUCIO_CLIENT_ID # OIDC client credentials
REPORTER_RUCIO_CLIENT_SECRET=...                   # from the Kubernetes Secret
REPORTER_RUCIO_SCOPE                               # optional
REPORTER_ARGO_ENDPOINT=https://api.devel.acc.argo.grnet.gr
REPORTER_ARGO_METRIC_DEFINITION_ID=6afc3e7801adaea4c9c12777
REPORTER_ARGO_TOKEN_URL
REPORTER_PROJECTS='{"RI-SCALE_ENES": {"installation_id": "6afaff4e947efcc6dea636e2",
                    "client_id": "...", "client_secret_env": "REPORTER_SECRET_ENES"}}'
REPORTER_SECRET_ENES=...   # one secret per project, from the Kubernetes Secret
REPORTER_LOOKBACK_DAYS=0  REPORTER_DRY_RUN=true   # 0: report yesterday only
REPORTER_DAY=2026-11-22                            # optional: one explicit day (re-run, backfill)
REPORTER_TIMEOUT_SECONDS=10
REPORTER_RETRY_ATTEMPTS=4                          # per HTTP call, the first included
REPORTER_RETRY_MAX_WAIT_SECONDS=30                 # cap on backoff and Retry-After
REPORTER_MAX_CONSECUTIVE_FAILURES=5                # records rejected in a row, then abort
```

Projects missing from `REPORTER_PROJECTS` count as unmapped, so the job can
start with `RI-SCALE_ENES` alone.

### Local stack (`docker/docker-compose.yml`)

| Service | Purpose |
| --- | --- |
| `ruciodb`, `rucio-server` | Real Rucio API (release 41.2.1, as in dep-dlm-testbed). Before the server starts, `rucio-seed.py` bootstraps the database, accounts and attributes, maps the reporter's token (`SUB`/`ISS`) to the `reporter` account, and seeds mock `requests_history`. Rucio validates tokens via `[oidc]` in `rucio.cfg` and `idpsecrets.json`. *Steps 3 and 6.* |
| `keycloak` | Client-credentials tokens (`realm.json`); 23.0.1 with a fixed issuer (`KC_HOSTNAME=keycloak`), as in dep-dlm-testbed. Clients for ARGO (stand-in) and for Rucio, with `aud:rucio` and `pep:rucio` from the testbed realm. |
| `argo-stub` | WireMock with ARGO's metric listing and POST, from the devel OpenAPI spec. *Step 4.* |
| `toxiproxy` | Proxies in front of Rucio, Keycloak and the ARGO stub; tests add latency, resets and timeouts through its API. *Step 7.* |

Integration tests start `docker/docker-compose.yml` through testcontainers
(`DockerCompose`), as in authz-service, with a fixed seed day; set
`REPORTER_TEST_{RUCIO,KEYCLOAK,ARGO}_URL` to reuse a stack started with
`make up`. `make run` runs the job against that stack with
`docker/local.env` (dry-run by default), `make run-image` the same with the
container image. Full runs with real transfers, and real IdPs (EGI Dev,
LS AAI), belong in dep-dlm-testbed.

## Touch points

| File / component | Change |
| --- | --- |
| `src/usage_reporter/` | New package as above |
| `tests/` | Unit and integration suites |
| `docker/` | Compose stack, realm, Rucio OIDC config, ARGO stubs, Rucio seed |
| `Dockerfile`, `.dockerignore` | Slim, non-root image running `usage-reporter` |
| `Makefile`, `pyproject.toml`, `uv.lock` | uv sync, lint, typecheck, audit, test, up/down, run, image |
| `.github/workflows/ci.yml` | Lint, typecheck, dependency audit, unit, integration and failure-mode tests, combined coverage (summary and gate), image build and scan, chart lint; reusable via `workflow_call` |
| `.github/workflows/release.yml` | On `v*` tags: CI, image scan, multi-arch image to GHCR, GitHub Release with wheel and sdist |

## Fallback / safety behavior

- **Missing or invalid config:** exit `1` before any call.
- **Dry-run default:** `REPORTER_DRY_RUN=true` writes records to stdout only.
- **Unmapped account:** excluded, logged with its bytes, exit `2`.
- **Day already in ARGO:** leave it, log; no PATCH in normal operation, so
  credit balances never change after the fact.
- **More than one ARGO match for a day and group:** don't write, log, exit `3`.
- **Dependency down:** abort with exit `4`; re-run for the missed day (the
  lookup prevents duplicates).
- **Timestamps:** Rucio times without a timezone are treated as UTC.

## Testing

Test-first. Each case is written before the code that passes it.

- **Unit (core):**
  - Time: 23:59:59.999 versus 00:00:00 the next day, naive timestamps as UTC,
    yesterday only by default.
  - Data: null `transferred_at` or `bytes`, duplicate request IDs across pages,
    empty history, large byte values.
  - Mapping: one attribute missing, `project_id` not configured, several
    accounts summing into one group, one account across several days.
- **Unit (adapters, with `httpx.MockTransport`):** paging (final page exactly
  at the limit), skip when found, POST when not, multiple matches, POST
  timeout followed by a new lookup, 401 refresh, 429 `Retry-After`, retry
  exhaustion and abort.
- **Integration:** full run against the compose stack (seeded Rucio, Keycloak,
  ARGO stub), asserting the exact requests the stub received.
- **Failure modes** (`tests/integration/test_failure_modes.py`, marker
  `failure_modes`, own `make test-failure-modes` and CI job): the CLI through
  toxiproxy. Latency below the timeout: tolerated. Rucio, Keycloak or ARGO
  unreachable: exit `4` after the retries. Latency beyond the timeout: exit
  `4` (`ReadTimeout`). What a TCP proxy can't target (a lost POST response,
  503 then 201) is unit-tested with `httpx.MockTransport`.
- **CI:** ruff (incl. `S`), mypy (strict), import-linter, pip-audit, unit and
  integration tests, image build and scan on every pull request.

## Sequencing

Development doesn't wait for ARGO. Milestone: the pipeline validated with mock
data for `RI-SCALE_ENES` against ARGO devel by 10 December 2026 (TCB
Technical Workshop).

- [x] **1.** Skeleton: `pyproject.toml` and `uv.lock` (uv), Makefile, CI,
  import-linter contracts.
- [x] **2.** Core, test-first: `window`, `aggregate`, mapping rules.
- [x] **3.** Compose stack with seeded (mock) Rucio history, and the Rucio
  adapter.
- [x] **4.** Token adapter (generic client credentials, cached until expiry,
  refreshed on 401) and ARGO adapter against the stub; `main` wiring and
  dry-run.
- [ ] **5.** **10 December:** full run on mock data for `RI-SCALE_ENES`
  against ARGO devel, from a manually triggered CI job. Blocked on a
  client-credentials client that ARGO devel trusts: it accepts EOSC Core
  proxy tokens and rejects the Check-in dev service account (401).
- [x] **6.** Rucio on OIDC tokens, in line with DEP DLM's token-only objective
  (as in dep-dlm-testbed and dep-dlm-deployment): the step 4 token adapter
  authenticates the reporter's client; the local Rucio trusts the compose
  Keycloak, and the client is mapped to the `reporter` account by
  `SUB`/`ISS`. Userpass is removed.
- **7.** Resilience:
  - [x] `RetryTransport` (retries, backoff, `Retry-After`; token endpoints
    repeatable) and the per-run failure budget, unit-tested.
  - [x] Toxiproxy failure-mode tests.
  - [ ] Dry-run against the RI-SCALE Rucio instance at CERN (read-only): check
    totals against a manual query, and how late Rucio archives transfers
    after midnight.
- [ ] **8.** Testbed CronJob (dep-dlm-testbed) against ARGO devel; rehearse a
  backfill.
- [ ] **9.** Production CronJob (dep-dlm-deployment): a few days in dry-run,
  then live, then backfill from the agreed start date.

In parallel, outside this repository: a client-credentials client trusted by
ARGO devel and ENES's project and installation IDs (GRNET), the
`group_id` and data-ownership escalation, the Rucio account attribute
convention, and the time-filter question to Rucio developers.

## Open questions

- **Late-archived transfers:** GRNET accepts the rare miss (23/11). Add the
  previous day's difference (Rucio minus ARGO) to the new day's value only if
  step 7's measurement shows it matters; never patch.
- **`group_id` and data ownership:** GRNET considers `group_id` not readily
  applicable until fair sharing and data ownership (per DEP or per use case)
  are clarified. If use cases drop out, records carry the project only and the
  `group_id` attribute becomes optional; the core changes little.
- **Installations:** does `CERN-Rucio` (`6afaff4e947efcc6dea636e2`) serve all
  four projects, or will each project get its own? `REPORTER_PROJECTS` handles
  either.
- **Rucio token claims on DEP Rucio:** locally `rucio` in `aud` and
  `pep:rucio` in `scope` suffice. Open for the DEP instances: their expected
  audience and scope, whether EGI needs `resource=` instead of `audience=`,
  and whether OPA grants the reporter read access to request history (admin
  today).
- **Multi-hop transfers:** exclude intermediate hops, and how to recognise them
  in history?
