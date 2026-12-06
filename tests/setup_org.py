#!/usr/bin/env python3
"""
Provision a Salesforce org for the sfq end-to-end test suite.

The E2E tests assume an org that has:

* Chatter enabled, with at least one ``FeedItem`` and enough ``FeedComment``
  rows for the pagination tests.
* A ``sfq__e`` platform event with a ``text__c`` field.
* Real-time Event Monitoring enabled for ``ApiEvent`` and ``ApiEventStream``
  (via ``Settings:RealTimeEvent``) so the ``ApiEvent`` queries used by the
  CI-header tests return data.
* A plain-text ``StaticResource`` for the static resource tests.

Enabling ``ApiEvent``/``ApiEventStream`` requires the Salesforce Shield or
Event Monitoring add-on; without it the script reports the gap instead of
failing.

This script is idempotent: it checks each item and only creates what is
missing. Run it once after pointing the ``SF_*`` environment variables at a
new org, then run pytest as usual.

Examples
--------
    # Use the same environment variables as the test suite
    python tests/setup_org.py

    # Verify an org without changing anything
    python tests/setup_org.py --check

    # Lighter seed for orgs with strict data limits
    python tests/setup_org.py --feed-comments 300

Environment variables
---------------------
``SF_INSTANCE_URL``, ``SF_CLIENT_ID``, and ``SF_REFRESH_TOKEN`` are required.
``SF_CLIENT_SECRET`` is optional; refresh tokens issued by the Salesforce CLI
(``PlatformCLI`` client) usually have no secret.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, List, Optional

# Allow running from a checkout without installing the package.
_SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

METADATA_NS = "http://soap.sforce.com/2006/04/metadata"
ET.register_namespace("", METADATA_NS)

PLATFORM_EVENT = "sfq__e"
PLATFORM_EVENT_FIELD = "text__c"
REAL_TIME_EVENTS = ("ApiEvent", "ApiEventStream")
SEED_ACCOUNT_NAME = "sfq E2E Seed Account"
SEED_FEED_ITEM_BODY = "sfq E2E seed feed post"
STATIC_RESOURCE_NAME = "sfq_e2e_sample"
STATIC_RESOURCE_CONTENT = "sfq E2E sample static resource\n"

# The pagination tests need at least 2200 FeedComment rows.
DEFAULT_FEED_COMMENTS = 2400
FEED_COMMENT_BATCH_SIZE = 200
FEED_COMMENT_MAX_ATTEMPTS = 40
DEPLOY_TIMEOUT_SECONDS = 600.0


class SetupError(RuntimeError):
    """Raised when an org cannot be provisioned or verified."""


@dataclass
class DeployResult:
    """Subset of the Metadata API ``checkDeployStatus`` response."""

    done: bool
    status: str
    success: bool
    problems: List[str]


class Reporter:
    """Small console reporter that keeps failure and warning counts."""

    def __init__(self) -> None:
        self.failures = 0
        self.warnings = 0

    def step(self, message: str) -> None:
        print(f"\n== {message}")

    def ok(self, message: str) -> None:
        print(f"  [ok]   {message}")

    def info(self, message: str) -> None:
        print(f"  [..]   {message}")

    def warn(self, message: str) -> None:
        self.warnings += 1
        print(f"  [warn] {message}")

    def fail(self, message: str) -> None:
        self.failures += 1
        print(f"  [fail] {message}")


# ---------------------------------------------------------------------------
# XML / Metadata API helpers
# ---------------------------------------------------------------------------


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _q(name: str) -> str:
    return f"{{{METADATA_NS}}}{name}"


def _iter_named(element: ET.Element, name: str) -> Iterable[ET.Element]:
    for child in element.iter():
        if _local_name(child.tag) == name:
            yield child


def _first_text(element: ET.Element, name: str) -> Optional[str]:
    for child in _iter_named(element, name):
        if child.text:
            return child.text
    return None


def _xml_document(root: ET.Element) -> str:
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(
        root, encoding="unicode"
    )


def _package_xml(members: dict[str, List[str]], version: str) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<Package xmlns="{METADATA_NS}">',
    ]
    for metadata_type, names in members.items():
        lines.append("    <types>")
        for name in names:
            lines.append(f"        <members>{name}</members>")
        lines.append(f"        <name>{metadata_type}</name>")
        lines.append("    </types>")
    lines.append(f"    <version>{version}</version>")
    lines.append("</Package>")
    return "\n".join(lines)


def _build_zip(files: dict[str, str | bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _soap_envelope(access_token: str, body: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
        f'xmlns:met="{METADATA_NS}">'
        "<soapenv:Header><met:SessionHeader>"
        f"<met:sessionId>{access_token}</met:sessionId>"
        "</met:SessionHeader></soapenv:Header>"
        f"<soapenv:Body>{body}</soapenv:Body>"
        "</soapenv:Envelope>"
    )


def _parse_deploy_status(xml_string: str) -> DeployResult:
    root = ET.fromstring(xml_string)
    done = (_first_text(root, "done") or "false").lower() == "true"
    status = _first_text(root, "status") or ""
    success = (_first_text(root, "success") or "false").lower() == "true"

    problems: List[str] = []
    for failures in _iter_named(root, "componentFailures"):
        details = {
            _local_name(child.tag): (child.text or "") for child in failures
        }
        problem = details.get("problem")
        if not problem:
            continue
        name = details.get("fullName") or details.get("fileName") or "?"
        component_type = details.get("componentType") or "component"
        problems.append(f"{component_type} {name}: {problem}")

    return DeployResult(
        done=done, status=status, success=success, problems=problems
    )


def _deploy(
    sf: Any,
    files: dict[str, str | bytes],
    members: dict[str, List[str]],
    *,
    label: str = "metadata",
    poll_interval: float = 2.0,
    timeout: float = DEPLOY_TIMEOUT_SECONDS,
) -> DeployResult:
    """Deploy a Metadata API zip and wait for it to finish."""

    sf._refresh_token_if_needed()
    version = str(sf.api_version).lstrip("v")
    endpoint = f"/services/Soap/m/{version}"

    archive = {"package.xml": _package_xml(members, version), **files}
    zip_b64 = base64.b64encode(_build_zip(archive)).decode("ascii")

    deploy_body = (
        "<met:deploy>"
        f"<met:ZipFile>{zip_b64}</met:ZipFile>"
        "<met:DeployOptions>"
        "<met:allowMissingFiles>false</met:allowMissingFiles>"
        "<met:autoUpdatePackage>false</met:autoUpdatePackage>"
        "<met:checkOnly>false</met:checkOnly>"
        "<met:ignoreWarnings>false</met:ignoreWarnings>"
        "<met:performRetrieve>false</met:performRetrieve>"
        "<met:purgeOnDelete>false</met:purgeOnDelete>"
        "<met:rollbackOnError>true</met:rollbackOnError>"
        "<met:singlePackage>true</met:singlePackage>"
        "<met:testLevel>NoTestRun</met:testLevel>"
        "</met:DeployOptions>"
        "</met:deploy>"
    )

    headers = sf._http_client.get_common_headers()
    headers["Content-Type"] = "text/xml; charset=UTF-8"
    headers["SOAPAction"] = "deploy"

    status, data = sf._http_client.send_request(
        method="POST",
        endpoint=endpoint,
        headers=headers,
        body=_soap_envelope(sf.access_token, deploy_body),
    )
    if status != 200 or not data:
        raise SetupError(f"{label} deploy request failed: HTTP {status} {data!r}")

    root = ET.fromstring(data)
    async_id = _first_text(root, "id")
    if not async_id:
        raise SetupError(f"{label} deploy returned no async id: {data[:512]}")

    deadline = time.time() + timeout
    while time.time() < deadline:
        poll_body = (
            "<met:checkDeployStatus>"
            f"<met:asyncProcessId>{async_id}</met:asyncProcessId>"
            "<met:includeDetails>true</met:includeDetails>"
            "</met:checkDeployStatus>"
        )
        headers["SOAPAction"] = "checkDeployStatus"
        status, data = sf._http_client.send_request(
            method="POST",
            endpoint=endpoint,
            headers=headers,
            body=_soap_envelope(sf.access_token, poll_body),
        )
        if status != 200 or not data:
            raise SetupError(
                f"{label} deploy status failed: HTTP {status} {data!r}"
            )

        result = _parse_deploy_status(data)
        if result.done:
            if result.status not in ("Succeeded", "SucceededPartial") or not result.success:
                detail = "; ".join(result.problems) or "no component details"
                raise SetupError(
                    f"{label} deploy finished with status={result.status!r}: {detail}"
                )
            return result

        time.sleep(poll_interval)

    raise SetupError(f"{label} deploy timed out after {timeout:.0f}s")


def _read_settings(sf: Any, member: str) -> ET.Element:
    files = sf.mdapi_retrieve({"Settings": [member]})
    path = f"unpackaged/settings/{member}.settings"
    xml = files.get(path)
    if not xml:
        raise SetupError(f"Settings retrieve did not return {path}")
    return ET.fromstring(xml)


def _update_settings(
    sf: Any,
    member: str,
    changes: dict[str, str],
    *,
    label: str,
) -> bool:
    """Merge fields into a Settings component and deploy it if anything changed."""

    root = _read_settings(sf, member)
    changed = False

    for field, value in changes.items():
        node = next(_iter_named(root, field), None)
        if node is None:
            node = ET.SubElement(root, _q(field))
        if (node.text or "") != value:
            node.text = value
            changed = True

    if not changed:
        return False

    _deploy(
        sf,
        {f"settings/{member}.settings": _xml_document(root)},
        {"Settings": [member]},
        label=label,
    )
    return True


# ---------------------------------------------------------------------------
# REST / query helpers
# ---------------------------------------------------------------------------


def _object_exists(sf: Any, name: str) -> bool:
    status, _ = sf._http_client.send_authenticated_request(
        method="GET",
        endpoint=f"/services/data/{sf.api_version}/sobjects/{name}/describe",
    )
    return status == 200


def _object_fields(sf: Any, name: str) -> List[str]:
    status, data = sf._http_client.send_authenticated_request(
        method="GET",
        endpoint=f"/services/data/{sf.api_version}/sobjects/{name}/describe",
    )
    if status != 200 or not data:
        return []
    return [field.get("name", "") for field in json.loads(data).get("fields", [])]


def _wait_for_object(sf: Any, name: str, *, timeout: float = 120.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _object_exists(sf, name):
            return
        time.sleep(2.0)
    raise SetupError(f"{name} did not become available within {timeout:.0f}s")


def _rest_create(sf: Any, sobject: str, payload: dict[str, Any]) -> str:
    status, data = sf._http_client.send_authenticated_request(
        method="POST",
        endpoint=f"/services/data/{sf.api_version}/sobjects/{sobject}",
        body=json.dumps(payload),
    )
    if status != 201 or not data:
        raise SetupError(f"Could not create {sobject}: HTTP {status} {data!r}")

    result = json.loads(data)
    if not result.get("success") or not result.get("id"):
        raise SetupError(f"Could not create {sobject}: {result}")
    return result["id"]


def _count(sf: Any, sobject: str) -> int:
    result = sf.query(f"SELECT COUNT() FROM {sobject}")
    if result is None:
        raise SetupError(f"Could not count {sobject}")
    return int(result.get("totalSize") or 0)


def _is_true(value: Any) -> bool:
    return value is True or str(value).lower() == "true"


# ---------------------------------------------------------------------------
# Provisioning steps
# ---------------------------------------------------------------------------


def _find_seed_account(sf: Any) -> str:
    result = sf.query(
        f"SELECT Id FROM Account WHERE Name = '{SEED_ACCOUNT_NAME}' LIMIT 1"
    )
    if result and result.get("records"):
        return result["records"][0]["Id"]

    # Reuse any existing account before creating one.
    result = sf.query("SELECT Id FROM Account LIMIT 1")
    if result and result.get("records"):
        return result["records"][0]["Id"]

    return _rest_create(sf, "Account", {"Name": SEED_ACCOUNT_NAME})


def _ensure_feed_data(sf: Any, reporter: Reporter, target_comments: int) -> None:
    if not _object_exists(sf, "FeedItem"):
        reporter.info("Chatter is disabled; enabling ChatterSettings.enableChatter")
        _update_settings(
            sf,
            "Chatter",
            {"enableChatter": "true"},
            label="Chatter settings",
        )
        _wait_for_object(sf, "FeedItem", timeout=180.0)

    result = sf.query("SELECT Id FROM FeedItem LIMIT 1")
    if result and result.get("records"):
        feed_item_id = result["records"][0]["Id"]
        reporter.ok(f"FeedItem already available ({feed_item_id})")
    else:
        account_id = _find_seed_account(sf)
        feed_item_id = _rest_create(
            sf,
            "FeedItem",
            {"ParentId": account_id, "Body": SEED_FEED_ITEM_BODY},
        )
        reporter.ok(f"Created seed FeedItem ({feed_item_id})")

    current = _count(sf, "FeedComment")
    reporter.info(f"FeedComment count: {current}; target: {target_comments}")
    if current >= target_comments:
        reporter.ok("FeedComment data already present")
        return

    reporter.info(
        f"Creating {target_comments - current} FeedComment records "
        "(serialized; this can take a minute)"
    )

    # FeedComment inserts against a single parent contend on the feed row, so
    # concurrent batches are silently dropped by Salesforce. Create one batch
    # at a time and top up until the target is reached.
    created = 0
    attempts = 0
    while True:
        current = _count(sf, "FeedComment")
        if current >= target_comments:
            break

        attempts += 1
        if attempts > FEED_COMMENT_MAX_ATTEMPTS:
            break

        chunk_size = min(FEED_COMMENT_BATCH_SIZE, target_comments - current)
        records = [
            {
                "FeedItemId": feed_item_id,
                "CommentBody": f"sfq E2E seed comment {uuid.uuid4()}",
            }
            for _ in range(chunk_size)
        ]
        results = sf._create(
            "FeedComment",
            records,
            batch_size=chunk_size,
            max_workers=1,
        )
        if isinstance(results, dict):
            results = [results]
        successes = sum(
            1 for record in (results or []) if _is_true(record.get("success"))
        )
        created += successes
        if successes == 0:
            reporter.warn(
                "FeedComment creation stopped making progress; the org may "
                "have a per-user or per-day Chatter limit"
            )
            break

    after = _count(sf, "FeedComment")
    reporter.info(f"Created {created} rows; FeedComment count is now {after}")
    if after < target_comments:
        reporter.warn(
            f"Only {after} FeedComment rows are available; pagination tests may skip"
        )
    else:
        reporter.ok("FeedComment data ready")


def _platform_event_xml() -> str:
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<CustomObject xmlns="{METADATA_NS}">
    <deploymentStatus>Deployed</deploymentStatus>
    <eventType>HighVolume</eventType>
    <label>SFQ Event</label>
    <pluralLabel>SFQ Events</pluralLabel>
    <publishBehavior>PublishAfterCommit</publishBehavior>
    <fields>
        <fullName>{PLATFORM_EVENT_FIELD}</fullName>
        <label>Text</label>
        <type>Text</type>
        <length>255</length>
        <externalId>false</externalId>
    </fields>
</CustomObject>
'''


def _ensure_platform_event(sf: Any, reporter: Reporter) -> None:
    if _object_exists(sf, PLATFORM_EVENT):
        reporter.ok(f"{PLATFORM_EVENT} already exists")
    else:
        reporter.info(f"Deploying {PLATFORM_EVENT} platform event")
        _deploy(
            sf,
            {f"objects/{PLATFORM_EVENT}.object": _platform_event_xml()},
            {"CustomObject": [PLATFORM_EVENT]},
            label=f"{PLATFORM_EVENT} object",
        )
        _wait_for_object(sf, PLATFORM_EVENT, timeout=120.0)
        reporter.ok(f"Created {PLATFORM_EVENT}")

    fields = {field.lower() for field in _object_fields(sf, PLATFORM_EVENT)}
    if PLATFORM_EVENT_FIELD.lower() not in fields:
        reporter.warn(
            f"{PLATFORM_EVENT} exists but has no {PLATFORM_EVENT_FIELD} field; "
            "add it before running the platform event tests"
        )
    else:
        reporter.ok(f"{PLATFORM_EVENT}.{PLATFORM_EVENT_FIELD} is available")


def _read_real_time_events(sf: Any) -> ET.Element:
    files = sf.mdapi_retrieve({"Settings": ["RealTimeEvent"]})
    xml = files.get("unpackaged/settings/RealTimeEvent.settings")
    if not xml:
        raise SetupError(
            "RealTimeEvent settings were not returned by the org"
        )
    return ET.fromstring(xml)


def _real_time_event_states(sf: Any) -> dict[str, bool]:
    root = _read_real_time_events(sf)
    states: dict[str, bool] = {}
    for event in _iter_named(root, "realTimeEvents"):
        name = _first_text(event, "entityName")
        if name in REAL_TIME_EVENTS:
            states[name] = (
                (_first_text(event, "isEnabled") or "false").lower() == "true"
            )
    return states


def _report_real_time_events(sf: Any, reporter: Reporter) -> None:
    try:
        states = _real_time_event_states(sf)
    except SetupError as exc:
        reporter.warn(f"Could not read RealTimeEvent settings: {exc}")
        return

    for name in REAL_TIME_EVENTS:
        if states.get(name):
            reporter.ok(f"{name} is enabled")
        else:
            reporter.warn(f"{name} is not enabled")


def _check_api_event(sf: Any, reporter: Reporter, wait_seconds: float) -> None:
    result = sf.query("SELECT Id FROM ApiEvent LIMIT 1")
    if result is None:
        reporter.warn(
            "ApiEvent is not queryable in this org, so the "
            "test_http_*_headers_e2e tests will fail."
        )
        return

    if int(result.get("totalSize") or 0) > 0:
        reporter.ok("ApiEvent has data")
        return

    reporter.info("Generating an API event and waiting for it to be stored")
    since = (datetime.now(timezone.utc) - timedelta(seconds=5)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    sf.query("SELECT Id FROM Account LIMIT 1")

    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        result = sf.query(
            f"SELECT Id FROM ApiEvent WHERE EventDate >= {since} LIMIT 1"
        )
        if result and int(result.get("totalSize") or 0) > 0:
            reporter.ok("ApiEvent has data")
            return
        time.sleep(5.0)

    reporter.warn(
        "ApiEvent returned no rows yet. Real-time events can take a minute to "
        "be stored; re-run with --api-event-wait 120, or confirm that "
        "ApiEvent/ApiEventStream are enabled in Setup > Event Manager."
    )


def _ensure_real_time_events(
    sf: Any, reporter: Reporter, wait_seconds: float
) -> None:
    try:
        root = _read_real_time_events(sf)
    except SetupError as exc:
        reporter.warn(f"Could not read RealTimeEvent settings: {exc}")
        _check_api_event(sf, reporter, wait_seconds)
        return

    changed: List[str] = []
    found: set[str] = set()
    for event in _iter_named(root, "realTimeEvents"):
        name = _first_text(event, "entityName")
        if name not in REAL_TIME_EVENTS:
            continue
        found.add(name)
        node = next(_iter_named(event, "isEnabled"), None)
        if node is None:
            node = ET.SubElement(event, _q("isEnabled"))
        if (node.text or "").lower() != "true":
            node.text = "true"
            changed.append(name)

    missing = [name for name in REAL_TIME_EVENTS if name not in found]
    if missing:
        reporter.warn(
            "RealTimeEvent settings did not list: " + ", ".join(missing)
        )

    if changed:
        try:
            _deploy(
                sf,
                {"settings/RealTimeEvent.settings": _xml_document(root)},
                {"Settings": ["RealTimeEvent"]},
                label="RealTimeEvent settings",
            )
        except SetupError as exc:
            reporter.warn(
                "Could not enable real-time events "
                f"({', '.join(changed)}): {exc} This requires the Salesforce "
                "Shield or Event Monitoring add-on."
            )
            _check_api_event(sf, reporter, wait_seconds)
            return
        reporter.ok("Enabled real-time events: " + ", ".join(changed))
    else:
        reporter.ok("Real-time ApiEvent storage/stream already enabled")

    _check_api_event(sf, reporter, wait_seconds)


def _static_resource_meta_xml() -> str:
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<StaticResource xmlns="{METADATA_NS}">
    <cacheControl>Public</cacheControl>
    <contentType>text/plain</contentType>
</StaticResource>
'''


def _ensure_static_resource(sf: Any, reporter: Reporter) -> None:
    result = sf.query(
        "SELECT Id, Name FROM StaticResource "
        "WHERE NamespacePrefix = null AND ContentType = 'text/plain' LIMIT 1"
    )
    if result and int(result.get("totalSize") or 0) > 0:
        reporter.ok("A plain-text StaticResource already exists")
        return

    reporter.info(f"Deploying {STATIC_RESOURCE_NAME} static resource")
    _deploy(
        sf,
        {
            f"staticresources/{STATIC_RESOURCE_NAME}.resource": STATIC_RESOURCE_CONTENT,
            f"staticresources/{STATIC_RESOURCE_NAME}.resource-meta.xml": _static_resource_meta_xml(),
        },
        {"StaticResource": [STATIC_RESOURCE_NAME]},
        label=f"{STATIC_RESOURCE_NAME} static resource",
    )
    reporter.ok(f"Created {STATIC_RESOURCE_NAME}")


# ---------------------------------------------------------------------------
# Verification and CLI
# ---------------------------------------------------------------------------


def _verify(
    sf: Any,
    reporter: Reporter,
    args: argparse.Namespace,
    *,
    api_event_checked: bool,
) -> None:
    if not args.skip_chatter:
        result = sf.query("SELECT Id FROM FeedItem LIMIT 1")
        if result and result.get("records"):
            reporter.ok("FeedItem is available")
        else:
            reporter.fail("No FeedItem is available")

        count = _count(sf, "FeedComment")
        if count > 0:
            reporter.ok(f"FeedComment is available ({count} rows)")
        else:
            reporter.fail("No FeedComment rows are available")

    if not args.skip_platform_event:
        if _object_exists(sf, PLATFORM_EVENT):
            reporter.ok(f"{PLATFORM_EVENT} is available")
            fields = {
                field.lower() for field in _object_fields(sf, PLATFORM_EVENT)
            }
            if PLATFORM_EVENT_FIELD.lower() in fields:
                reporter.ok(f"{PLATFORM_EVENT}.{PLATFORM_EVENT_FIELD} is available")
            else:
                reporter.fail(
                    f"{PLATFORM_EVENT} has no {PLATFORM_EVENT_FIELD} field"
                )
        else:
            reporter.fail(f"{PLATFORM_EVENT} is not available")

    if not args.skip_event_monitoring:
        _report_real_time_events(sf, reporter)
        if not api_event_checked:
            _check_api_event(sf, reporter, args.api_event_wait)

    if not args.skip_static_resource:
        result = sf.query(
            "SELECT Id, Name FROM StaticResource "
            "WHERE NamespacePrefix = null AND ContentType = 'text/plain' LIMIT 1"
        )
        if result and int(result.get("totalSize") or 0) > 0:
            reporter.ok("A plain-text StaticResource is available")
        else:
            reporter.warn(
                "No plain-text StaticResource is available; those tests will skip"
            )


def _connect() -> Any:
    required = ("SF_INSTANCE_URL", "SF_CLIENT_ID", "SF_REFRESH_TOKEN")
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise SetupError(
            "Missing required environment variables: " + ", ".join(missing)
        )

    from sfq import SFAuth

    sf = SFAuth(
        instance_url=os.environ["SF_INSTANCE_URL"],
        client_id=os.environ["SF_CLIENT_ID"],
        client_secret=(os.getenv("SF_CLIENT_SECRET") or "").strip(),
        refresh_token=os.environ["SF_REFRESH_TOKEN"],
    )
    sf._refresh_token_if_needed()
    if not sf.access_token:
        raise SetupError("Authentication failed; check the SF_* variables")
    return sf


def _run_step(reporter: Reporter, label: str, func: Callable[[], None]) -> None:
    reporter.step(label)
    try:
        func()
    except Exception as exc:  # noqa: BLE001 - report and continue with other steps
        reporter.fail(f"{label} failed: {exc}")


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Provision a Salesforce org for the sfq E2E test suite.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--feed-comments",
        type=int,
        default=DEFAULT_FEED_COMMENTS,
        metavar="N",
        help="Number of FeedComment rows the org should contain",
    )
    parser.add_argument(
        "--api-event-wait",
        type=float,
        default=60.0,
        metavar="SECONDS",
        help="How long to wait for ApiEvent data after generating an API call",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify the org without changing anything",
    )
    parser.add_argument(
        "--skip-chatter",
        action="store_true",
        help="Do not enable Chatter or seed FeedItem/FeedComment data",
    )
    parser.add_argument(
        "--skip-platform-event",
        action="store_true",
        help=f"Do not create {PLATFORM_EVENT}",
    )
    parser.add_argument(
        "--skip-event-monitoring",
        action="store_true",
        help="Do not enable ApiEvent/ApiEventStream real-time events",
    )
    parser.add_argument(
        "--skip-static-resource",
        action="store_true",
        help="Do not create the sample StaticResource",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero when warnings are reported",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)

    reporter = Reporter()
    try:
        sf = _connect()
    except Exception as exc:  # noqa: BLE001 - top-level CLI error handling
        reporter.fail(f"Authentication failed: {exc}")
        return 1

    reporter.step("Connection")
    reporter.ok(f"Connected to {sf.instance_url} (API {sf.api_version})")

    api_event_checked = False
    if not args.check:
        if not args.skip_chatter:
            _run_step(
                reporter,
                "Chatter / feed data",
                lambda: _ensure_feed_data(sf, reporter, args.feed_comments),
            )
        if not args.skip_platform_event:
            _run_step(
                reporter,
                "Platform event",
                lambda: _ensure_platform_event(sf, reporter),
            )
        if not args.skip_event_monitoring:
            _run_step(
                reporter,
                "Real-time events",
                lambda: _ensure_real_time_events(
                    sf, reporter, args.api_event_wait
                ),
            )
            api_event_checked = True
        if not args.skip_static_resource:
            _run_step(
                reporter,
                "Static resource",
                lambda: _ensure_static_resource(sf, reporter),
            )

    reporter.step("Verification")
    try:
        _verify(
            sf, reporter, args, api_event_checked=api_event_checked
        )
    except Exception as exc:  # noqa: BLE001 - top-level CLI error handling
        reporter.fail(f"Verification failed: {exc}")

    print()
    if reporter.failures:
        print(
            f"Finished with {reporter.failures} failure(s) and "
            f"{reporter.warnings} warning(s)."
        )
        return 1
    if reporter.warnings:
        print(f"Finished with {reporter.warnings} warning(s).")
        return 1 if args.strict else 0

    print("Finished cleanly. The org is ready for the sfq E2E suite.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
