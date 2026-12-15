"""Display the actual response from each configured client analytics API."""

import json
import os
from pathlib import Path

import pytest
import requests
from dotenv import load_dotenv

with (Path(__file__).resolve().parents[1] / "config.json").open(encoding="utf-8") as config_file:
    config_data = json.load(config_file)
CONFIG = config_data["CONFIG"]
ANALYTICS = config_data["ANALYTICS"]


load_dotenv(Path(__file__).resolve().parents[1] / ".env")


@pytest.fixture(scope="module")
def analytics_session():
    session = requests.Session()
    yield session
    session.close()


@pytest.fixture
def api_activity(request):
    """Collect request/response details for the API report plugin."""
    calls = []
    request.node.api_activity = calls
    return calls.append


ANALYTICS_CASES = []
for case_number, (endpoint, endpoint_config) in enumerate(
    ANALYTICS["endpoints"].items(),
    start=1,
):
    case_id = f"ANL-{case_number:03d}"
    ANALYTICS_CASES.append(
        pytest.param(
            case_id,
            endpoint,
            endpoint_config,
            id=case_id,
        )
    )


@pytest.mark.parametrize(
    "case_id, endpoint, endpoint_config",
    ANALYTICS_CASES,
)
def test_analytics_endpoint(
    case_id, endpoint, endpoint_config,
    analytics_session, record_property, api_activity,
):
    """Send one configured request and report the actual response without validation."""
    url = endpoint_config["url"]
    payload = dict(endpoint_config["payload"])

    headers = {"Content-Type": ANALYTICS["content_type"]}
    token = os.getenv("UAT_API_TOKEN", "").strip()
    if token:
        scheme = os.getenv("UAT_AUTH_SCHEME", "Bearer").strip()
        headers["Authorization"] = f"{scheme} {token}" if scheme else token

    try:
        response = analytics_session.request(
            ANALYTICS["method"],
            url,
            json=payload,
            headers=headers,
            timeout=CONFIG["request_timeout_seconds"],
        )
    except requests.RequestException as exc:
        api_activity({
            "operation": f"{case_id} - {endpoint}",
            "method": ANALYTICS["method"],
            "url": url,
            "inputs": payload,
            "http_status": "",
            "response_message": str(exc),
        })
        record_property("Scenario", f"{case_id} - {endpoint}")
        record_property("endpoint", endpoint)
        record_property("request_url", url)
        record_property("request_error", str(exc))
        pytest.fail(f"{case_id} request failed: {type(exc).__name__}: {exc}")

    try:
        response_body = response.text
    except Exception:
        response_body = ""
    api_activity({
        "operation": f"{case_id} - {endpoint}",
        "method": ANALYTICS["method"],
        "url": url,
        "inputs": payload,
        "http_status": response.status_code,
        "response_message": response.reason,
        "response_body": response_body,
    })
    record_property("Scenario", f"{case_id} - {endpoint}")
    record_property("endpoint", endpoint)
    record_property("request_url", url)
    record_property("http_status", response.status_code)

    expected_status = ANALYTICS["expected_status"]
    assert response.status_code == expected_status, (
        f"{case_id} returned HTTP {response.status_code}; expected {expected_status}. "
        f"Response: {response_body[:500]}"
    )
    try:
        response.json()
    except ValueError:
        pytest.fail(f"{case_id} returned HTTP {response.status_code} with non-JSON response")
