# IC Modules — Setup and Test Execution

This standalone pytest suite compares DocPanel IC PHP/C# APIs and checks related
browser workflows: login, Move to RTA, Split Case, case instructions, study
information, case details, worklist counts/search, document opening and dashboard
settings. IC test Python files are inside `tests/`. ORM/ORU offline regression
tests and response fixtures are in `regression_tests/orm_oru/`.

HTTP report capture is explicit: integration tests use
`pytest.mark.usefixtures("capture_swagger_http")`. Offline unit tests omit it.
Analytics provides a Requests-only version of this fixture, so its API tests do
not need Playwright for HTTP capture.

## 1. Prerequisites

- Python 3 with `pip` and `venv` available.
- Network access to the configured DocPanel environment.
- Valid test-account credentials and API tokens for the scenarios being run.
- Chromium installed through Playwright for tests using a browser.

The commands below use Linux/macOS Bash and run from the `ic_modules` folder.
On this machine, open a terminal and enter:

```bash
cd "/home/docpanel/Playwright Automation/ic_modules"
python3 --version
python3 -m pip --version
```

On another machine, replace that path with your checkout's `ic_modules` path.

## 2. Create and activate a virtual environment

### First-time setup: create a local environment

Run this once from `ic_modules`:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

Your terminal normally shows `(.venv)` after activation. Confirm the interpreter:

```bash
python -c "import sys; print(sys.executable)"
```

For this local setup, the path should end in `ic_modules/.venv/bin/python`.

### Existing parent-project environment

This workspace also has an environment at `../.venv`. To reuse it, activate it
instead of creating a new local environment:

```bash
source ../.venv/bin/activate
```

Choose either the local environment or the parent environment for a terminal
session. The remaining commands use `python` from whichever environment you activated.
The test suite still reads configuration from `ic_modules/.env`.

### Every time you open a new terminal

```bash
cd "/home/docpanel/Playwright Automation/ic_modules"
source .venv/bin/activate
```

If you chose the parent environment, use `source ../.venv/bin/activate` instead.
When finished, exit the environment with:

```bash
deactivate
```

## 3. Install Python requirements and Chromium

