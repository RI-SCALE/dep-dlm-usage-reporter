# dep-dlm-usage-reporter

Daily job that reports DEP DLM data-transfer usage from Rucio to ARGO Accounting,
per DEP project and use case (RI-SCALE). Design: [Design-001](docs/design-doc-001-usage-reporter-implementation.md).

Developed within RI-SCALE WP2 (DEP data lifecycle management).

## How it works

Every night shortly after midnight UTC (chart default 00:15) the job reports
yesterday's usage once, per project and use case (`group_id`). Groups listed
in a project's `groups` get a record every day, 0 if nothing was transferred.
Days already in ARGO are never patched, so credit balances don't change after
the fact.

```mermaid
sequenceDiagram
    autonumber
    participant C as CronJob (01:00 UTC)
    participant R as Rucio
    participant A as ARGO

    C->>R: finished transfers (DONE) for yesterday
    C->>R: account attributes (once per account)
    Note over C: sum bytes per project and group_id
    Note over C: configured groups without transfers: 0
    alt account without project_id/group_id
        Note over C: excluded and logged (exit 2)
    end

    loop each (day, project, group_id)
        C->>A: GET installation metrics for that day
        alt not reported yet
            C->>A: POST metric
            opt POST times out
                C->>A: look up again, POST only if missing
            end
        else already reported
            Note over C: leave as is, log (no PATCH)
        else several matches
            Note over C: write nothing (exit 3)
        end
    end

    opt Rucio or ARGO unusable (5xx, 401/403, token endpoint fails, N records in a row rejected)
        Note over C: abort (exit 4), re-run that day with REPORTER_DAY
    end
```

