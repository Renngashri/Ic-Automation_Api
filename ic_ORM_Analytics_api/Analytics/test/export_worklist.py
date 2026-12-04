"""Parameterized GET checks for the Analytics export worklist API.

Run from the repository root with:
    python -m pytest Analytics/test/export_worklist.py -s
"""

import json
from datetime import date
from types import SimpleNamespace

import pytest
import requests

from .. import analytics_config
from ..analytics_config import (
    ANALYTICS_IMAGING_CENTER_ID,
    BEARER_TOKEN,
    EXPORT_WORKLIST_API_BASE_URL,
    EXPORT_WORKLIST_DASHBOARDS,
    EXPORT_WORKLIST_STATIC_QUERY_PARAMS,
    REQUEST_TIMEOUT_SECONDS,
    export_worklist_date_range,
    get_export_worklist_date_options,
)

_NO_RECORDS_MESSAGE = (
    "## No records found\n"
    "Change the dates or filters, then search again."
)
_SELECTED_DASHBOARDS = tuple(
    dashboard
    for dashboard, selected in EXPORT_WORKLIST_DASHBOARDS.items()
    if selected
)
_DASHBOARD_CASES = _SELECTED_DASHBOARDS or (
    pytest.param(
        None,
        id="no-dashboard-selected",
        marks=pytest.mark.skip(reason="Set a dashboard to True in Analytics/analytics_config.py"),
    ),
)


def export_worklist(dashboard, date_options, headers=None):
    """Fetch one dashboard's worklist using shared query parameters."""
    query_params = {
        **EXPORT_WORKLIST_STATIC_QUERY_PARAMS,
        **{key: value for key, value in date_options.items() if key != "id"},
    }
    url = f"{EXPORT_WORKLIST_API_BASE_URL}/{dashboard}/{ANALYTICS_IMAGING_CENTER_ID}"
    return requests.get(
        url,
        params=query_params,
        headers=headers or {"Accept": "application/json"},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )


def _assert_valid_token_response(response, dashboard):
    assert response.status_code not in (401, 403), (
        f"{dashboard} export worklist rejected BEARER_TOKEN "
        f"(HTTP {response.status_code}); check that the configured token is valid and not expired"
    )
    assert response.status_code == 200, (
        f"{dashboard} export worklist returned HTTP {response.status_code}: "
        f"{response.text[:500]}"
    )


@pytest.mark.parametrize("dashboard", _DASHBOARD_CASES)
@pytest.mark.usefixtures("capture_swagger_http")
def test_export_worklist(dashboard):
    if not BEARER_TOKEN:
        pytest.skip("Set BEARER_TOKEN in ic_modules/.env before calling the export worklist API")

    date_options = get_export_worklist_date_options()[0]
    token = BEARER_TOKEN
    if not token.lower().startswith("bearer "):
        token = f"Bearer {token}"
    token = (
        BEARER_TOKEN
        if BEARER_TOKEN.lower().startswith("bearer ")
        else "Bearer " + BEARER_TOKEN
    )
    response = export_worklist(
        dashboard,
        date_options,
        headers={"Accept": "application/json", "Authorization": token},
    )
    _assert_valid_token_response(response, dashboard)
    try:
        body = response.json()
    except ValueError as error:
        pytest.fail(
            f"{dashboard} export worklist returned non-JSON content: "
            f"{response.text[:500]} ({error})"
        )
    assert isinstance(body, (dict, list)), (
        f"{dashboard} export worklist response must be a JSON object or array; "
        f"received {type(body).__name__}: {json.dumps(body, ensure_ascii=False)[:500]}"
    )
    records = body if isinstance(body, list) else body.get("content", [])
    assert isinstance(records, list), (
        f"{dashboard} export worklist content must be a JSON array; "
        f"received {type(records).__name__}: {json.dumps(records, ensure_ascii=False)[:500]}"
    )
    assert records, _NO_RECORDS_MESSAGE


@pytest.mark.parametrize("status_code", [401, 403])
def test_invalid_token_status_fails_with_clear_message(status_code):
    response = SimpleNamespace(status_code=status_code, text="Unauthorized")

    with pytest.raises(AssertionError, match="rejected BEARER_TOKEN"):
        _assert_valid_token_response(response, "completed")


def test_successful_auth_status_is_accepted():
    response = SimpleNamespace(status_code=200, text="")

    _assert_valid_token_response(response, "completed")


@pytest.mark.parametrize(
    ("preset", "expected"),
    [
        ("today", ("12/03/2026", "12/03/2026")),
        ("yesterday", ("12/02/2026", "12/02/2026")),
        ("last_two_days", ("12/02/2026", "12/03/2026")),
        ("last_seven_days", ("11/27/2026", "12/03/2026")),
        ("last_week", ("11/23/2026", "11/29/2026")),
        ("last_month", ("11/01/2026", "11/30/2026")),
    ],
)
def test_export_worklist_date_presets(preset, expected):
    assert export_worklist_date_range(preset, date(2026, 12, 3)) == expected


def test_custom_export_worklist_dates():
    assert export_worklist_date_range("custom") == (
        analytics_config.EXPORT_WORKLIST_FROM_DATE,
        analytics_config.EXPORT_WORKLIST_TO_DATE,
    )


def test_today_date_options_use_today_in_payload():
    original_date_range = analytics_config.EXPORT_WORKLIST_DATE_RANGE
    try:
        analytics_config.EXPORT_WORKLIST_DATE_RANGE = "today"
        options = get_export_worklist_date_options(date(2026, 12, 3))[0]
    finally:
        analytics_config.EXPORT_WORKLIST_DATE_RANGE = original_date_range

    date_field = analytics_config._EXPORT_WORKLIST_DATE_FIELDS[analytics_config.EXPORT_WORKLIST_DATE_OPTION]
    assert options[date_field] == "custom"
    assert options["from_date"] == "12/03/2026"
    assert options["to_date"] == "12/03/2026"


def test_unknown_export_worklist_date_preset_is_rejected():
    with pytest.raises(ValueError, match="EXPORT_WORKLIST_DATE_RANGE"):
        export_worklist_date_range("invalid")


def test_live_analytics_test_requests_capture():
    assert any(mark.name == "usefixtures" and "capture_swagger_http" in mark.args
               for mark in test_export_worklist.pytestmark)