With the chosen virtual environment activated:

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m playwright install chromium
python -m pip check
```

`requirements.txt` is shared by `tests/`, `Analytics/` and `ORM+ORU Logic/`.
These packages use pinned versions:

| Package | Version | Purpose |
| --- | --- | --- |
| playwright | 1.48.0 | Browser automation and API request contexts |
| pytest | 8.3.5 | Test runner |
| pytest-playwright | 0.5.2 | Playwright pytest fixtures and browser options |
| python-dotenv | 1.0.1 | Load settings from `.env` |
| pytest-html | 4.1.1 | HTML reporting integration |
| openpyxl | 3.1.5 | Excel file support |
| requests | 2.32.4 | HTTP API requests |

The shared requirements also include `pydicom`, `pandas` and `tqdm` for the
ORM/ORU workflows. All three suites use `ic_modules/.env`; the shared
`.env.example` includes their settings.

If Chromium reports missing Linux system libraries, install its dependencies:

```bash
python -m playwright install-deps chromium
```

That command may require administrator access. If Ubuntu/Debian cannot create a
virtual environment because `venv` or `ensurepip` is missing, install the system
packages, then repeat step 2:

```bash
sudo apt update
sudo apt install python3-venv python3-pip
```

## 4. Configure `.env` and test inputs

If `.env` already exists, edit it directly and keep its existing settings.
For a new checkout, copy the template without overwriting an existing `.env`:

```bash
cp -n .env.example .env
```

Fill in your own values in `ic_modules/.env`:

```dotenv
BASE_URL=https://uat.docpanel.com
IC_EMAIL=your-ic-account-email
IC_PASSWORD=your-ic-account-password
BEARER_TOKEN=your-api-token
LOGIN_PTC_003_AUTH_TOKEN=your-auth0-login-token
LOGIN_GATEWAY_AUTH_TOKEN=your-auth0-gateway-token
```

`BASE_URL` must be an HTTP(S) origin without a trailing slash, path, query or
embedded credentials. `BEARER_TOKEN` is shared by the IC API scenarios, Analytics and ORM/ORU workflows;
`IC_EMAIL` and `IC_PASSWORD` are used by password login and browser tests.
The two `LOGIN_*` tokens are for their separate Auth0 scenarios. Additional
`AUTH0_*`, `LOGIN_*` and `SPLIT_*` settings depend on the selected scenarios;
see the module notes below and the setting names in `input_data.py`.

Set imaging-center/user IDs, case/study IDs, payloads and selection rules in
`input_data.py` or the documented environment overrides. Dashboard settings
inputs are in `CLEAR_CONFIG` inside `tests/test_clear.py` and
`test_data/clear_dashboard_settings.json`.

The suite loads its own `.env`; you do not need to source it in the shell.
Exported environment variables override values in `.env`. Credentials and local
reports are ignored by Git.

## 5. Check setup without running tests

From `ic_modules` with the environment activated:

```bash
python -m pytest --collect-only -q
```

This checks test discovery and imports without executing test bodies or updating
the HTML report. Missing credentials or test data can still cause failures or
skips during actual execution.

## 6. Run tests

Run every command below from `ic_modules`, with the virtual environment active.
Some scenarios create cases or retain case/instruction/study updates. Select
suitable test accounts and data before running those scenarios.

### Run the complete suite

```bash
python -m pytest
```

For terminal progress and shorter failure messages:

```bash
python -m pytest -v -s --tb=short
```

### Run one test file

```bash
python -m pytest tests/test_total_rows.py -v -s --tb=short
```

### Case-assignment API scenarios

Run the case-assignment scenarios with:

```bash
python -m pytest tests/assign_case.py -v -s
```

ASN_005, ASN_006, ASN_009–ASN_013 and ASN_016 send assignment requests to the
UAT API. The assignment scenarios that need a real case fetch a random Ready
To Assign case from the case-list API using `BEARER_TOKEN`, rather than
hard-coding a case ID. Accepted requests can change case state; confirm the
radiologist and UAT account are suitable. An explicit API rejection for an
unavailable, already-assigned, or missing-PMT case skips with that reason;
other API errors still fail. ASN_007
selects a body part returned by PHP and adds it to a copy of the assignment
case data. ASN_009 submits the first read-type ID returned by PHP as the C#
assignment `service_type`. ASN_010 uses the selected case's patient ID returned
by the case-list API. No assignment read-back API was provided, so accepted
TAT/due-date persistence cannot be independently verified by these scenarios.
ASN_011–ASN_013 verify rejected assignment inputs, ASN_014 checks invalid
previous-case requests, and ASN_015 verifies an unauthenticated assignment is
denied. ASN_016 reads case status before and after assignment and is skipped
when the case is not Ready To Assign or the API reports an eligibility
requirement such as a missing valid PMT code.

### Add Time API scenarios

Run the Add Time scenarios with:

```bash
python -m pytest tests/test_addtime.py -v -s
```

TAT_001–TAT_003 send one- and five-hour requests and verify the
refreshed Posted worklist. TAT_004–TAT_013 cover nonexistent/missing case IDs,
missing/null/nonnumeric/negative/zero/decimal TAT values, unauthenticated
access, and persisted worklist TAT. Valid and boundary-value POST requests can
change case data, and tests are enabled by default in the test file. Set
`ADD_TIME_TESTS_ENABLED=false` to skip them. Case-level scenarios select
separate cases from
`/case/imaging_center/posted/{user_id}` and `BEARER_TOKEN`; the dashboard user
defaults to `4159` and can be overridden with `ADD_TIME_POSTED_USER_ID`.

The tests verify that rejected or no-op requests do not change worklist TAT
fields, and that accepted updates are visible after a fresh worklist request.
Zero and decimal behavior is checked against the observed API response and
worklist state. Check the target cases before and after running; Add Time
requests persist changes.

### Set Priority API scenarios

Run the SetPriority scenarios with:

```bash
python -m pytest tests/test_setpriority.py -v -s
```

The tests fetch up to 500 cases from the PHP Completed dashboard for
`SET_PRIORITY_USER_ID` (defaults to `4110`) and randomly choose distinct
completed cases; no case IDs are hard-coded. Cases without `set_priority=1`
are preferred when available. PRI_001, PRI_002, PRI_004 and PRI_005 use one
selected case; PRI_003 uses another. SetPriority changes case attributes, so
tests are enabled by default in the test file. Set
`SET_PRIORITY_TESTS_ENABLED=false` in `.env` or the process environment to
disable them. PRI_006–PRI_010 check nonexistent, missing, nonnumeric, negative,
and zero case IDs. PRI_011–PRI_012 verify missing and invalid authentication.
PRI_013 checks unauthorized-user behavior and requires
`SET_PRIORITY_UNAUTHORIZED_TOKEN` for a test user without SetPriority
permission; it verifies the priority remains unchanged. PRI_014 refreshes the
Completed dashboard and checks that the selected case shows `set_priority=1`.
The tests require `BEARER_TOKEN`; `SET_PRIORITY_NONEXISTENT_CASE_ID` can
override the nonexistent-ID value.

### Report-data API scenarios

Run the report comparison scenarios with:

```bash
python -m pytest tests/test_viewreport.py -v -s
```

RPT_001–RPT_005 retrieve report data for case `2044622` from the PHP and C#
APIs, compare normalized content, identifiers and statuses, and check required
fields, supported value types and null handling. RPT_006 retrieves a completed
case report; RPT_007–RPT_009 check nonexistent, missing and nonnumeric case
numbers; and RPT_010–RPT_011 verify missing and invalid authentication. The
case numbers can be overridden with `REPORT_CASE_NUMBER`,
`REPORT_COMPLETED_CASE_NUMBER` and `REPORT_NONEXISTENT_CASE_NUMBER`. Auth and
validation scenarios make read-only GET requests. These tests use
`BEARER_TOKEN` for authenticated requests.

### Download-all-reports API scenarios

Run the download comparison scenarios with:

```bash
python -m pytest tests/test_downloadallreports.py -v -s
```

DLR_001–DLR_005 verify that both APIs return download URLs for one Completed
case and for cases `2015462,2015488`. The returned URLs are saved as `.url.txt`
files in `/home/docpanel/Downloads/Download All reports`; the tests do not
request those URLs or download/open ZIP files. DLR_006–DLR_012 verify that
missing report data, invalid/missing case numbers, and an invalid imaging-center
ID do not return a download URL or ZIP response. DLR_011 checks that requests
without authentication are denied. DLR_012 checks that each direct API response body is greater than zero bytes,
validates `Content-Length` when present, and records each backend's response
size. The API currently returns a JSON envelope containing the report URL;
DLR_012 measures that API response, not the ZIP file, and does not request the
returned S3 URLs. DLR_007 fetches case numbers
from the Posted dashboard for `DOWNLOAD_ALL_REPORTS_POSTED_USER_ID` (default
`4159`), then randomly alters one digit to create its invalid-case candidate.
For negative cases, HTTP 200 with an empty `download_reports_url` is accepted
as the API's no-download response; the test also rejects any ZIP body.
Set
`DOWNLOAD_ALL_REPORTS_NO_REPORT_CASE_NUMBER` to a Completed case that has no
downloadable report before running DLR_006; that test skips if it is unset.
Other values can be overridden with `DOWNLOAD_ALL_REPORTS_USER_ID`,
`DOWNLOAD_ALL_REPORTS_SINGLE_CASE_NUMBER`,
`DOWNLOAD_ALL_REPORTS_CASE_NUMBERS`,
`DOWNLOAD_ALL_REPORTS_POSTED_USER_ID`, and
`DOWNLOAD_ALL_REPORTS_INVALID_USER_ID`. These are authenticated GET requests
and require `BEARER_TOKEN`.

### Case TAT-hour settings

Run the PHP/C# settings comparison scenarios with:

```bash
python -m pytest tests/test_turnaroundtme.py -v -rs
```

TAT_001–TAT_008 and TAT_010–TAT_012 cover retrieval, PHP/C# value/schema/count
comparisons, configured TAT range/precision, repeat-request consistency,
weekday/weekend values when present, unauthenticated and invalid-token access,
and rejection of unsupported POST requests. Requests use `BEARER_TOKEN`
except TAT_010–TAT_011.

Set `CASE_TAT_MIN_HOURS`, `CASE_TAT_MAX_HOURS`, and
`CASE_TAT_MAX_DECIMAL_PLACES` from the documented API contract for TAT_006;
otherwise it skips rather than assuming limits. TAT_009 requires isolated
endpoints with no configuration, supplied as `CASE_TAT_EMPTY_PHP_URL` and
`CASE_TAT_EMPTY_CSHARP_URL`; it skips when either is unset.

TAT_013 verifies the Posted **Due In** update through the API, using `BEARER_TOKEN`:

1. GET `/case/imaging_center/posted/{user_id}` and select one random Posted case
   with a usable `due_date1` deadline (`due_date` is the fallback).
2. Save that case's deadline as the baseline, then POST
   `/roomsexceptionapi/analytics/assignment/Addtime/{case_id}` with JSON
   `{"tat": 3}` (override hours with `CASE_TAT_ADD_HOURS`).
3. GET the Posted dashboard again, locate the same case by ID/number, and verify
   its Due In deadline changed.
4. GET the dashboard once more and verify that the changed deadline persists.

`CASE_TAT_POSTED_USER_ID` defaults to `4159`. The test makes exactly one Add Time
POST and retains its update. It uses the API fields backing Due In: full timestamp
`due_date1`, or formatted `due_date` when the full timestamp is unavailable.
Countdown fields such as `case_tat_time` and `case_tat_accurate` are not used to
prove persistence because they change as time passes; the display value is kept
as report evidence. Each refresh finds the selected case again, even if row order
changes. Initial absence of Posted cases/deadlines produces a specific skip;
invalid deadlines, a rejected update, missing readback, an unchanged deadline or
lost persistence fail. Report evidence includes selected IDs, payload, deadline
field and before/after/refreshed values.
The case-detail endpoint does not expose these Due In values in the inspected
responses, so this scenario uses the Posted endpoint for readback. Run it with:

```bash
python -m pytest tests/test_turnaroundtme.py -k TAT_013 -v -s --tb=short
```

### Cancel-addendum API scenarios

Run the cancellation scenarios with:

```bash
python -m pytest tests/test_canceladdendum.py -v -s
```

These scenarios issue state-changing POST requests and are enabled by default
in the test file. Set `CANCEL_ADDENDUM_TESTS_ENABLED=false` in `.env` or the
process environment to skip them. Review the selected cases before running.
CAN_001–CAN_003 discover cases from the PHP `clinical_dashboard` endpoint using
the completed/addendum-pending filters. These scenarios do not require manually
configured case IDs: the test selects six distinct returned case IDs, assigning
one case to PHP and another to C# in each scenario. Both backends' cases are
preflighted before any cancellation request. The date range defaults to
`10-18-2026` through `11-16-2026`; override it with
`CANCEL_ADDENDUM_FROM_DATE` and `CANCEL_ADDENDUM_TO_DATE`. The pending filter
cannot discover already-cancelled cases, so CAN_004 uses backend case IDs
configured with `CANCEL_ADDENDUM_CAN_004_PHP_CASE_ID` and
`CANCEL_ADDENDUM_CAN_004_CSHARP_CASE_ID`. It defaults to PHP case `2009261` and
C# case `2009293`, which were successfully cancelled in a previous test run.
CAN_003 verifies that its cases no longer appear in the pending dashboard
results after cancellation. Response comparison ignores optional success
envelope wording and treats empty object/list content as equivalent.
CAN_005 discovers completed addendum requests using
`sweep_status=addendum_request_completed` and selects separate PHP and C# case
IDs from that dashboard response, then verifies they are absent from pending
dashboard results. Historical addendum reason fields in case detail are not
used to infer current pending state. The module uses `BEARER_TOKEN` and
defaults the PHP detail-request user ID to `4110`; override it with
`CANCEL_ADDENDUM_PHP_USER_ID`. CAN_006–CAN_010 send nonexistent, missing,
null, nonnumeric, and empty request inputs and assert both APIs reject them.
CAN_011 sends a nonexistent case ID without authentication and verifies both
APIs deny the request. CAN_006–CAN_011 use malformed or nonexistent IDs and
do not submit a valid case ID.

### Addendum-request API scenarios

Run the addendum-request scenarios with:

```bash
python -m pytest tests/test_requestaddendum.py -v -s
```

ADD_001–ADD_005 submit valid requests and compare API responses and saved data.
ADD_006–ADD_014 cover duplicate submission, invalid input, missing
authentication, dashboard refresh, and ensuring unrelated cases remain
without an addendum tag in the Completed dashboard. These tests are enabled by
default and successful requests create persistent data; set
`ADDENDUM_REQUEST_TESTS_ENABLED=false` to skip them. Set
`ADDENDUM_REQUEST_PHP_CASE_ID` and
`ADDENDUM_REQUEST_CSHARP_CASE_ID` to optionally pin eligible Completed cases.
When either ID is omitted, the test fetches the Completed dashboard for imaging
center user `4159` and randomly selects distinct case IDs; override the user
with `ADDENDUM_REQUEST_DASHBOARD_USER_ID`. The PHP payload uses snake_case
fields; the C# endpoint also requires snake_case fields. The request type,
reason, host and radiologist settings can be overridden with `ADDENDUM_REQUEST_TYPE`,
`ADDENDUM_REQUEST_REASON`, `ADDENDUM_REQUEST_HOST`,
`ADDENDUM_REQUEST_RAD_ID` and `ADDENDUM_REQUEST_RAD_TYPE`. Confirm both case
IDs are appropriate test data before running the live POSTs. The
nonexistent-case and invalid-radiologist IDs can be overridden with
`ADDENDUM_REQUEST_NONEXISTENT_CASE_ID` and
`ADDENDUM_REQUEST_INVALID_RAD_ID`.

### Add-radiologist-to-Posted API scenarios

Run the add-radiologist scenarios with:

```bash
python -m pytest tests/test_addradiologists.py -v -s
```

RADP_001–RADP_005 cover adding a valid radiologist with empty and non-empty
reasons, verifying assignment through case details, and adding the radiologist
to multiple Posted cases. The tests use the documented `radiologist_id`, `host`
and `reason` request body and do not send `paymentType`. They are enabled by
default, and can be skipped with `ADD_RADIOLOGIST_TESTS_ENABLED=false`
because successful PUT requests update live case assignments. When enabled,
the module fetches case IDs from the Posted dashboard API
`/case/imaging_center/posted/{user_id}` using `BEARER_TOKEN` and the
configured `ADD_RADIOLOGIST_POSTED_USER_ID` (defaults to `4159`), then
randomly shuffles the returned Posted cases. Each positive scenario tries
remaining cases when one is no longer Posted or the API says it is already
assigned, and successful cases are not reused by later scenarios. It needs at
least six eligible distinct cases for the complete scenario set. Case status
and assignment checks use the Marketplace detail endpoint
`/case/{case_id}` with `user_id` and
`viewer_local_accelerator=undefined`.

The test file uses radiologist ID `106`, reason
`Test radiologist assignment`, and host
`https://uat.docpanel.com/docpanel-web-framework_ic/cases?tab=posted`.
Override these with `ADD_RADIOLOGIST_RADIOLOGIST_ID`,
`ADD_RADIOLOGIST_REASON` or `ADD_RADIOLOGIST_HOST`. The PUT body contains only
`radiologist_id`, `host` and `reason`; the case ID is supplied in the URL path.
Confirm the selected account and cases before enabling the tests; successful
requests persist changes.

