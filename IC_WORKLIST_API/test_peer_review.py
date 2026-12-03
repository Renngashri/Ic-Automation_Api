import os
from datetime import datetime, timedelta
from itertools import combinations

import pytest
import requests
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

import config


LOCATION_ID = int(os.getenv("PEER_REVIEW_LOCATION_ID", "4110"))
BASE_URL = config.PEER_REVIEW_BASE_URL
REPORT_URL = f"{BASE_URL}/peer-review/locations/{LOCATION_ID}/report"
REPORT_FILE = os.getenv(
    "PEER_REVIEW_REPORT",
    os.path.join(os.path.dirname(__file__), "peer_review_validation.xlsx"),
)
REPORT_ROWS = []


def _headers():
    token = config.TOKEN or os.getenv("PEER_REVIEW_AUTH") or os.getenv("API_AUTH_TOKEN")
    if token and not token.lower().startswith("bearer "):
        token = "Bearer " + token
    return {"Authorization": token} if token else {}


def _get(session, params):
    response = session.get(REPORT_URL, headers=_headers(), params=params, timeout=30)
    assert response.status_code == 200, (
        f"Expected HTTP 200, got {response.status_code}: {response.text[:500]}"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"Response was not JSON: {response.text[:500]}")
    assert "rows" in body, body
    assert "total_reviewed" in body, body
    return response, body


def save_excel_report():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Peer Review Results"

    headers = [
        "Run Time", "Filter Name", "Date Basis", "Start Date", "End Date",
        "Scores", "HTTP Status", "Total Reviewed", "Rows Returned",
        "Location ID", "Score 1 %", "Score 2 %", "Score 3 %", "Score 4 %",
        "Result",
    ]
    sheet.append(headers)

    for row in REPORT_ROWS:
        sheet.append(row)

    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
        cell.alignment = Alignment(horizontal="center")

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions

    for column in sheet.columns:
        max_length = max(len(str(cell.value or "")) for cell in column)
        sheet.column_dimensions[column[0].column_letter].width = min(max_length + 2, 80)

    workbook.save(REPORT_FILE)


def pytest_sessionfinish(session, exitstatus):
    save_excel_report()


today = datetime.now().date()
month_start = today.replace(day=1)
quarter_start = today.replace(month=((today.month - 1) // 3) * 3 + 1, day=1)
next_month = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
month_end = next_month - timedelta(days=1)
last_month_end = month_start - timedelta(days=1)
last_month_start = last_month_end.replace(day=1)

DATE_CASES = [
    ("Last 7 days", (today - timedelta(days=6)).isoformat(), today.isoformat()),
    ("Last 30 days", (today - timedelta(days=29)).isoformat(), today.isoformat()),
    ("Last 90 days", (today - timedelta(days=89)).isoformat(), today.isoformat()),
    ("Month to date", month_start.isoformat(), today.isoformat()),
    ("Quarter to date", quarter_start.isoformat(), today.isoformat()),
    ("Year to date", today.replace(month=1, day=1).isoformat(), today.isoformat()),
    ("This month", month_start.isoformat(), month_end.isoformat()),
    ("Last month", last_month_start.isoformat(), last_month_end.isoformat()),
    ("This year", today.replace(month=1, day=1).isoformat(), today.replace(month=12, day=31).isoformat()),
    ("Last year", today.replace(year=today.year - 1, month=1, day=1).isoformat(), today.replace(year=today.year - 1, month=12, day=31).isoformat()),
    ("Custom range", (today - timedelta(days=10)).isoformat(), (today - timedelta(days=8)).isoformat()),
]

# None means no score filter. The remaining cases include every individual,
# paired, triple, and four-score combination.
SCORE_CASES = [None]
for size in range(1, 5):
    SCORE_CASES.extend(tuple(combo) for combo in combinations((1, 2, 3, 4), size))

FILTER_CASES = [
    (filter_name, start_date, end_date, scores)
    for filter_name, start_date, end_date in DATE_CASES
    for scores in SCORE_CASES
]


@pytest.mark.parametrize(
    "filter_name,start_date,end_date,scores",
    FILTER_CASES,
)
def test_peer_review_date_score_combinations(
    filter_name, start_date, end_date, scores
):
    run_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    params = {
        "date_basis": "review",
        "start_date": start_date,
        "end_date": end_date,
    }

    if scores:
        params["scores"] = [str(score) for score in scores]

    with requests.Session() as session:
        response, body = _get(session, params)

        rows = body.get("rows", [])
        expected_total = body.get("total_reviewed")
        returned_scores = {row.get("score") for row in rows}

        wrong_scores = set() if not scores else returned_scores - set(scores)
        result = "PASS" if (
            len(rows) == expected_total
            and body.get("location_id") == LOCATION_ID
            and not wrong_scores
        ) else "FAIL"

        scores_label = "All" if not scores else ",".join(str(score) for score in scores)
        REPORT_ROWS.append([
            run_time,
            filter_name,
            "review",
            start_date,
            end_date,
            scores_label,
            response.status_code,
            expected_total,
            len(rows),
            body.get("location_id"),
            body.get("score_1_pct"),
            body.get("score_2_pct"),
            body.get("score_3_pct"),
            body.get("score_4_pct"),
            result,
        ])
        save_excel_report()

        assert result == "PASS", (
            f"Filter failed: date={filter_name}, scores={scores_label}; "
            f"wrong_scores={wrong_scores}; body={body}"
        )


@pytest.mark.parametrize(
    "test_location_id,should_pass",
    [(str(LOCATION_ID), True), ("", False), ("invalid", False)],
)
def test_peer_review_location_id_validation(test_location_id, should_pass):
    run_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    url = f"{BASE_URL}/peer-review/locations/{test_location_id}/report"

    with requests.Session() as session:
        response = session.get(
            url,
            headers=_headers(),
            params={
                "date_basis": "review",
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
            },
            timeout=30,
        )

        valid_id = response.status_code == 200
        rejected = response.status_code != 200
        result = "PASS" if (valid_id if should_pass else rejected) else "FAIL"

        REPORT_ROWS.append([
            run_time,
            f"Location ID validation: {test_location_id or 'EMPTY'}",
            "review",
            "2026-01-01",
            "2026-12-31",
            "All",
            response.status_code,
            "-",
            "-",
            test_location_id or "EMPTY",
            "-", "-", "-", "-",
            result,
        ])
        save_excel_report()

        assert result == "PASS", (
            f"Location ID={test_location_id!r}, status={response.status_code}, body={response.text[:500]}"
        )


FILTER_CASES = [
    (filter_name, start_date, end_date, scores)
    for filter_name, start_date, end_date in DATE_CASES
    for scores in SCORE_CASES
]
