"""Edit Analytics API settings and optional search values in this file."""

import os
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
load_dotenv(ENV_FILE)

def _required_domain(name):
    domain = os.getenv(name, "").strip().rstrip("/")
    parts = urlsplit(domain)
    if not parts.scheme or not parts.netloc or parts.path or parts.query or parts.fragment:
        raise ValueError("{} must contain only a scheme and domain in ic_modules/.env".format(name))
    return domain


ANALYTICS_API_DOMAIN = _required_domain("ANALYTICS_API_DOMAIN")
ANALYTICS_API_BASE_URL = (
    ANALYTICS_API_DOMAIN
    + "/r4r-marketplace-api/public/index.php/api/v1/case/list_analytics_case_imaging_center"
)
ORM_MESSAGES_API_URL = (
    ANALYTICS_API_DOMAIN
    + "/r4r-marketplace-api/public/index.php/api/v1/ost/get_ORM_Messages_from_accession_numbers"
)
ANALYTICS_IMAGING_CENTER_ID = "4159"
ANALYTICS_SEARCH_TYPE = "accession_number"
ANALYTICS_SEARCH_VALUE = "ACN26_17_NOVE02, ACN17_NOVE22, ACN_OCT22_21, ACN16_NOVE37, ACN_30NOV28, ACN26_17_NOVE49, ACN17_NOVE38, ACN17_NOVE37, ACN16_NOVE60, ACN16_NOVE59, ACN16_NOVE53"
REQUEST_TIMEOUT_SECONDS = 45

EXPORT_WORKLIST_API_DOMAIN = _required_domain("EXPORT_WORKLIST_API_DOMAIN")
EXPORT_WORKLIST_API_BASE_URL = (
    EXPORT_WORKLIST_API_DOMAIN
    + "/docpanel-platformworkspace-api/api/v2/case/imaging_center"
)
EXPORT_WORKLIST_DASHBOARDS = {
    "unassigned": True,
    "readytoassign": True,
    "onhold": True,
    "posted": True,
    "inprogress": True,
    "completed": True,
}
EXPORT_WORKLIST_DATE_OPTION = "uploaded_date"
EXPORT_WORKLIST_DATE_RANGE = "today"
EXPORT_WORKLIST_FROM_DATE = "12/03/2026"
EXPORT_WORKLIST_TO_DATE = "12/03/2026"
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
        this_month = today.replace(day=1)
        end = this_month - timedelta(days=1)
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


EXPORT_WORKLIST_DATE_OPTIONS = get_export_worklist_date_options()
EXPORT_WORKLIST_STATIC_QUERY_PARAMS = {
    "date_sort": "desc",
    "limit": 0,
    "offset": 0,
    "tag_order": "",
}

# Keep credentials out of source-controlled configuration.
BEARER_TOKEN = os.getenv("BEARER_TOKEN", "").strip()


# Local report expiry is enforced when Analytics tests next start.
REPORT_RETENTION_DAYS = 7