RADP_006–RADP_011 check a nonexistent case ID, a missing case ID, a nonexistent
radiologist ID, a missing `radiologist_id`, a nonnumeric `radiologist_id`, and
missing authentication. The invalid radiologist scenarios verify the case's
assignment fields are unchanged. Override the positive numeric invalid-ID
defaults with `ADD_RADIOLOGIST_NONEXISTENT_CASE_ID` and
`ADD_RADIOLOGIST_INVALID_RADIOLOGIST_ID` if needed.

### Case hold-status API scenarios

Run the hold-status scenarios with:

```bash
python -m pytest tests/test_hold_case.py -v -s
```

HOLD_001–HOLD_005, HOLD_010–HOLD_012, and HOLD_014–HOLD_015 use cases selected
from the live Ready To Assign list. The positive scenarios change those cases
to On Hold; HOLD_005 checks the case-detail status, and HOLD_014–HOLD_015
verify the refreshed worklists. HOLD_006–HOLD_013 send invalid or
unauthenticated requests and require an explicit rejection. These tests require
`BEARER_TOKEN`; user and comment settings can be overridden with
`HOLD_IC_USER_ID`, `HOLD_RTA_USER_ID` and `HOLD_COMMENTS`.

### Modality dropdown API scenarios

Run the modality-list scenarios with:

```bash
python -m pytest tests/test_modality_dropdown.py -v -s
```

The module checks PHP worklist and DICOM modality lists, the C# DICOM list,
code/description consistency, duplicate codes, refresh stability, invalid and
missing PHP `type` behavior, and authentication rejection.

### State dropdown API scenarios

Run the state-list scenarios with:

```bash
python -m pytest tests/test_statedropdown.py -v -s
```

STATE_001–STATE_007 compare PHP and C# USA state data; STATE_008 checks another
country (defaults to `CAN`); STATE_009–STATE_012 cover invalid, missing, empty,
and numeric country values; STATE_013 checks unauthenticated access; and
STATE_014 compares response ordering. Override `STATE_OTHER_COUNTRY` if a
different supported country code is needed. The tests require `BEARER_TOKEN`.

### Body-part API scenarios

Run the body-part scenarios with:

```bash
python -m pytest tests/test_bodypart.py -v -s
```

The module compares PHP and C# body-part names, IDs, counts, response structure,
duplicate IDs, ordering, and repeated-request consistency, and checks missing
and invalid authentication plus rejection of unsupported POST requests.
Repeated names are allowed because entries may represent combinations.
BP_008 is skipped when the configured APIs have body parts; an empty-data
environment is needed to exercise that case. BP_014 re-requests both APIs and
verifies their data remains consistent.

