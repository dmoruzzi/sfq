# CI Integration Guide

sfq automatically attaches traceable metadata to API requests when running in CI environments. This enables request tracking through Salesforce `ApiEvent` and `LoginEvent` logs.

## Overview

When sfq detects a CI environment, it automatically adds `x-sfdc-addinfo-` headers to all HTTP requests. These appear in Salesforce Event Log Files under the `AdditionalInfo` field.

## Supported CI Providers

| Provider | Detection Variable |
|----------|-------------------|
| GitHub Actions | `GITHUB_ACTIONS=true` |
| GitLab CI | `GITLAB_CI=true` |
| CircleCI | `CIRCLECI=true` |

## Automatic Headers

### GitHub Actions

| Environment Variable | Header |
|---------------------|--------|
| `GITHUB_RUN_ID` | `x-sfdc-addinfo-run_id` |
| `GITHUB_REPOSITORY` | `x-sfdc-addinfo-repository` |
| `GITHUB_WORKFLOW` | `x-sfdc-addinfo-workflow` |
| `GITHUB_REF` | `x-sfdc-addinfo-ref` |
| `RUNNER_OS` | `x-sfdc-addinfo-runner_os` |

### GitLab CI

| Environment Variable | Header |
|---------------------|--------|
| `CI_PIPELINE_ID` | `x-sfdc-addinfo-pipeline_id` |
| `CI_PROJECT_PATH` | `x-sfdc-addinfo-project_path` |
| `CI_JOB_NAME` | `x-sfdc-addinfo-job_name` |
| `CI_COMMIT_REF_NAME` | `x-sfdc-addinfo-commit_ref_name` |
| `CI_RUNNER_ID` | `x-sfdc-addinfo-runner_id` |

### CircleCI

| Environment Variable | Header |
|---------------------|--------|
| `CIRCLE_WORKFLOW_ID` | `x-sfdc-addinfo-workflow_id` |
| `CIRCLE_PROJECT_REPONAME` | `x-sfdc-addinfo-project_reponame` |
| `CIRCLE_BRANCH` | `x-sfdc-addinfo-branch` |
| `CIRCLE_BUILD_NUM` | `x-sfdc-addinfo-build_num` |

## PII Headers

PII headers are **not included by default**. Enable with:

```bash
export SFQ_ATTACH_CI_PII=true
```

### GitHub Actions PII

| Variable | Header |
|----------|--------|
| `GITHUB_ACTOR` | `x-sfdc-addinfo-pii-actor` |
| `GITHUB_ACTOR_ID` | `x-sfdc-addinfo-pii-actor_id` |
| `GITHUB_TRIGGERING_ACTOR` | `x-sfdc-addinfo-pii-triggering_actor` |

### GitLab CI PII

| Variable | Header |
|----------|--------|
| `GITLAB_USER_LOGIN` | `x-sfdc-addinfo-pii-user_login` |
| `GITLAB_USER_NAME` | `x-sfdc-addinfo-pii-user_name` |
| `GITLAB_USER_EMAIL` | `x-sfdc-addinfo-pii-user_email` |
| `GITLAB_USER_ID` | `x-sfdc-addinfo-pii-user_id` |

### CircleCI PII

| Variable | Header |
|----------|--------|
| `CIRCLE_USERNAME` | `x-sfdc-addinfo-pii-username` |

## Custom Headers

Add your own metadata headers using `SFQ_HEADERS`:

```bash
export SFQ_HEADERS="deployment_id:prod-123|team:backend|version:1.0.0"
```

This creates:
```
x-sfdc-addinfo-deployment_id: prod-123
x-sfdc-addinfo-team: backend
x-sfdc-addinfo-version: 1.0.0
```

### Python Example

```python
import os
from sfq import SFAuth

os.environ['SFQ_HEADERS'] = "deployment_id:deploy-123|environment:production"

sf = SFAuth(
    instance_url="https://your-org.my.salesforce.com",
    client_id="PlatformCLI",
    client_secret="",
    refresh_token="your-refresh-token"
)

# All requests include custom headers
result = sf.query("SELECT Id FROM Account LIMIT 1")
```

## Configuration Options

| Variable | Values | Default |
|----------|--------|---------|
| `SFQ_ATTACH_CI` | `true`, `1`, `yes`, `y` | `true` |
| `SFQ_ATTACH_CI_PII` | `true`, `1`, `yes`, `y` | `false` |
| `SFQ_HEADERS` | `key1:value1\|key2:value2` | None |

## Viewing in Salesforce

Headers appear in:
- **ApiEvent** logs: `AdditionalInfo` field
- **LoginEvent** logs: `AdditionalInfo` field


Query example:
```sql
SELECT LogFile, EventType, CreatedDate 
FROM EventLogFile 
WHERE EventType = 'ApiEvent' 
ORDER BY CreatedDate DESC 
LIMIT 1
```

## Disabling CI Headers

```bash
export SFQ_ATTACH_CI=false
```

## Provisioning an Org for the E2E Suite

The end-to-end tests expect an org with more than credentials: Chatter data,
a platform event, real-time `ApiEvent` storage, and a static resource. Rather
than recreating these by hand, run the provisioning script once against the
target org:

```bash
export SF_INSTANCE_URL="https://your-org.my.salesforce.com"
export SF_CLIENT_ID="PlatformCLI"
export SF_CLIENT_SECRET=""
export SF_REFRESH_TOKEN="your-refresh-token"

python tests/setup_org.py
```

The script is idempotent: it inspects the org and only creates what is missing.
It provisions:

- Chatter feed data: at least one `FeedItem` and enough `FeedComment` rows for
  the pagination tests (2400 by default).
- A `sfq__e` platform event with a `text__c` field.
- Real-time `ApiEvent` and `ApiEventStream` storage via `Settings:RealTimeEvent`.
- A plain-text `StaticResource` for the static resource tests.

It finishes with a verification pass and prints `[ok]`, `[..]`/`[info]`, or
`[warn]` for each prerequisite.

### Verify without changing anything

```bash
python tests/setup_org.py --check
```

This reports the current state without modifying the org. Add `--strict` to
exit non-zero when a prerequisite is missing, which makes it suitable as a CI
pre-flight step:

### Options

| Flag | Purpose |
|------|---------|
| `--check` | Verify the org without changing anything |
| `--feed-comments N` | Target number of `FeedComment` rows (default `2400`) |
| `--api-event-wait N` | Seconds to wait for `ApiEvent` data after an API call (default `60`) |
| `--skip-chatter` | Do not enable Chatter or seed feed data |
| `--skip-platform-event` | Do not create `sfq__e` |
| `--skip-event-monitoring` | Do not enable `ApiEvent`/`ApiEventStream` |
| `--skip-static-resource` | Do not create the sample `StaticResource` |
| `--strict` | Exit non-zero when warnings are reported |

Enabling `ApiEvent`/`ApiEventStream` requires the Salesforce Shield or Event
Monitoring add-on. Without it, the script reports the gap as a warning and
leaves the org unchanged; the `test_http_*_headers_e2e` tests will be skipped
or fail until the add-on is available.