A transfer counts once, in full, on the day it finished (`transferred_at`);
failed transfers are not counted. Behaviour and decisions:
[Design-009](https://github.com/RI-SCALE/dep-dlm-testbed/blob/main/docs/design/design-doc-009-dep-dlm-transfer-usage-reporter-for-argo-accounting.md)
and [ADR-010](https://github.com/RI-SCALE/dep-dlm-testbed/blob/main/docs/adrs/adr-010-report-transfer-usage-to-argo.md).

Rucio is read with an OIDC client-credentials token in `X-Rucio-Auth-Token`.
Rucio validates it (issuer, audience, scope) and maps its `SUB=…, ISS=…` to
the reporter's account; the policy grants that token read-only access to
transfer history. A rejected token is fetched again once.

Every HTTP call (Rucio, ARGO, token endpoints) retries transient failures with
exponential backoff and jitter, honouring `Retry-After`: connection failures,
429 and 503 for every request; read timeouts, 502 and 504 for reads only, so
an ARGO POST that may have landed is looked up again instead of resent. After
the last attempt the call fails as above.

## Configuration

Environment variables, validated at startup (exit 1 if incomplete).

| Variable | Default | Purpose |
| --- | --- | --- |
| `REPORTER_RUCIO_HOST` | required | rucio-server base URL |
| `REPORTER_RUCIO_TOKEN_URL` | required | IdP token endpoint for the Rucio token |
| `REPORTER_RUCIO_CLIENT_ID` | required | Client-credentials client |
| `REPORTER_RUCIO_CLIENT_SECRET` | required | Its secret |
| `REPORTER_RUCIO_SCOPE` | none | Scopes to request; must cover Rucio's expected scope |
| `REPORTER_RUCIO_RESOURCE` | none | Resource indicator (RFC 8707); sets the token's `aud`. Needed where the IdP issues no audience otherwise (EGI Check-in) |
| `REPORTER_ARGO_ENDPOINT` | `https://api.devel.acc.argo.grnet.gr` | ARGO Accounting API |
| `REPORTER_ARGO_METRIC_DEFINITION_ID` | required | Metric definition the values are reported under |
| `REPORTER_ARGO_TOKEN_URL` | required | IdP token endpoint for ARGO tokens |
| `REPORTER_ARGO_SCOPE` | none | Scopes for ARGO tokens |
| `REPORTER_PROJECTS` | required | JSON, per project: `installation_id`, `client_id`, `client_secret_env`; optional `groups` (group_ids reported daily, 0 when idle) |
| `REPORTER_LOOKBACK_DAYS` | `0` | Earlier days to report besides yesterday |
| `REPORTER_DAY` | none | Report exactly this day (`YYYY-MM-DD`), for re-runs and backfills |
| `REPORTER_DRY_RUN` | `true` | Print the metrics as JSON lines instead of sending them |
| `REPORTER_TIMEOUT_SECONDS` | `10` | HTTP timeout (s) |
| `REPORTER_RETRY_ATTEMPTS` | `4` | Attempts per HTTP call, the first included |
| `REPORTER_RETRY_MAX_WAIT_SECONDS` | `30` | Longest wait between attempts (backoff and `Retry-After`) |
| `REPORTER_MAX_CONSECUTIVE_FAILURES` | `5` | Records rejected in a row before the run aborts (exit 4) |

Each project's ARGO client secret is read from the variable its
`client_secret_env` names, for example:

```bash
REPORTER_PROJECTS='{"RI-SCALE_ENES": {"installation_id": "…", "client_id": "…", "client_secret_env": "REPORTER_ENES_CLIENT_SECRET", "groups": ["suc1"]}}'
REPORTER_ENES_CLIENT_SECRET=…
```

Exit codes: `0` ok, `1` configuration error, `2` unmapped accounts,
`3` some records failed, `4` aborted (a dependency is unusable).

## Development

Needs [uv](https://docs.astral.sh/uv/) (Python 3.12) and, for integration tests, Docker.

```bash
make sync hooks        # once: .venv from uv.lock (Python 3.12), git pre-commit hook
make check             # ruff, format, import contracts, mypy (strict), hadolint
make test-unit         # unit tests
make test-integration  # integration tests
make image scan        # build usage-reporter:dev, scan it with Trivy
make help              # all targets
```

See [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md) for layout, rules and style.

## Releasing

Bump the version in `pyproject.toml` and the chart, commit, push a `vX.Y.Z`
tag; `release.yml` runs CI first (including the image scan), checks that all
three versions match, pushes the image and the Helm chart to GHCR and creates
the GitHub Release (wheel, sdist, chart, image SBOM). Every artifact carries
a build-provenance attestation (from v0.3.0 on); the image also carries a
signed SPDX SBOM (from v0.4.0 on).

```bash
uv version X.Y.Z
sed -i -E 's/^version: .*/version: X.Y.Z/; s/^appVersion: .*/appVersion: "X.Y.Z"/' \
  charts/dep-dlm-usage-reporter/Chart.yaml
git commit -am "chore(release): X.Y.Z"
git tag -a vX.Y.Z -m "vX.Y.Z" && git push origin main vX.Y.Z
```

Image: `ghcr.io/ri-scale/dep-dlm-usage-reporter:X.Y.Z`.
Chart: `helm install usage-reporter oci://ghcr.io/ri-scale/charts/dep-dlm-usage-reporter --version X.Y.Z`.

Verify (needs gh auth login or GH_TOKEN):

```bash
gh release download vX.Y.Z --repo RI-SCALE/dep-dlm-usage-reporter --pattern '*.whl'
gh attestation verify usage_reporter-X.Y.Z-py3-none-any.whl --repo RI-SCALE/dep-dlm-usage-reporter
gh attestation verify oci://ghcr.io/ri-scale/dep-dlm-usage-reporter:X.Y.Z --repo RI-SCALE/dep-dlm-usage-reporter
gh attestation verify oci://ghcr.io/ri-scale/charts/dep-dlm-usage-reporter:X.Y.Z --repo RI-SCALE/dep-dlm-usage-reporter
# image SBOM
gh attestation verify oci://ghcr.io/ri-scale/dep-dlm-usage-reporter:X.Y.Z --repo RI-SCALE/dep-dlm-usage-reporter \
  --predicate-type https://spdx.dev/Document/v2.3
```