### Read-type API scenarios

Run the read-type scenarios with:

```bash
python -m pytest tests/test_readtype.py -v -s
```

RT_001–RT_008 compare PHP and C# read-type values, IDs, eligible counts,
response structure, duplicate IDs and repeated-request consistency. RT_009–
RT_012 check invalid/missing user IDs and roles against the observed default-list
fallback behavior. RT_013 verifies that both APIs deny unauthenticated requests.
RT_014–RT_015 log in to the IC UI, open Ready To Assign, enter the assignment
page, and compare the Angular Material read-type dropdown's labels with the PHP
API before and after a page refresh. The UI does not expose option IDs in its
rendered DOM; API read-type IDs are checked separately by RT_004 and RT_006.
The tests only navigate to the assignment form; they do not submit an assignment.

The current C# response also includes `Peer Review` (ID 17), which is treated as
C# role-specific and excluded from shared-value/count comparisons; unexpected
backend-specific values still fail the comparisons. UAT currently returns
each backend's default read-type list when the user ID or role is invalid or
missing, so RT_009–RT_012 verify that fallback is consistent with the valid
response rather than expecting validation rejection. The PHP request uses
query parameters; the C# GET request sends the documented JSON body. Both use
`BEARER_TOKEN`.
Override the default test identities with `READ_TYPE_PHP_USER_ID`,
`READ_TYPE_CSHARP_USER_ID`, `READ_TYPE_PHP_USER_ROLE` or
`READ_TYPE_CSHARP_USER_ROLE` in `.env` or the process environment. Override
the nonexistent-user test value with `READ_TYPE_INVALID_USER_ID`, and unsupported
roles with `READ_TYPE_INVALID_PHP_USER_ROLE` or
`READ_TYPE_INVALID_CSHARP_USER_ROLE`. UI scenarios require `IC_EMAIL` and
`IC_PASSWORD`.

| Module | Test file |
| --- | --- |
| Login, Move to RTA, Split Case, instructions | `tests/test_ICmodules_API.py` |
| Case details and refresh | `tests/test_case_detail.py` |
| Case hold status | `tests/test_hold_case.py` |
| Body-part API | `tests/test_bodypart.py` |
| Read-type API | `tests/test_readtype.py` |
| Modality dropdown | `tests/test_modality_dropdown.py` |
| State dropdown | `tests/test_statedropdown.py` |
| Dashboard settings and clearing | `tests/test_clear.py` |
| Edit study information | `tests/test_edit_study_information.py` |
| Open documents in a new tab | `tests/test_open_in_new_tab.py` |
| Worklist case search | `tests/test_search_for_anything.py` |
| Worklist tab counts | `tests/test_total_rows.py` |

Replace the file path in the command with the module you want to run.

### Select scenarios by name or ID

```bash
python -m pytest tests/test_ICmodules_API.py -k PTC -v
python -m pytest tests/test_ICmodules_API.py -k RTA -v
python -m pytest tests/test_ICmodules_API.py -k SPLIT -v
python -m pytest tests/test_ICmodules_API.py -k INS -v
python -m pytest tests/test_total_rows.py -k WR_001 -v
```

To run one named test directly:

```bash
python -m pytest tests/test_total_rows.py::test_WR_001_refresh_unassigned_tab_count -v
```

To preview Split Case selections without issuing split POST requests:

```bash
python -m pytest tests/test_ICmodules_API.py -k SPLIT --split-select-only -v -s
```

### Show the browser during UI tests

Browser tests run headless by default. On a desktop, add `--headed`:

```bash
python -m pytest tests/test_open_in_new_tab.py --headed -v -s
```

### Run without activating the environment

For a local environment:

```bash
.venv/bin/python -m pytest tests/test_total_rows.py -v
```

For the existing parent environment:

```bash
../.venv/bin/python -m pytest tests/test_total_rows.py -v
```

## 7. View reports and artifacts

- HTML execution report: `test-results/report.html`.
- Playwright output directory: `test-results/artifacts/`.
- Screenshots captured by individual tests appear in the report where supported.

On Linux, open the report after execution:

```bash
xdg-open test-results/report.html
```

