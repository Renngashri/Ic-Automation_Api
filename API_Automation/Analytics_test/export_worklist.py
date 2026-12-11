"""Parameterized GET checks for the Analytics export worklist API.

Run from the API_Automation root with:
    python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts Analytics_test/export_worklist.py -s
"""

import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests
from settings_loader import get_setting

_CONFIG_PATH = Path(__file__).with_name("analytics_config.json")
try:
    _CONFIG = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError) as exc:
    raise RuntimeError("Unable to load Analytics config from {}".format(_CONFIG_PATH)) from exc
if not isinstance(_CONFIG, dict):
    raise ValueError("{} must contain a JSON object".format(_CONFIG_PATH))

def _required_domain(name):
    domain = get_setting(name, "").strip().rstrip("/")
    parts = urlsplit(domain)
    if not parts.scheme or not parts.netloc or parts.path or parts.query or parts.fragment:
        raise ValueError("{} must contain only a scheme and domain in API_Automation/.env".format(name))
    return domain


ANALYTICS_IMAGING_CENTER_ID = _CONFIG["ANALYTICS_IMAGING_CENTER_ID"]
REQUEST_TIMEOUT_SECONDS = _CONFIG["REQUEST_TIMEOUT_SECONDS"]
EXPORT_WORKLIST_API_DOMAIN = _required_domain("EXPORT_WORKLIST_API_DOMAIN")
EXPORT_WORKLIST_API_BASE_URL = EXPORT_WORKLIST_API_DOMAIN + "/docpanel-platformworkspace-api/api/v2/case/imaging_center"
EXPORT_WORKLIST_DASHBOARDS = _CONFIG["EXPORT_WORKLIST_DASHBOARDS"]
EXPORT_WORKLIST_DATE_OPTION = _CONFIG["EXPORT_WORKLIST_DATE_OPTION"]
EXPORT_WORKLIST_DATE_RANGE = _CONFIG["EXPORT_WORKLIST_DATE_RANGE"]
EXPORT_WORKLIST_FROM_DATE = _CONFIG["EXPORT_WORKLIST_FROM_DATE"]
EXPORT_WORKLIST_TO_DATE = _CONFIG["EXPORT_WORKLIST_TO_DATE"]
BEARER_TOKEN = get_setting("BEARER_TOKEN", "").strip()
EXPORT_WORKLIST_STATIC_QUERY_PARAMS = {
    "date_sort": "desc",
    "limit": 0,
    "offset": 0,
    "tag_order": "",
}
_EXPORT_WORKLIST_DATE_FIELDS = {
    "uploaded_date": "uploaded_date",
    "study_date": "study_date",
    "reported_date": "reported_date",
}
if EXPORT_WORKLIST_DATE_OPTION not in _EXPORT_WORKLIST_DATE_FIELDS:
    raise ValueError(
        "EXPORT_WORKLIST_DATE_OPTION must be uploaded_date, study_date, or reported_date"
    )


def export_worklist_date_range(date_range, today=None):
    """Resolve a preset to API-formatted dates; custom uses configured dates."""
    today = today or date.today()
    if date_range == "custom":
        return EXPORT_WORKLIST_FROM_DATE, EXPORT_WORKLIST_TO_DATE
    if date_range == "today":
        start = end = today
    elif date_range == "yesterday":
        start = end = today - timedelta(days=1)
    elif date_range == "last_two_days":
        start, end = today - timedelta(days=1), today
    elif date_range == "last_seven_days":
        start, end = today - timedelta(days=6), today
    elif date_range == "last_week":
        end = today - timedelta(days=today.weekday() + 1)
        start = end - timedelta(days=6)
    elif date_range == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
    else:
        raise ValueError(
            "EXPORT_WORKLIST_DATE_RANGE must be today, yesterday, last_two_days, "
            "last_seven_days, last_week, last_month, or custom"
        )
    return start.strftime("%m/%d/%Y"), end.strftime("%m/%d/%Y")


def get_export_worklist_date_options(today=None):
    """Build the selected date query when the request is run."""
    from_date, to_date = export_worklist_date_range(
        EXPORT_WORKLIST_DATE_RANGE, today=today
    )
    return (
        {
            "id": "{}-{}".format(
                EXPORT_WORKLIST_DATE_OPTION.replace("_", "-"),
                EXPORT_WORKLIST_DATE_RANGE.replace("_", "-"),
            ),
            _EXPORT_WORKLIST_DATE_FIELDS[EXPORT_WORKLIST_DATE_OPTION]: "custom",
            "from_date": from_date,
            "to_date": to_date,
            "FilterType": "inRange",
        },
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
        marks=pytest.mark.skip(reason="Set a dashboard to true in Analytics_test/analytics_config.json"),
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


def _worklist_records(body, dashboard):
    assert isinstance(body, (dict, list)), (
        f"{dashboard} export worklist response must be a JSON object or array; "
        f"received {type(body).__name__}: {json.dumps(body, ensure_ascii=False)[:500]}"
    )
    records = body if isinstance(body, list) else body.get("content")
    assert isinstance(records, list), (
        f"{dashboard} export worklist content must be a JSON array; "
        f"received {type(records).__name__}: {json.dumps(body, ensure_ascii=False)[:500]}"
    )
    return records


@pytest.mark.parametrize("dashboard", _DASHBOARD_CASES)
@pytest.mark.usefixtures("capture_swagger_http")
def test_export_worklist(dashboard, request):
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
    records = _worklist_records(body, dashboard)
    count = len(records)
    request.node.user_properties.extend([
        ("dashboard_total_case_count", count),
        ("dashboard_case_counts", {dashboard: count}),
    ])


@pytest.mark.parametrize(
    ("body", "expected_count"),
    [([], 0), ({"content": []}, 0), ([{"case_id": 1}], 1), ({"content": [{"case_id": 1}]}, 1)],
)
def test_worklist_records_count_empty_and_populated_responses(body, expected_count):
    assert len(_worklist_records(body, "onhold")) == expected_count


@pytest.mark.parametrize("body", [None, "invalid", 1, {"other": []}, {"content": None}])
def test_worklist_records_reject_invalid_response_shapes(body):
    with pytest.raises(AssertionError):
        _worklist_records(body, "onhold")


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
        EXPORT_WORKLIST_FROM_DATE,
        EXPORT_WORKLIST_TO_DATE,
    )


def test_today_date_options_use_today_in_payload():
    global EXPORT_WORKLIST_DATE_RANGE
    original_date_range = EXPORT_WORKLIST_DATE_RANGE
    try:
        EXPORT_WORKLIST_DATE_RANGE = "today"
        options = get_export_worklist_date_options(date(2026, 12, 3))[0]
    finally:
        EXPORT_WORKLIST_DATE_RANGE = original_date_range

    date_field = _EXPORT_WORKLIST_DATE_FIELDS[EXPORT_WORKLIST_DATE_OPTION]
    assert options[date_field] == "custom"
    assert options["from_date"] == "12/03/2026"
    assert options["to_date"] == "12/03/2026"


def test_unknown_export_worklist_date_preset_is_rejected():
    with pytest.raises(ValueError, match="EXPORT_WORKLIST_DATE_RANGE"):
        export_worklist_date_range("invalid")


def test_live_analytics_test_requests_capture():
    assert any(mark.name == "usefixtures" and "capture_swagger_http" in mark.args
               for mark in test_export_worklist.pytestmark)