You can also open the HTML file directly in a browser. Each actual test run writes
to the same report path; collection-only checks leave the previous report intact.
The self-contained Swagger-style report supports filtering/search and expandable
HTTP requests, response status/body, input payloads, failure/skip reasons and real
screenshots. Credentials are redacted. Bodies over 20,000 characters are labelled
as truncated; binary bodies are not rendered as JSON. Viewing the report sends
no API requests.

## 8. Common setup issues

| Issue | What to check or run |
| --- | --- |
| `python` is missing before activation | Use `python3` to create the environment, then activate it. |
| `No module named pytest` or another package | Activate the chosen environment and run `python -m pip install -r requirements.txt`. |
| Playwright browser executable is missing | Run `python -m playwright install chromium` in the activated environment. |
| Chromium reports missing Linux libraries | Run `python -m playwright install-deps chromium`. |
| Invalid `BASE_URL` during collection | Set a valid origin such as `https://uat.docpanel.com` in this folder's `.env`. |
| HTTP 401/403 or authentication failure | Check the selected account, token validity and applicable Auth0 credentials. |
| Test skipped for missing credentials/data | Read the skip reason; supply the required setting or eligible test data. Use `-rs` to list skip reasons. |
| Test file not found | Run from `ic_modules` and use the `tests/` prefix. |
| Unexpected setting value | Check exported shell variables, which override `.env`. |

## 9. Folder layout

```text
ic_modules/
├── tests/
│   ├── __init__.py
│   ├── test_ICmodules_API.py
│   ├── test_case_detail.py
│   ├── test_clear.py
│   ├── test_edit_study_information.py
│   ├── test_open_in_new_tab.py
│   ├── test_search_for_anything.py
│   └── test_total_rows.py
├── test_data/
│   └── clear_dashboard_settings.json
├── .env.example
├── .env                  # Local credentials; ignored by Git
├── .venv/                # Local virtual environment, if created
├── ic_config.py             # URLs, timeouts and report paths
├── settings_loader.py    # Local settings and secret redaction
├── input_data.py         # Scenario configuration and payloads
├── ui_login.py           # Shared IC browser login
├── conftest.py           # Shared fixtures and report hooks
├── pytest.ini            # Test discovery and default CLI options
├── requirements.txt      # Shared Python dependencies
├── swagger_report.py     # HTTP capture and execution report
├── .local-state/         # Runtime counters and optional auth state
└── test-results/          # Generated reports and artifacts
```

Each module has its own configuration file:

| Module | Configuration file |
| --- | --- |
| IC modules | `ic_config.py` |
| Analytics | `Analytics/analytics_config.py` |
| ORM + ORU | `ORM+ORU Logic/orm_oru_config.json` |

Credentials and service domains stay in the shared `.env`; `.env.example` lists the keys.

## 10. Module configuration and behavior

### Authentication and shared tokens

All non-Auth0 UAT requests use the single `BEARER_TOKEN` line in `.env`, including
PHP/C# headers and both default/collaboration worklist query tokens. Separate
backend tokens and collaboration API token refresh are not used. Collaboration
email/password remain for browser login. Auth0 login/gateway requests keep their
own `LOGIN_PTC_003_AUTH_TOKEN` / `LOGIN_GATEWAY_AUTH_TOKEN` (or saved sessions),
and code exchange keeps its Auth0 code and PKCE verifier.

Password API login and IC browser login both use `IC_EMAIL` / `IC_PASSWORD`.
`SPLIT_COLLAB_EMAIL` / `SPLIT_COLLAB_PASSWORD` belong to the separate collaboration
UI account; there is no duplicate LOGIN_PASSWORD setting.

Request payload structures are defined in Python; `.env` contains no JSON payloads.
The Auth0 exchange payload lives in test_PTC_002_auth0_token, with credential values
read from AUTH0_CODE and AUTH0_CODE_VERIFIER. Unused legacy payload entries were removed.


### Case details (REF)

Case detail refresh scenarios REF_001–REF_015 are in `tests/test_case_detail.py`.
Run them from this folder with:

```bash
python -m pytest tests/test_case_detail.py -v
```

They compare PHP and C# case detail responses, check dashboard settings and OST
case-number retrieval, and verify status, patient/study information, instructions,
attachments, repeated reads and a nonexistent case. Set `CASE_DETAIL_*` values in
`.env` or the process environment to override the sample IDs and dashboard payload.
For REF_004, `CASE_DETAIL_OST_PATH_ID` configures the endpoint route and
`CASE_DETAIL_OST_BODY_CASE_NUMBER` configures its JSON body; the defaults match
the supplied request example. These tests require the existing `BEARER_TOKEN`;
they do not modify case data. REF_010 validates an explicit not-found message and
error envelope; the current C# API sends this envelope with HTTP 500, which the
test records in its report properties. REF_011–REF_013 check invalid case number,
missing PHP `user_id` and invalid dashboard settings. REF_014 verifies that both
case detail endpoints deny anonymous requests. REF_015 compares important fields
for an equivalent PHP/C# case.


### Worklist tab counts (WR)

Worklist tab-count scenarios WR_001–WR_010 are in `tests/test_total_rows.py`. Run them
from this folder with:

```bash
python -m pytest tests/test_total_rows.py -v
```

They compare Unassigned, Completed and all shared worklist counts, check an
empty-worklist IC, and verify missing-user behavior. The configured IC defaults
to user `4110`; set `WORKLIST_EMPTY_USER_ID` to a valid IC user with no cases to
run WR_004 (it skips if no empty-worklist user is configured). Set
`WORKLIST_NONEXISTENT_USER_ID` to override the numeric missing-user test ID.
Both APIs currently return HTTP 200 with all eight count fields set to zero for
an unknown numeric user ID. WR_006 checks missing-path routing responses;
WR_007 checks each backend's validation response to alphabetic IDs; WR_008
requires authentication; WR_009 compares all mapped fields; and WR_010 signs
into the IC UI and compares visible worklist tab badges with API counts. Set
`WORKLIST_UI_USER_ID` if the UI login does not correspond to
`WORKLIST_IC_USER_ID`. WR_010 needs configured `IC_EMAIL` and `IC_PASSWORD`.


### Worklist case search (WL)

Worklist case-search and dashboard-refresh checks WL_001–WL_012 are in
`tests/test_search_for_anything.py`. Run them from this folder with:

```bash
python -m pytest tests/test_search_for_anything.py -v
```

These scenarios retrieve PHP worklist rows for Unassigned, Ready to Assign,
Posted, In Progress and Completed, then query C# `get_cases` by case number.
The APIs may return different counts and field values, so the tests validate
their response structure and ensure C# only returns requested case numbers;
they do not require exact cross-API row or status parity. WL_006 verifies the
configured empty-worklist user (`WORKLIST_SEARCH_EMPTY_USER_ID`, default
`4323`); WL_007 validates all worklist APIs; WL_008 checks that C# lookup
results are from the requested case numbers. WL_009 records the visible
dashboard tab counts, reloads the browser page, and verifies that the same
counts remain. Set `WORKLIST_SEARCH_USER_ID` to select the API IC user and
`WORKLIST_SEARCH_UI_USER_ID` to select the UI account. The PHP list endpoint
streams Server-Sent Events, which the tests merge; C# lookups are sent in small
batches to avoid API truncation. WL_009 requires `IC_EMAIL` and `IC_PASSWORD`.
WL_011 verifies that a nonexistent C# case number returns no case records.
WL_012 checks that both APIs deny requests with missing and invalid
authentication.


### Dashboard settings (CLR)

Run `python -m pytest tests/test_clear.py -v`. CLR_001–CLR_015 update and read
back dashboard preferences, test validation/authentication and check isolation
between users. `CLEAR_CONFIG` contains the primary user, sorting inputs and second
user. Both configured users need existing dashboard preferences. CLR_006 uses the
browser and requires credentials matching the primary configured user. Tests
restore their captured settings snapshot after updates.

### Study information (STUDY)

Study information scenarios STUDY_001–STUDY_015 are in
`tests/test_edit_study_information.py`. Run them from this folder with:

```bash
python -m pytest tests/test_edit_study_information.py -v
```

Set case/study IDs in `input_data.py` under `STUDY_INFORMATION_CONFIG` (the
supplied defaults are case `2008557` and study `4896722`). Environment variables
or this folder's `.env` can override them using `STUDY_CASE_ID` and `STUDY_ID`.
The case must belong to the configured imaging center and remain Unassigned.
Sample field values are editable in `STUDY_VALUES` / `STUDY_SCENARIOS` in the
test file. These tests use the existing bearer token and case GET/PUT endpoints,
verify saved values with GET, preserve unrelated editable fields and verify that
other studies' study-level fields are unchanged. GET `clinical_data` is mapped to
PUT `clinical_details`; dosage, equipment and MRI values are read from the JSON
`custom_fields` keys `CONTRAST_DOSAGE`, `RADIATION_DOSAGE`, `EQUIPMENT_USED` and
`MRI_FIELD_STRENGTH`. State and custom fields are shared at case level.
Updates are retained. The empty-clinical-details
scenario verifies acceptance (clear/no-op) or validation rejection because a
specific empty-object policy has not been supplied.

STUDY_011 confirms the configured `nonexistent_case_id` fails GET before sending
its PUT. STUDY_012/013 use `validation_policy` in `STUDY_INFORMATION_CONFIG`:
`reject` requires validation rejection, `accept` requires exact saved values,
and the default `observe` records either result and checks persistence. Accepted
invalid inputs are restored after verification. STUDY_014 sends exactly `{}` and
checks all returned case/study fields for unintended changes (excluding the
generated viewer URL `arg`). STUDY_015 needs IC UI credentials and Chromium:
it saves unique reason/notes text, opens the real case page, verifies those values
are visible, and attaches a screenshot. Configure `study_ui.field_selectors` or
`study_ui.open_details_selector` if the deployment displays values in form fields
or behind an expandable panel. API tests do not require browser login.


### Open documents (OPEN)

Open-document tests OPEN_001–OPEN_006 and OPEN_008 are in `tests/test_open_in_new_tab.py`. From
this folder run `python -m pytest tests/test_open_in_new_tab.py -v -s --tb=short`.
Configure `OPEN_DOCUMENT_CONFIG` in `input_data.py`: the supplied getfilecontent
request uses the user-confirmed POST method with JSON `fileurl` (GET returned 405);
set `reference_location` to `query` if the
deployment expects a query parameter. `OPEN_PDF_URL`, `OPEN_NON_PDF_URL` and
`OPEN_CASE_ID` may override the document/case inputs through this suite's `.env`.
The non-PDF URL may be discovered from existing supported case attachments.
If the configured case has no suitable attachment, the tests search the first
100 same-account Unassigned worklist entries, checking up to 20 same-IC case
details within a 30-second search budget. Results are shared between OPEN_003/004;
limits and automatic discovery are configurable in `OPEN_DOCUMENT_CONFIG`.
Discovery filters the Docs column (`attachments`, configurable as
`discovery_docs_field`) to `Yes` and shuffles candidates before checking actual
attachments. A configured case returning the explicit `case not found` business
error falls back to discovery; authentication and other business errors still fail.
Tests check file signatures and compare returned bytes with an independent source
download when accessible. Private source storage returning 401/403 does not fail
the API test: the report explicitly records reduced verification coverage. Supply
`expected_sha256` hashes to verify exact file identity without public source access.
A JSON/base64 API response needs `base64_content_path`
configured to the actual encoded-file field. OPEN_004 uses the existing IC browser
login, verifies the attachment row's bound URL, clicks it, and requires a new tab
or download with matching bytes. Set `ui.open_in_new_tab_selector` if a preview
requires another click. Missing case attachments cause prerequisite skips; no
files are uploaded and no case fields are modified.
OPEN_004 captures document bytes through Playwright routing (`route.fetch` then
`route.fulfill` with the real upstream response) before forwarding them to the
browser. This avoids reading a response that Chromium has evicted from inspector
cache. Only requests referencing the selected document are captured; their bytes
must still match the independently obtained API content. Terminal progress messages
identify login, case opening, preview and new-tab verification steps.
Attachment heading selection uses the actual Angular-bound URL rather than an
exact display name, so renamed UI labels still select the correct file.
Inline blob/data documents (including those embedded in a new tab's iframe) are
also verified by hashing their actual bytes with Web Crypto and comparing against
the API file hash. This avoids depending on an extra network response for files
already loaded into a preview. Timeout diagnostics include tab schemes, download
count and captured response status/size without exposing document URLs.

OPEN_006 sends a malformed reference after a successful authenticated file
control. OPEN_008 uses a fresh context with no bearer token or cookies; protected
endpoints must deny access. Set `authentication_required=False` only for an
intentionally public endpoint, which skips that inapplicable precondition.
The suite contains seven cases in ascending order with original IDs retained.
OPEN_007, OPEN_009 and OPEN_010 were removed at the user's request.


### Split Case (SPLIT)

Split discovery is incremental: each scenario starts when its own equivalent PHP/C#
pair is found. Worklists and checked candidates are cached per account scope;
reserved source cases are excluded from subsequent tests, including after errors
or preview runs. SPLIT_MAX_CANDIDATES limits total inspected cases per scope across
the run. Suitable unused cached cases can still serve later scenarios after that
limit is reached. Scenarios execute in test order, so early tests can consume cases
that would also satisfy a later scenario.

Discovery prioritizes dashboard groups with matching status/prior counts to find
likely pairs sooner; all detailed equivalence checks still run. Each scenario's
discovery reads have a 20-second budget, including initial worklist requests, with
a maximum 10-second timeout per request. Both values are editable in input_data.py
as discovery_timeout_seconds and discovery_request_timeout_ms. An exceeded read
budget fails that scenario explicitly before its split POST; it does not mark
untested behavior as passed or silently skip it. These limits apply to discovery
network reads, not browser login, screenshot capture or complete test execution.


### Case instructions (INS)

Instruction tests retain submitted data and do not restore original instructions.
INS_003 checks accented Latin text: `Patient note: café, naïve, résumé — follow-up`.

Additional instruction scenarios INS_011–INS_023 are defined immediately below the
original INS_001–010 test in tests/test_ICmodules_API.py. Their sample text and special
inputs are in INSTRUCTION_EXTRA_INPUTS in that same test file; ic_config.py, .env and
input_data.py are unchanged. INS_013 skips until a documented character limit is
supplied. INS_014–016 skip until dedicated independent case IDs and actual workflow
statuses are supplied; INS_014 also requires verified IC-scoped authorization.
INS_022 runs simultaneous additions without a policy configuration. Required-data skips occur
before data selection/writes and do not consume ordinary Unassigned pairs.

All other new scenarios select independent cases through the shared pool, preserve
existing instruction collections where required, and leave submitted data in place.
INS_018 compares every returned unrelated case/study field after deleting seeded
instructions. INS_019 captures the real case-detail UI with existing entries retained.
INS_020/021 record and compare response structure. INS_022 uses two simultaneous HTTP sessions per backend case, preserves original
entries in both requests, verifies intact saved collections and compares PHP/C#
replacement/merge behavior without requiring the same nondeterministic winner. INS_011/012/021/023 compare observed acceptance or rejection. Accepted requests
must persist the complete submitted collection; an omitted Instruction may remain
absent or serialize as null. Rejected requests must preserve the original state.
INS_023 rejects partial persistence of a mixed collection. PHP/C# outcomes must agree.

UI instruction assertions accept the full displayed text or the configured truncated
summary; they still verify saved content and every modal row. Unrelated-field checks
normalize only the generated `arg` query parameter in study_viewer_link, keeping the
viewer host/path, other query values and all case fields protected. Failures list the
changed field paths instead of dumping the entire case. A changed prior description
continues to fail the unrelated-data check.
