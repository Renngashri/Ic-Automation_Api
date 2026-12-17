# IC Modules — Setup and Test Execution

This standalone pytest suite compares DocPanel IC PHP/C# APIs and checks related
browser workflows: login, Move to RTA, Split Case, case instructions, study
information, case details, worklist counts/search, document opening and dashboard
settings. Each suite keeps its Python tests, configuration and inputs directly in
its suite folder. ORM/ORU offline regression tests and fixtures are directly in
`ORM_ORU_test/`.

HTTP report capture is explicit: integration tests use
`pytest.mark.usefixtures("capture_swagger_http")`. Offline unit tests omit it.
The shared pytest support module uses Requests-only, metadata-only capture for
Analytics API tests.

## 1. Prerequisites

- Python 3 with `pip` and `venv` available.
- Network access to the configured DocPanel environment.
- Valid test-account credentials and API tokens for the scenarios being run.
- Chromium installed through Playwright for tests using a browser.

The commands below use Linux/macOS Bash and run from the `API_Automation` folder.
On this machine, open a terminal and enter:

```bash
cd "/home/docpanel/Playwright Automation/API_Automation"
python3 --version
python3 -m pip --version
```

On another machine, replace that path with your checkout's `API_Automation` path.

## 2. Create and activate a virtual environment

### First-time setup: create a local environment

Run this once from `API_Automation`:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

Your terminal normally shows `(.venv)` after activation. Confirm the interpreter:

```bash
python -c "import sys; print(sys.executable)"
```

For this local setup, the path should end in `API_Automation/.venv/bin/python`.

### Existing parent-project environment

This workspace also has an environment at `../.venv`. To reuse it, activate it
instead of creating a new local environment:

```bash
source ../.venv/bin/activate
```

Choose either the local environment or the parent environment for a terminal
session. The remaining commands use `python` from whichever environment you activated.
The test suite still reads configuration from `API_Automation/.env`.

### Every time you open a new terminal

```bash
cd "/home/docpanel/Playwright Automation/API_Automation"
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

`requirements.txt` is shared by `IC_modules_API_tests/`, `Analytics_test/` and `ORM_ORU_test/`.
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
ORM/ORU workflows. All three suites use `API_Automation/.env`; the shared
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

Fill in your own values in `API_Automation/.env`:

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
see the module notes below and the setting names in `IC_modules_API_tests/input_data.py`.

Set imaging-center/user IDs, case/study IDs, payloads and selection rules in
`IC_modules_API_tests/input_data.py` or the documented environment overrides. Dashboard settings
inputs are in `CLEAR_CONFIG` and `SUPPLIED_SETTINGS` inside
`IC_modules_API_tests/test_clear.py`.

The suite loads its own `.env`; you do not need to source it in the shell.
Exported environment variables override values in `.env`. Credentials and local
reports are ignored by Git.

## 5. Check setup without running tests

From `API_Automation` with the environment activated:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts --collect-only -q
```

This checks test discovery and imports without executing test bodies or updating
the HTML report. Missing credentials or test data can still cause failures or
skips during actual execution.

## 6. Run tests

Run every command below from `API_Automation`, with the virtual environment active.
Some scenarios create cases or retain case/instruction/study updates. Select
suitable test accounts and data before running those scenarios.

### Run the complete suite

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts
```

For terminal progress and shorter failure messages:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts -v -s --tb=short
```

### Run one test file

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_total_rows.py -v -s --tb=short
```

### Analytics API tests

Analytics test files and their configuration/input files are in
`Analytics_test/`. Configure the imaging-center ID, search values, dashboards
and date filters in `Analytics_test/analytics_config.json`. Set a valid
`BEARER_TOKEN` and the Analytics/export `*_DOMAIN` values in the shared `.env`;
each domain must contain only the scheme and host.

Set `ANALYTICS_SEARCH_TYPE` to `case_number` or `accession_number`, and provide
comma-separated `ANALYTICS_SEARCH_VALUE` values. If that value is blank, the
accession checker reads the matching list from `ANALYTICS_SEARCH_VALUES` in
`Analytics_test/analytics_config.json`. It fails when a requested value
is missing from all dashboards and is not classified as No DICOM by the ORM
fallback.

For Export Worklist, select `uploaded_date`, `study_date`, or `reported_date`.
Date ranges can be `today`, `yesterday`, `last_two_days`, `last_seven_days`,
`last_week`, `last_month`, or `custom`; custom ranges use
`EXPORT_WORKLIST_FROM_DATE` and `EXPORT_WORKLIST_TO_DATE` in `MM/DD/YYYY`
format. Set each dashboard in `EXPORT_WORKLIST_DASHBOARDS` to `True` or
`False`.

Run Analytics tests from the `API_Automation` root:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/Analytics_result/artifacts Analytics_test -s
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/Analytics_result/artifacts Analytics_test/accession_checker.py -s
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/Analytics_result/artifacts Analytics_test/export_worklist.py -s
```

Reports are stored in the shared `test-results/` directory; Analytics has its
own `test-results/Analytics_result/report.html`. The accession checker report
contains case summaries grouped by dashboard status and No DICOM. Treat its
identifiers as sensitive.
The Export Worklist tab includes each dashboard's request URL, query parameters,
HTTP status and redacted response body, including unsuccessful API responses.
It also shows consolidated case counts for the selected export dashboards and
date filters. The total sums exported rows across dashboards; failed or skipped
requests show unavailable counts rather than zero.
Offline export helper checks run normally but do not appear in the live report.

### Case-assignment API scenarios

Run the case-assignment scenarios with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/assign_case.py -v -s
```

ASN_005, ASN_006, ASN_009–ASN_013 and ASN_016 send assignment requests to the
UAT API. Set `ASSIGN_CASE_CASE_NUMBER` in `IC_modules_API_tests/ic_config.json` to one or more
comma-separated case numbers, in preference order (for example
`'1234567,1234568,1234569'`). The tests fetch the Ready To Assign list, match
only those configured case numbers, and build each assignment payload from the
matching case details. They never select a random case. If the assignment API
returns a missing/required-field validation error, the test tries the next
configured case; other errors are reported normally. Accepted requests can
change case state;
confirm the case, radiologist and UAT account are suitable. Run one mutating
assignment scenario at a time because one configured case is reserved after
the first assignment scenario in a pytest run. An explicit API rejection for an
unavailable, already-assigned, or missing-PMT case skips with that reason;
other API errors still fail. ASN_007
selects a body part returned by PHP and adds it to a copy of the assignment
case data. ASN_009 submits the first read-type ID returned by PHP as the C#
assignment `service_type`. ASN_010 uses the selected case's patient ID returned
by the case-detail API. No assignment read-back API was provided, so accepted
TAT/due-date persistence cannot be independently verified by these scenarios.
ASN_011–ASN_013 verify rejected assignment inputs, ASN_014 checks invalid
previous-case requests, and ASN_015 verifies an unauthenticated assignment is
denied. ASN_016 reads case status before and after assignment and is skipped
when the case is not Ready To Assign or the API reports an eligibility
requirement such as a missing valid PMT code.

### Add Time API scenarios

Run the Add Time scenarios with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_addtime.py -v -s
```

TAT_001–TAT_003 send one- and five-hour requests and verify the
refreshed Posted worklist. TAT_004–TAT_013 cover nonexistent/missing case IDs,
missing/null/nonnumeric/negative/zero/decimal TAT values, unauthenticated
access, and persisted worklist TAT. Valid and boundary-value POST requests can
change case data, and tests are enabled by default in the test file. Set
`ADD_TIME_TESTS_ENABLED=false` to skip them. Configure comma-separated Posted
case numbers in `ADD_TIME_CASE_NUMBER` in `IC_modules_API_tests/ic_config.json`. The tests GET
`/case/imaging_center/posted/{user_id}`, resolve configured case numbers to
case IDs, and use cases in the configured order (not randomly); the dashboard
user defaults to `4159` and can be overridden with `ADD_TIME_POSTED_USER_ID`.
The configured list should contain at least seven distinct cases for all
case-level scenarios.

The tests verify that rejected or no-op requests do not change worklist TAT
fields, and that accepted updates are visible after a fresh worklist request.
Zero and decimal behavior is checked against the observed API response and
worklist state. Check the target cases before and after running; Add Time
requests persist changes.

### Set Priority API scenarios

Run the SetPriority scenarios with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_setpriority.py -v -s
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
PRI_014 refreshes the Completed dashboard and checks that the selected case
shows `set_priority=1`. The unauthorized-user scenario was removed.
The tests require `BEARER_TOKEN`; `SET_PRIORITY_NONEXISTENT_CASE_ID` can
override the nonexistent-ID value.

### Report-data API scenarios

Run the report comparison scenarios with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_viewreport.py -v -s
```

RPT_001–RPT_005 retrieve report data for case `2044622` from the PHP and C#
APIs, compare normalized content, identifiers and statuses, and check required
fields, supported value types and null handling. RPT_006 retrieves a completed
case report; RPT_007 checks nonexistent case numbers; and RPT_010–RPT_011
verify missing and invalid authentication. RPT_008 and RPT_009 test missing
and nonnumeric case numbers against the C# API only. The
case numbers can be overridden with `REPORT_CASE_NUMBER`,
`REPORT_COMPLETED_CASE_NUMBER` and `REPORT_NONEXISTENT_CASE_NUMBER`. Auth and
validation scenarios make read-only GET requests. These tests use
`BEARER_TOKEN` for authenticated requests.

### Download-all-reports API scenarios

Run the download comparison scenarios with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_downloadallreports.py -v -s
```

DLR_001–DLR_005 verify that both APIs return download URLs for one Completed
case and for cases `2015462,2015488`. The returned URLs are saved as `.url.txt`
files in `/home/docpanel/Downloads/Download All reports`; the tests do not
request those URLs or download/open ZIP files. DLR_007–DLR_012 verify that
invalid/missing case numbers and an invalid imaging-center
ID do not return a download URL or ZIP response. DLR_011 checks that requests
without authentication are denied. DLR_012 checks that each direct API response body is greater than zero bytes,
validates `Content-Length` when present, and records each backend's response
size. The API currently returns a JSON envelope containing the report URL;
DLR_012 measures that API response, not the ZIP file, and does not request the
returned S3 URLs. DLR_007 reads `DOWNLOAD_ALL_REPORTS_INVALID_CASE_NUMBER`
directly from `IC_modules_API_tests/ic_config.json`. Supply one positive numeric
case number confirmed not to exist; no case is discovered from a dashboard and
no random number is generated. Missing/invalid input or a number also configured
as a valid case fails that test before its download request. Both
backends use the same configured negative input.
For negative cases, HTTP 200 with an empty `download_reports_url` is accepted
as the API's no-download response; the test also rejects any ZIP body.
The no-report-data use case has been removed; existing testcase IDs are retained.
Other values can be overridden with `DOWNLOAD_ALL_REPORTS_USER_ID`,
`DOWNLOAD_ALL_REPORTS_SINGLE_CASE_NUMBER`,
`DOWNLOAD_ALL_REPORTS_CASE_NUMBERS`,
`DOWNLOAD_ALL_REPORTS_INVALID_USER_ID`. These are authenticated GET requests
and require `BEARER_TOKEN`.

### Case TAT-hour settings

Run the PHP/C# settings comparison scenarios with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_turnaroundtme.py -v -rs
```

TAT_001–TAT_005, TAT_007, and TAT_010–TAT_012 cover retrieval,
PHP/C# value/schema/count comparisons, repeat-request consistency,
unauthenticated and invalid-token access,
and rejection of unsupported POST requests. Requests use `BEARER_TOKEN`
except TAT_010–TAT_011.

The configured range/precision, isolated empty-configuration, and weekday/weekend
use cases have been removed. Existing test IDs are retained; no special range limits or
empty-environment endpoints are required.

TAT_013 verifies the Posted **Due In** update through the API, using `BEARER_TOKEN`:

1. Set `CASE_TAT_CASE_NUMBER` in `IC_modules_API_tests/ic_config.json` to one
   Posted case number. GET `/case/imaging_center/posted/{user_id}` and resolve
   that exact configured number with a usable `due_date1` deadline (`due_date`
   is the fallback). No random selection or substitution is performed.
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
changes. Missing/invalid configuration, an unavailable configured Posted case,
or absence of its deadline fails the test before the Add Time POST;
invalid deadlines, a rejected update, missing readback, an unchanged deadline or
lost persistence fail. Report evidence includes selected IDs, payload, deadline
field and before/after/refreshed values.
The case-detail endpoint does not expose these Due In values in the inspected
responses, so this scenario uses the Posted endpoint for readback. Run it with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_turnaroundtme.py -k TAT_013 -v -s --tb=short
```

### Cancel-addendum API scenarios

Run the cancellation scenarios with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_canceladdendum.py -v -s
```

These scenarios issue state-changing POST requests and are enabled by default
in the test file. Set `CANCEL_ADDENDUM_TESTS_ENABLED=false` in `.env` or the
process environment to skip them. Review the selected cases before running.
Configure at least six completed case numbers with pending addenda in
`CANCEL_ADDENDUM_PENDING_CASE_NUMBERS` and at least four completed case
numbers without a pending addendum in
`CANCEL_ADDENDUM_COMPLETED_CASE_NUMBERS` in `IC_modules_API_tests/ic_config.json`.
Use case numbers shown as “Addendum Request Pending” for the pending list and
“Addendum Request Completed” for the completed list. The detail APIs do not
reliably expose addendum-request status, so the configured dashboard lists are
the source of that classification; preflight verifies that cases are completed
and resolves IDs but does not skip based on conflicting detail fields.
The C# case-details GET API `/ost/case_details/{case_number}` resolves each
configured case number to its case ID; the tests then send that ID to the PHP
and C# cancellation APIs. No clinical-dashboard or worklist API is called.
Case numbers are used in configured order. The pending list supplies
distinct cases to CAN_001–CAN_003; the completed list supplies separate cases
to CAN_004–CAN_005. Both backends' cases are preflighted before any cancellation
request. CAN_003 verifies its cases remain Completed after cancellation.
Response comparison ignores optional success
envelope wording and treats empty object/list content as equivalent.
CAN_005 uses separate PHP and C# cases from the configured completed list.
Set `CANCEL_ADDENDUM_NONEXISTENT_CASE_ID` in `IC_modules_API_tests/ic_config.json` to a positive
numeric case ID confirmed nonexistent by both case-details APIs. CAN_006
checks this configured ID once before submitting it; CAN_011 uses a configured
real case ID for the unauthenticated request. Explicit “Addendum Request
Addendum-request state is selected from the configured dashboard lists rather
than inferred from historical request fields in case detail. The module uses
`BEARER_TOKEN` and
defaults the PHP detail-request user ID to `4110`; override it with
`CANCEL_ADDENDUM_PHP_USER_ID`. CAN_007–CAN_010 send missing,
null, nonnumeric, and empty request inputs and assert both APIs reject them.
CAN_006 verifies the configured nonexistent ID with case-detail GET requests;
CAN_011 verifies authentication rejection using a configured existing case.

### Addendum-request API scenarios

Run the addendum-request scenarios with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_requestaddendum.py -v -s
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
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_addradiologists.py -v -s
```

RADP_001–RADP_005 cover adding a valid radiologist with empty and non-empty
reasons, verifying assignment through case details, and adding the radiologist
to multiple Posted cases. The tests use the documented `radiologist_id`, `host`
and `reason` request body and do not send `paymentType`. They are enabled by
default, and can be skipped with `ADD_RADIOLOGIST_TESTS_ENABLED=false`
because successful PUT requests update live case assignments. When enabled,
the module fetches case IDs from the Posted dashboard API
`/case/imaging_center/posted/{user_id}` using `BEARER_TOKEN` and the
configured `ADD_RADIOLOGIST_POSTED_USER_ID` (defaults to `4159`). Set the
comma-separated list of Posted case numbers in `ADD_RADIOLOGIST_CASE_NUMBER`
in `IC_modules_API_tests/ic_config.json`; the GET response is matched by case number to resolve each
case ID before the API tests run. The list is used in the configured order,
not randomly. Each positive scenario tries remaining cases when one is no longer
Posted or the API says it is already assigned, and successful cases are not
reused by later scenarios. It needs at least six eligible distinct cases for
the complete positive scenario set. Case status and assignment checks use the
Marketplace detail endpoint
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
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_hold_case.py -v -s
```

Configure comma-separated, unique Ready To Assign case numbers in
`IC_modules_API_tests/input_data.py` under `HOLD_CONFIG["case_numbers"]`, or set
`HOLD_CASE_NUMBERS` in `.env`. The tests use configured numbers in order and
verify each is still in Ready To Assign before sending it. The full suite needs
nine eligible cases because successful hold scenarios move cases to On Hold.
HOLD_005 checks case-detail status and HOLD_014–HOLD_015 verify refreshed
worklists. HOLD_006–HOLD_013 send invalid or unauthenticated requests and
require an explicit rejection. These tests require `BEARER_TOKEN`; user and
comment settings can be overridden with `HOLD_IC_USER_ID`, `HOLD_RTA_USER_ID`
and `HOLD_COMMENTS`.

### Modality dropdown API scenarios

Run the modality-list scenarios with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_modality_dropdown.py -v -s
```

The module checks PHP worklist and DICOM modality lists, the C# DICOM list,
code/description consistency, duplicate codes, refresh stability, invalid and
missing PHP `type` behavior, and authentication rejection.

### State dropdown API scenarios

Run the state-list scenarios with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_statedropdown.py -v -s
```

STATE_001–STATE_007 compare PHP and C# USA state data; STATE_008 checks another
country (defaults to `CAN`); STATE_009–STATE_012 cover invalid, missing, empty,
and numeric country values; STATE_013 checks unauthenticated access; and
STATE_014 compares response ordering. Override `STATE_OTHER_COUNTRY` if a
different supported country code is needed. The tests require `BEARER_TOKEN`.

### IC test data and skipped scenarios

Run IC Python files one at a time using the usual pytest command. The shared
`test-results/ic_modules_API_results/report.html` keeps the latest result of each
executed test across modules. Rerunning a test replaces its displayed result;
other test results remain. Exact previous reports and individual execution
reports are retained with unique filenames under `ic_modules_API_results/history/`.
Execution timestamps are included in each test's saved evidence.

IC test results distinguish unavailable test data from API defects. Missing or
invalid case-number inputs, configured cases absent from the required dashboard,
insufficient fresh cases, and missing required priors/scans/attachments cause a
`SKIPPED` result before the action. The HTML report includes a **Skip reason**
with the configured case/dashboard or required resource details; add `-rs` to
pytest commands to display reasons in the terminal.

HTTP/API errors, malformed responses, backend contract mismatches, failed updates,
and incorrect readback or cleanup remain failures/errors. A missing case during
post-update verification is a failure, not an unavailable-input skip.

### Body-part API scenarios

Run the body-part scenarios with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_bodypart.py -v -s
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
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_readtype.py -v -s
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
| Login API | `IC_modules_API_tests/test_login_api.py` |
| Move to RTA | `IC_modules_API_tests/test_move_to_rta.py` |
| Split Case | `IC_modules_API_tests/test_split_case.py` |
| Case instructions | `IC_modules_API_tests/test_case_instructions.py` |
| Attachments | `IC_modules_API_tests/test_documents.py` |
| Case details and refresh | `IC_modules_API_tests/test_case_detail.py` |
| Case hold status | `IC_modules_API_tests/test_hold_case.py` |
| Body-part API | `IC_modules_API_tests/test_bodypart.py` |
| Read-type API | `IC_modules_API_tests/test_readtype.py` |
| Modality dropdown | `IC_modules_API_tests/test_modality_dropdown.py` |
| State dropdown | `IC_modules_API_tests/test_statedropdown.py` |
| Dashboard settings and clearing | `IC_modules_API_tests/test_clear.py` |
| Edit study information | `IC_modules_API_tests/test_edit_study_information.py` |
| Open documents in a new tab | `IC_modules_API_tests/test_open_in_new_tab.py` |
| Worklist case search | `IC_modules_API_tests/test_search_for_anything.py` |
| Worklist tab counts | `IC_modules_API_tests/test_total_rows.py` |

Replace the file path in the command with the module you want to run.

### Select scenarios by name or ID

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_login_api.py -v
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_move_to_rta.py -v
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_split_case.py -v
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_case_instructions.py -v
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_documents.py -v
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_total_rows.py -k WR_001 -v
```

Move to RTA is API-only: it does not open a browser, log in through the UI,
or collect UI screenshots. Worklist checks use the list APIs.

Move to RTA uses only `MOVE_TO_RTA_CASE_NUMBERS` from
`IC_modules_API_tests/ic_config.json`. Set it to unique, positive case numbers
that are currently Unassigned in the configured imaging center. The suite
matches those exact numbers against the Unassigned API list and uses their API
case IDs in config order: PHP cases first, then C# cases for each selected
scenario. Each backend/scenario needs fresh cases because successful requests
change case status. The 12 API scenarios (`RTA_001`–`RTA_004` and
`RTA_006`–`RTA_013`) need 32 numbers. The DB-only `RTA_005` scenario is removed.
Unavailable, duplicate, malformed, wrong-center, or non-Unassigned configured
cases are not replaced; scenarios that lack their configured cases are skipped.
No additional cases are selected from the worklist; there is no random selection,
case reuse, or fallback.

To run one named test directly:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_total_rows.py::test_WR_001_refresh_unassigned_tab_count -v
```

To preview Split Case selections without issuing split POST requests:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_split_case.py --split-select-only -v -s
```

### Show the browser during UI tests

Browser tests run headless by default. On a desktop, add `--headed`:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_open_in_new_tab.py --headed -v -s
```

### Run without activating the environment

For a local environment:

```bash
.venv/bin/python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_total_rows.py -v
```

For the existing parent environment:

```bash
../.venv/bin/python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_total_rows.py -v
```

## 7. View reports and artifacts

- Report chooser: `test-results/report.html`.
- IC Modules API: `test-results/ic_modules_API_results/report.html`.
- Analytics: `test-results/Analytics_result/report.html`.
- ORM/ORU workflows: `test-results/ORM_oru_results/report.html` (Case Create, ORM, ORU tabs).
  Every run refreshes all three tabs with that stage's requests, responses and validation results.
  Stage outcomes are independent: a later ORU failure does not mark successful case creation as failed.
  Disabled stages show SKIPPED; stages blocked before execution show NOT RUN. Submitted requests
  awaiting validation show ACCEPTED. Timestamped HTML/Excel history is retained in `history/`.
  Open only `ORM_oru_results/report.html`; supporting files and logs stay under `history/`.
  ORM/ORU offline pytest evidence is saved in `.report-checks/orm_oru.html`.
- Each suite updates its own report and preserves the other two. Offline report
  checks are saved separately in `.report-checks/report.html`, outside `test-results/`.
- Each test Python file in the selected suite has its own tab, including files
  that were not executed. Unexecuted tabs show zero results and an explicit
  message; totals include only results from the current run. Helper files such
  as `input_data.py` and `ui_login.py` are not report tabs.
- Playwright artifacts: the selected suite folder’s `artifacts/` directory; offline checks use `.report-checks/artifacts/`.
- Screenshots captured by individual tests appear in the report where supported.

On Linux, open the report after execution:

```bash
xdg-open test-results/report.html
```

You can also open any suite HTML file directly in a browser. Collection-only
checks leave existing reports intact. A missing suite report starts with its file
tabs and zero executed results until that suite runs. Standalone ORM/ORU workflow
runs retain their timestamped HTML and Excel reports and refresh the matching tab in
`test-results/ORM_oru_results/report.html`. Only the three suite folders are created
inside `test-results/`; artifacts are kept inside their suite folder.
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
| Invalid `BASE_URL` during collection | Set a valid origin such as `https://uat.docpanel.com` in this suite folder's `.env`. |
| HTTP 401/403 or authentication failure | Check the selected account, token validity and applicable Auth0 credentials. |
| Test skipped for missing credentials/data | Read the skip reason; supply the required setting or eligible test data. Use `-rs` to list skip reasons. |
| Test file not found | Run from `API_Automation` and use the `IC_modules_API_tests/` prefix. |
| Unexpected setting value | Check exported shell variables, which override `.env`. |

## 9. Folder layout

```text
API_Automation/
├── README.md               # Common setup and guide for all three suites
├── requirements.txt        # Shared Python dependencies
├── IC_modules_API_tests/
│   ├── ic_modules_api_support.py
│   ├── test_login_api.py
│   ├── test_move_to_rta.py
│   ├── test_split_case.py
│   ├── test_case_instructions.py
│   ├── test_documents.py
│   ├── test_case_detail.py
│   ├── test_clear.py
│   ├── test_edit_study_information.py
│   ├── test_open_in_new_tab.py
│   ├── test_search_for_anything.py
│   ├── test_total_rows.py
│   ├── ic_config.json
│   ├── input_data.py
│   └── ui_login.py
├── Analytics_test/
│   ├── accession_checker.py
│   ├── export_worklist.py
│   ├── analytics_config.json
├── ORM_ORU_test/
│   ├── case_create.py
│   ├── orm_workflow.py
│   ├── oru_workflow.py
│   ├── orm_oru_config.json
│   └── Offline regression checks embedded in these three Python files
├── .env.example
├── .env                  # Local credentials; ignored by Git
├── .venv/                # Local virtual environment, if created
├── settings_loader.py    # Local settings and secret redaction
├── swagger_report.py     # Pytest fixtures, HTTP capture and execution report
├── .local-state/         # Runtime counters and optional auth state
└── test-results/          # Generated reports and artifacts
```

Each module has its own configuration file:

| Module | Configuration file |
| --- | --- |
| IC modules | `IC_modules_API_tests/ic_config.json` |
| Analytics | `Analytics_test/analytics_config.json` |
| ORM + ORU | `ORM_ORU_test/orm_oru_config.json` |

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

Case detail refresh scenarios REF_001–REF_015 are in `IC_modules_API_tests/test_case_detail.py`.
Run them from this folder with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_case_detail.py -v
```

They compare PHP and C# case detail responses, check dashboard settings and OST
case-number retrieval, and verify patient/study information, instructions,
attachments, repeated reads and a nonexistent case. Set `CASE_DETAIL_CASE_NUMBER`
in `IC_modules_API_tests/ic_config.json`; the tests resolve that case number through the C# OST GET API
and use the returned case ID for both PHP and C# detail GET requests. Other
`CASE_DETAIL_*` values in `.env` or the process environment configure negative
validation requests and dashboard settings. These tests require the existing `BEARER_TOKEN`;
they do not modify case data. REF_010 validates an explicit not-found message and
error envelope; the current C# API sends this envelope with HTTP 500, which the
test records in its report properties. That known C# 500 is allowed only for
this not-found check and must include the explicit case-not-found envelope.
Attachments are optional case data: an empty attachment list is valid, and
PHP/C# responses are still compared. REF_011–REF_013 check invalid case number,
missing PHP `user_id` and invalid dashboard settings. REF_014 verifies that both
case detail endpoints deny anonymous requests. REF_015 compares important fields
for an equivalent PHP/C# case.


### Worklist tab counts (WR)

Worklist tab-count scenarios WR_001–WR_010 are in `IC_modules_API_tests/test_total_rows.py`. Run them
from this folder with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_total_rows.py -v
```

They compare Unassigned, Completed and all shared worklist counts and verify
missing-user behavior. The configured IC defaults to user `4110`. The
empty-worklist use case has been removed; existing testcase IDs are retained. Set
`WORKLIST_NONEXISTENT_USER_ID` to override the numeric missing-user test ID.
Both APIs currently return HTTP 200 with all eight count fields set to zero for
an unknown numeric user ID. WR_006 checks missing-path routing responses;
WR_007 checks each backend's validation response to alphabetic IDs; WR_008
requires authentication; WR_009 compares all mapped fields; and WR_010 compares all PHP/C# counts on initial and refreshed API reads.
The suite uses API request contexts and the common `BEARER_TOKEN` only; no
browser, UI login, UI credentials, or screenshots are required.


### Worklist case search (WL)

Worklist case-search and dashboard-refresh checks WL_001–WL_012 are in
`IC_modules_API_tests/test_search_for_anything.py`. Run them from this folder with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_search_for_anything.py -v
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

Run `python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_clear.py -v`. CLR_001–CLR_015 update and read
back dashboard preferences, test validation/authentication and check isolation
between users. `CLEAR_CONFIG` contains the primary user, sorting inputs and second
user. Both configured users need existing dashboard preferences. CLR_006 uses the
browser and requires credentials matching the primary configured user. Tests
restore their captured settings snapshot after updates.

### Study information (STUDY)

Study information scenarios STUDY_001–STUDY_015 are in
`IC_modules_API_tests/test_edit_study_information.py`. Run them from this folder with:

```bash
python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_edit_study_information.py -v
```

Set only the case number in `IC_modules_API_tests/input_data.py` under `STUDY_INFORMATION_CONFIG`
or this folder's `.env` as `STUDY_CASE_NUMBER`. The test resolves the case ID
through the OST case-details API, then reads the case and selects the lowest
numeric study ID returned for that case. The case must belong to the configured
imaging center and remain Unassigned.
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
generated viewer URL `arg`). STUDY_015 verifies updated reason/notes through the
case GET API after saving them. No browser login is required for these scenarios.


### Open documents (OPEN)

Open-document tests OPEN_001–OPEN_006 and OPEN_008 are in `IC_modules_API_tests/test_open_in_new_tab.py`. From
this folder run `python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ic_modules_API_results/artifacts IC_modules_API_tests/test_open_in_new_tab.py -v -s --tb=short`.
Configure `OPEN_DOCUMENT_CONFIG` in `IC_modules_API_tests/input_data.py`: the supplied getfilecontent
request uses the user-confirmed POST method with JSON `fileurl` (GET returned 405);
set `reference_location` to `query` if the
deployment expects a query parameter. `OPEN_PDF_URL`, `OPEN_NON_PDF_URL` and
`OPEN_DOCUMENT_CASE_NUMBER` in `IC_modules_API_tests/ic_config.json` selects the case for attachment lookup.
For OPEN_003/004, the configured case number is searched in the Unassigned
dashboard GET response first, then in Ready to Assign if it is absent. The matched
case ID is used to retrieve attachments and validate the document through
`getfilecontent`; no IC UI login is performed. No random worklist case discovery is performed. OPEN_003 skips when the
case has no supported non-PDF attachment and no `OPEN_NON_PDF_URL` is supplied;
OPEN_004 requires an attachment on the configured case.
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

POS-17–POS-20 verify authentication success, HTTP status, response body, and
success messages using the actual PHP/C# split responses captured by POS-01.
They perform no separate source-case discovery or split requests. When selected
alone, they execute POS-01 once using its configured pair and share those results.
No dedicated `SPLIT_CASE_NUMBERS` entries are required for POS-17–POS-20.
A shared split failure is reported and is not retried. Authentication success
is checked against the split endpoint's successful response contract.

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

Instruction tests retain submitted data and do not restore original user instructions.
Original `InstructionType: System` audit entries are explicitly retained in each
update payload, including preparation, empty/missing/null input, and deletion.
Delete scenarios clear user instructions while preserving System history. Checks
require the exact history entries and user instruction contents; only audit-row
placement is normalized, while user instruction order remains significant.
Missing, changed, or duplicated audit records still fail validation.
INS_003 checks accented Latin text: `Patient note: café, naïve, résumé — follow-up`.

Additional instruction scenarios INS_011–INS_023 are in
IC_modules_API_tests/test_case_instructions.py, alongside the INS_001–010 tests.
`CASE_INSTRUCTION_CASE_NUMBERS` in `IC_modules_API_tests/ic_config.json` is the
only source of case numbers for this suite. Provide a comma-separated list such
as `"2072500,2072502"`. Each number is resolved individually through
`/ost/case_details/{case_number}`; the worklist is not searched and no random
replacement is selected. Cases may come from Unassigned, Ready to Assign,
Posted, In Progress, or Completed, but must belong to the configured imaging
center. Selected scenarios consume the configured list in numeric scenario
order, two distinct case numbers per ordinary scenario (PHP first, then C#).
The 19 included scenarios need 38 distinct configured case numbers.
Malformed, duplicate, insufficient, or unavailable configured data skips the
tests that need the case fixture before their writes; API contract or persistence
mismatches fail.
The tests verify that instruction edits preserve each case's original status.

This suite makes API requests only, including persistence checks; it does not
log in through the UI or capture browser screenshots. Sample text and special
inputs are in `INSTRUCTION_EXTRA_INPUTS` in `test_case_instructions.py`.
The suite contains 19 scenarios. The character-limit and other-imaging-center
scenarios (INS_013/014) are not included: instruction length has no configured
maximum, and cross-center access is outside this suite. Completed and In Progress
cases can have instructions added or edited, so no workflow-restriction
scenarios are included. INS_022 runs simultaneous additions.

All other new scenarios use independent configured cases, preserve
existing instruction collections where required, and leave submitted data in place.
INS_018 compares every returned unrelated case/study field after deleting seeded
instructions. INS_019 verifies persisted instructions through the API with existing entries retained.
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


### Report tabs by Python file

All pytest reports produced by `swagger_report` use source-file tabs across
`IC_modules_API_tests`, `Analytics_test`, and `ORM_ORU_test`. The first tab,
**All modules**, shows every reported test. Each executed Python file gets a tab
with its test count; for Analytics these include **Accession Checker** and
**Export Worklist**. Parametrized cases and test classes stay under their source
file. New Python files are grouped automatically.

Click a tab to show only that file's test results and update Total, Passed,
Failed, Error, and Skipped counts. Search and status filters apply within the
selected tab; the summary counts describe the whole selected file. Overall Run
Timing continues to describe the entire run. Request/response details and saved
evidence remain available. Tabs scroll horizontally and support arrow, Home,
and End keys. Reports remain standalone HTML and work offline.

## ORM/ORU Workflow Guide

1. Files and first-time setup
----------------------------
Keep these files together:
  case_create.py       Shared configuration, DICOM/case APIs, routing, private logging and HTML reports.
  orm_workflow.py      ORM API, matched-state setting and ORM field assertions.
  oru_workflow.py      ORU API, PDF validation and display_name assertion.
  orm_oru_config.json  Paths, non-URL API settings, report payload and workflow input rows.
  Offline regression checks are embedded in these three workflow Python files.
All workflow code, configuration and inputs are directly in this folder.

Open the terminal in this folder:
  cd "/home/docpanel/Playwright Automation/API_Automation/ORM_ORU_test"

Install Python dependencies:
  python -m pip install -r ../requirements.txt

For PDFBASE64 ORU reports, install pdfinfo if it is not already available:
  sudo apt-get install poppler-utils
  pdfinfo -v

Source DICOM files must be present under the configured modality folders for
new-case rows. Existing-only input does not require local source DICOM files,
but orm_oru_config.json must still contain the required configuration keys.

The shared `requirements.txt`, `.env` and `.env.example` live in the
`API_Automation` root, alongside the three suite folders.
Keep the raw API token in the shared ../.env:
  BEARER_TOKEN=YOUR_VALID_TOKEN
For new setups, run cp -n ../.env.example ../.env and supply a valid token without the
Bearer prefix. The application loads this file automatically on Windows/Linux,
regardless of the terminal's current folder. No export command is required.
An existing BEARER_TOKEN process environment value takes precedence over .env.
Missing or blank tokens stop startup with a clear error. orm_oru_config.json api.token
is no longer read. .env is ignored by Git; do not share or commit its contents.

Only the service domains (scheme + hostname) are loaded from .env:
  ANALYTICS_DOMAIN=https://analytics-uat.docpanel.com
  MIDDLEWARE_DOMAIN=https://middleware-2022.readsforrads.com
  DOCPANEL_DOMAIN=https://uat.docpanel.com
Do not include endpoint paths, query strings or credentials in these values.
Endpoint paths are defined in case_create.py and appended automatically.
All three domains are required. Process environment values override .env.
Missing or invalid domains stop startup before API calls. Restart the Python
process after editing .env. The example template uses example.invalid hosts;
replace them for new setups. orm_oru_config.json no longer supplies service URLs.

2. Run commands
---------------
Run ONE entrypoint for an execution:

  Case entrypoint:
    python3 case_create.py

  ORM entrypoint / combined ORM + ORU execution:
    python3 orm_workflow.py

  ORU entrypoint:
    python3 oru_workflow.py

All three entrypoints process the same `workflow_input` rows in
`orm_oru_config.json`. Running all three commands processes the same input
three times. Choose one command for the desired run.

Equivalent direct-script commands:
  python3 case_create.py
  python3 orm_workflow.py
  python3 oru_workflow.py

Offline regression tests only (no live APIs), from the API_Automation root:
  python3 -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/ORM_oru_results/artifacts -q ORM_ORU_test

Workflow reports and generated outputs use the shared folder:
  ../test-results/ORM_oru_results/

To run CASE CREATION ONLY, leave both `HL7_Order` and `oru_check` blank/null
in the `workflow_input` rows in `orm_oru_config.json`, then run the case
entrypoint. To run only ORM or only ORU, enable that field and leave the other
blank/null, as described below.

3. `workflow_input` rows and execution conditions
---------------------------------------------
Each object in the `workflow_input` array has these required keys:
  Patient_MRN, Patient_Name, Patient_Accession, HL7_Order, oru_check

Patient_MRN, Patient_Name and Patient_Accession are required for every row.
MRN and accession are strings. The first report in the ORU payload
uses that row's PatientMrn, AccessionNumber and PatientName. ORM names and
identifiers also use the configured values. No patient identifier is hardcoded.

Timing values are case-insensitive:
  Before        Send the enabled integration before DICOM upload/case creation.
  After         Upload/verify DICOM, create the case, then send the integration.
  Simultaneous  Upload/verify DICOM, then submit case creation and enabled
                simultaneous integrations concurrently.
  Existing      Reuse the existing case; send only integrations marked Existing.
  blank/null    Skip the corresponding integration.

Blank, whitespace, null, None, NaN and empty skip the corresponding API.
Explicit "No ORM" / "No ORU" are supported. In a non-Existing row,
oru_check="same as hl7" copies the HL7 timing. A blank oru_check does not copy it.

Example (replace sample patient identifiers before a live run):
```json
{
  "workflow_input": [
    {
      "Patient_MRN": "NEW_MRN_1",
      "Patient_Name": "Patient One",
      "Patient_Accession": "NEW_ACC_1",
      "HL7_Order": "Before",
      "oru_check": "Before"
    },
    {
      "Patient_MRN": "NEW_MRN_2",
      "Patient_Name": "Patient Two",
      "Patient_Accession": "NEW_ACC_2",
      "HL7_Order": "After",
      "oru_check": ""
    }
  ]
}
```

When neither column contains Existing:
- Both blank/null: create a case only.
- HL7_Order enabled and oru_check blank: create a case plus ORM.
- HL7_Order blank and oru_check enabled: create a case plus ORU.
- Both enabled: create a case plus both integrations, using each column's
  independent Before/After/Simultaneous timing.

When either column contains Existing:
- Only columns explicitly containing Existing send an API request.
- Existing / Existing sends ORM + ORU to the existing case.
- Existing / blank sends ORM only; blank / Existing sends ORU only.
- Before/After/Simultaneous or other values in the other column are ignored.
  For example Before / Existing sends ORU only and does not create a case.
- Routing lookup must find exactly one primary matching the CSV MRN + accession.
  Missing or ambiguous matches fail the row; no fallback case is created.
- No anonymization, source-folder reading, DICOM upload, upload verification,
  create-case request or anonymized-folder cleanup is performed.
- Existing ORM study UID/date/modality/sex come from the matched routing primary.
- The CSV patient name is used for the outgoing request; it need not equal
  the name already stored in the existing case.
- orm_matched_state settings and dashboard assertions are skipped. A posted,
  assigned or unassigned status does not itself cause a wait/failure.
- Enabled ORM field checks and ORU display_name checks still run.

Optional keys on each workflow input object:
  Anonymized Condition
    Selects DICOM physician name/phone inclusion. Default: name & number.
    Examples: name, number, name & number, none.
  HL7_Order Condition
    Selects ORM referring-physician name/phone/email inclusion.
    Default: name & number & email. Examples: name, number, email,
    name & number, name & email, number & email, name & number & email, none.
    This column selects physician fields; use HL7_Order blank to skip ORM.
  Anonymized DICOM Gender Value
    Blank/empty/(blank) preserves the original DICOM PatientSex.
    Other strings are used as supplied, including nonstandard test values.
These DICOM-specific columns do not anonymize an Existing case.

4. orm_oru_config.json reference
---------------------------
Use valid JSON: double-quoted keys/strings, lowercase true/false, no comments.
The file is loaded from the Python files' directory. Restart the command after
changing values. Relative paths in `paths` are resolved from that directory.
Patient and execution inputs are configured as objects in the `workflow_input`
array.

paths
  Sample_studies_path
    Root directory containing modality folders, for example Studies Folder/CT.
    Required key; its directory must exist for new-case rows.
  Anonymized_studies_targetpath
    Destination for generated copies. Required key; used only for new-case rows.
  OUTPUT_RESULT_PATH
    Directory for fresh HTML/Excel reports and the logs subdirectory.

api
  Credentials are stored in .env as BEARER_TOKEN, not in this JSON file.
  ic_id
    Image-center/user ID for case creation and case-detail query parameters.
    Example: 4110. Keep the center IDs consistent across the configuration.
  Service domains are configured in .env; endpoint paths are in case_create.py.

anonymized_study_physician
  ReferringPhysicianName
    Physician name written to new anonymized DICOM studies when selected.
  ReferringPhysicianPhoneNumber
    Physician telephone written to new anonymized studies when selected.

orm_order_physician
  ReferringPhysicianName
    ORM ReferringDoctorGivenName when name inclusion is selected.
  ReferringDoctorFamilyName
    ORM ReferringDoctorFamilyName when name inclusion is selected.
    Persisted physician_name is compared as FamilyName GivenName.
  ReferringPhysicianPhoneNumber
    ORM ReferringDoctorPhoneNumber when phone inclusion is selected.
  ReferringPhysicianEmail
    ORM ReferringDoctorEmail when email inclusion is selected.
A legacy physician object is accepted as fallback if either specific physician
section is absent. The CSV physician conditions decide which configured values
are included; they are separate from the HL7_Order timing/Existing selector.

dicom
  AVAILABLE_MODALITIES
    Required nonempty list of permitted source subfolder names.
    Current example: ["CT", "DX", "PET", "MR", "SR"].
  DEFAULT_MODALITY
    RANDOM chooses among configured modalities whose folders exist.
    A specific name, such as CT, selects that modality's source folder.
    The selected folder must contain usable DICOM files.
  MAX_UPLOAD_WORKERS
    Concurrent DICOM upload worker count. Current setting: 16; default: 5.

runtime
  REQUEST_TIMEOUT
    General HTTP request timeout in seconds. Default/current setting: 180.
  DELETE_ANONYMIZED_FOLDER_AFTER_SUCCESS
    true deletes generated copies after successful rows. Failed copies remain
    for investigation. Original source studies are never deleted.
  REQUIRE_HL7_SUCCESS
    true requires a positive application acknowledgement for ORM submissions.
    Case-detail field validation remains a separate step.
  CASE_DETAILS_EXCEL
    Legacy summary filename used by legacy helpers; never deleted at startup.
    Main execution reports use fresh timestamped filenames instead.
  HL7_CASE_DETAILS_EXCEL (optional compatibility alias)
    Takes precedence over CASE_DETAILS_EXCEL for the legacy summary path.
  MOVE_TO_RTA_ONLY_AFTER_HL7_SUCCESS
    Legacy compatibility setting. It does not move cases to RTA and does not
    control the current matched-state dashboard assertion. No RTA move is sent.

Additional optional runtime keys and defaults:
  DCM4CHEE_VERIFY_TIMEOUT: 600
    Per-request timeout for DICOM archive verification, in seconds.
  DCM4CHEE_VERIFY_RETRIES: 6
    Maximum DICOM verification attempts.
  DCM4CHEE_VERIFY_WAIT_SECONDS: 10
    Base retry delay for DICOM verification; delay grows with attempt number.
  POST_UPLOAD_STUDY_SETTLE_SECONDS: 5
    Wait after upload before checking archive visibility.
These DICOM settings do not control ORM/ORU case-detail polling.

hl7
  HL7_METHOD
    HTTP method for ORM. Use POST for the current endpoint.
  HL7_CONTENT_TYPE
    Current value: application/json.
  ImageCenterId
    Image-center ID included in ORM and matched-state settings payloads.
    Keep it consistent with api.ic_id.
  orm_matched_state
    0 or 1. This is the only configurable option for the matched-state API.
    New-case ORM flow: 0 expects Ready to Assign; 1 expects Unassigned.
    Existing rows skip this setting and its dashboard assertion.
  CASE_CREATION_VERSION
    Legacy compatibility key. Current code uses the V1 path selection and
    HL7_V1_REQUEST_URL; changing this key does not enable a V2 implementation.

report
  REPORT_METHOD
    HTTP method; POST for the current endpoint.
  REPORT_CONTENT_TYPE
    Current value: application/json.
  ImageCenterId
    Compatibility center setting loaded by the module. The current report
    request uses the center ID inside REPORT_PAYLOAD.Reports[].ImageCenterId;
    keep both values consistent.
  REPORT_PAYLOAD
    JSON object with a nonempty Reports list. The first report's PatientMrn,
    AccessionNumber and PatientName are overwritten from the current workflow input row.
    Other report template fields are sent as configured. If there are several
    report entries, identifiers after the first are not automatically replaced.

REPORT_PAYLOAD.Reports[] fields in the current template:
  DocumentUniqueId   Report/document identifier; supplied to the ORU API.
  FileDescription    Report label, for example SAMPLE; used in display_name.
  PatientMrn         First report gets the CSV Patient_MRN value.
  AccessionNumber    First report gets the CSV Patient_Accession value.
  PatientName        Added/replaced on the first report using CSV Patient_Name.
  StudyDateTime      Study timestamp supplied to ORU, as configured.
  ImageCenterName    Image-center name supplied to ORU.
  ImageCenterId      Image-center ID supplied to ORU.
  DateTime           Report timestamp supplied to ORU, as configured.
  Status             Report status, for example Draft.
  ContentType        PDFBASE64 for the current PDF report template.
  Content            Complete PDF encoded as Base64. Validation checks Base64,
                     PDF header/end marker and pdfinfo before posting.

5. Values defined in code rather than orm_oru_config.json
-----------------------------------------------------
orm_oru_config.json has no validation section. These are defined in Python:
  case_create.py:
    MRN routing payload,
    existing-case selection and VALIDATION_SETTINGS.
  orm_workflow.py:
    Fixed orm_delay_time="", payload values such as
    procedure/reason/notes/insurance/custom fields, and comparison mappings.
  oru_workflow.py:
    ORU attachment path, generated display_name comparison format, and
    current-day system-local-to-UTC date range for job-status reads.

Routing lookup:
  POST <ROUTING_URL built from domain + path>
  Body: {"search_by": "mrn", "search_value": <current workflow input Patient_MRN>}
  New-case verification selects content[].primary for the known case number.
  Existing discovery selects exactly one primary matching MRN + accession.
  Only the selected primary.case_id is used; IDs from priors are not selected.

Case-detail read:
  GET <CASE_DETAILS_URL_TEMPLATE built from domain + path>
  Query parameters:
    user_id=<api.ic_id>&viewer_local_accelerator=undefined&prior=true

Matched-state setting, NEW-CASE ORM rows only:
  POST <ORM_MATCHED_STATE_URL built from domain + path>
  Body:
    {"img_center_id": "4110", "orm_matched_state": <config 0 or 1>, "orm_delay_time": ""}
  The center ID comes from hl7.ImageCenterId. The setting is applied once before
  case/DICOM/order work if any new-case row enables ORM. A settings failure
  stops setup and creates a failure report. The applied center setting remains
  in effect after the run. In a mixed CSV, Existing rows skip the assertion
  even if the run applied a setting for new-case rows.

6. Case-detail and dashboard assertions
---------------------------------------
Expected values come from the actual outgoing ORM/ORU payload for each row.
Only the requested fields are validated; unrelated blank fields are ignored.

ORM fields (paths relative to the GET response's data object):
  study.requested_procedure                      -> RequestProcedure
  clinical_context.clinical_data.reason_for_study -> ReasonForStudy
  clinical_context.clinical_notes                 -> Notes
  clinical_context.insurance                     -> InsurancePlanId/Type
  clinical_context.custom_fields.CONTRAST_DOSAGE  -> CustomFields.CONTRAST_DOSAGE
  clinical_context.custom_fields.RADIATION_DOSAGE -> CustomFields.RADIATION_DOSAGE
  clinical_context.custom_fields.EQUIPMENT_USED  -> CustomFields.EQUIPMENT_USED
  requesting_physician[].physician_name           -> FamilyName GivenName
  study.requested_procedure_code                  -> RequestProcedureCode
  facility.state                                 -> PerformedState
  patient.patient_contactno                      -> PhoneNumber

Insurance is decoded from JSON if necessary. One plan must match the sent
PlanId and PlanName; PolicyNumber is checked only when a nonblank value was
sent. Additional response properties are ignored. Physician phone/email/source
are not part of the field comparison. A requested field missing or mismatching
the sent value fails validation. Numeric/string scalar serialization and
surrounding whitespace are normalized; content differences are not ignored.

ORU checks data.documents.tech_notes[].display_name against:
  {FileDescription}   {study.modality_group} {study.description} {Mon-DD-YYYY}.pdf
Example:
  SAMPLE   XRAY Chest X-Ray Nov-30-2026.pdf
The date comes from the case study_date, not the report template's DateTime.
Every sent report needs a matching display_name. Other attachment metadata
fields are not asserted. Blank/null oru_check skips this validation.

Dashboard checks for NEW-CASE ORM rows:
  orm_matched_state=0 -> routing primary.status must be readytoassign.
  orm_matched_state=1 -> routing primary.status must be unassigned.
Spaces/underscores/case in Ready to Assign are normalized.
Existing rows skip both matched-state settings and dashboard assertions;
posted status alone will not cause an Existing row to wait or fail.

Validation polling is defined in case_create.py -> VALIDATION_SETTINGS:
  MAX_ATTEMPTS: 60
  WAIT_SECONDS: 5
  TIMEOUT_SECONDS: 300
Only routing/case-detail reads are retried; ORM and ORU are not resent.
The time budget is checked between calls; an in-flight HTTP request uses its
own request timeout. Empty ORU attachments are reported as pending while
polling continues. The row passes only after all enabled assertions match.
API HTTP 200/queued acceptance alone does not prove persisted updates.
ORU Job Status is read from the Admin Filter API for the current system-local day.
The submitted POST job ID and CSV MRN must match one ORUPUSH job. SUCCESS is
required alongside enabled case-field/display_name assertions. Pending jobs
are refreshed within the same polling window; explicit failed/cancelled jobs
fail immediately. A matching display_name does not validate downloaded PDF bytes.

7. Output files and retention
-----------------------------
New runs never delete previous HTML/Excel reports, update-only JSON files,
temporary files, or the configured legacy summary. Existing reports remain
available even when a later run fails during setup or processing. No automatic
report retention limit is applied; archive or remove older reports manually
when no longer needed. This report policy does not change DICOM-folder cleanup.

Fresh filenames contain a timestamp and a random run ID so runs with identical
clock readings use separate files:
  case_execution_results_<timestamp>_<run_id>.html and .xlsx
  orm_execution_results_<timestamp>_<run_id>.html and .xlsx
  oru_execution_results_<timestamp>_<run_id>.html and .xlsx
Both outputs are saved after every completed row. Report paths are returned by the workflow; the terminal shows metadata-only
progress. A failed row normally does not stop later rows. Invalid input/source
configuration or a failed initial matched-state settings call stops setup.

Open the HTML file in a browser. It includes:
- Overall and per-case PASS/FAIL status, MRN, case mode and timing.
- Expandable Swagger-style GET/POST request/response panels.
- Actual HTTP status, timestamp, elapsed time, headers and JSON payloads.
- Field, ORU display-name and dashboard validation results and diagnostics.
- Case/MRN/endpoint/response search, PASS/FAIL filter and expand/collapse buttons.
The HTML works offline. Authorization/credential values are redacted; PDF
Base64 content is replaced with its length. DICOM upload bodies are omitted from both the
API logs and the HTML. Shared settings evidence is displayed for each
applicable new-case row even though it was sent once for the run.

Logs remain under OUTPUT_RESULT_PATH/logs:
  test_hl7_order_flow_<timestamp>.log
  hl7_order_api_responses_<timestamp>.jsonl

Persistent .log and API .jsonl output contains allowlisted operational metadata
only: UTC timestamp, severity/event/stage (main log), HTTP method, status code,
and elapsed seconds when available. Patient details, MRNs, accession/study/case
identifiers, URLs/query strings, file paths, headers, request/response bodies,
PDF/Base64 content, exception messages and tracebacks are never serialized by
these log writers. Console logging and progress messages use the same policy; DICOM progress bars
show counts without folder names or study identifiers. Detailed free-text
logging is intentionally omitted, including messages from library loggers that
reach these handlers. HTML/Excel reports still contain patient/workflow evidence;
they are separate report artifacts and are not anonymized by this log policy.

8. Troubleshooting
-------------------
Invalid Payload from routing:
  Routing requires search_by=mrn and the CSV MRN as search_value. The code uses
  this body. Rejected routing payloads fail immediately rather than retrying.

ORU attachment pending / actual display names empty:
  The report was accepted but is not visible yet. Polling allows up to the
  configured code-level time budget. Expired polling reports the latest error.

Dashboard mismatch / posted status:
  Existing rows skip dashboard checks. For a new-case row, confirm the current
  hl7.orm_matched_state and inspect routing primary.status in the HTML/logs.

Existing lookup has zero or multiple matches:
  Verify the CSV MRN and accession identify one existing primary. The workflow
  does not create a replacement case in Existing mode.

PDF validation failed:
  Check Content is complete valid PDF Base64 and pdfinfo is installed.

Report cannot be written:
  Check output-folder permissions and free disk space. Previous reports are
  retained and never removed to make room for a new run.

Source modality folder missing or empty:
  Match DEFAULT_MODALITY/AVAILABLE_MODALITIES to actual source folders/files.
  Existing-only rows do not need those source directories on disk.

Authentication failure:
  Update BEARER_TOKEN in .env (or the overriding process environment).

To change request values such as procedure, notes or custom dosage, edit the
ORM payload in orm_workflow.py. To change PDF/report content, edit
report.REPORT_PAYLOAD in orm_oru_config.json. To select patient/flow conditions,
edit the `workflow_input` array in orm_oru_config.json. To select the new-case dashboard preference, change only
hl7.orm_matched_state to 0 or 1.

9. ORU job status from Admin Filter
-----------------------------------
After an ORU submission, the workflow reads:
  GET <ORU_JOB_FILTER_URL built from domain + path>
  DestinationGuid=all&JobStatus=all&JobType=orupush
  FromDate=<current system-local day at 00:00:00 converted to UTC>
  ToDate=<current system-local day at 23:59:59 converted to UTC>
The endpoint requires Bearer authentication using the configured token.
ORU_JOB_FILTER_URL combines MIDDLEWARE_DOMAIN from .env with its path in
case_create.py; date logic is in oru_workflow.py.

Example for November 30, 2026 when the system timezone is Asia/Kolkata:
  FromDate=2026-11-29 18:30:00
  ToDate=2026-11-30 18:29:59
The date and timezone follow the system automatically; the example dates and
India timezone are not hardcoded. Job checked-at timestamps use system local time.

The API returns content[] entries containing patientMRN, jobid, jobtype,
jobstatus and creationdate. Matching uses `workflow_input` Patient_MRN plus the jobId
returned by that row's ORU POST, so an older successful job for the same MRN
cannot satisfy the current submission. If the POST has no job ID, exactly one
ORUPUSH job for that MRN must be returned; ambiguous results are not guessed.
If a submitted job is not returned in the current-day results, the report says
NOT FOUND and polling continues, rather than using another job's status.

HTML/Excel ORU Job Status now contains the actual returned status (e.g. SUCCESS,
PROCESSING or FAILED), with ORU Job Checked At, ORU Job Status Response and
ORU Job Check Error for diagnostics. The Admin Filter HTTP request/response
also appears in the Swagger-style HTML. PENDING LOOKUP is a temporary state
before the first successful job lookup, not a claim of final success.
Job lookup runs only for enabled, submitted ORU requests. Blank/null oru_check
skips both the ORU request and its job lookup. Existing mode also receives job
status checks while still skipping matched-state/dashboard assertions.


### Login-only Auth0 refresh

`IC_modules_API_tests/test_login_api.py` supports optional automatic Auth0 token
refresh. Set `LOGIN_AUTH0_DOMAIN` (the tenant/custom domain, without a path),
`LOGIN_AUTH0_CLIENT_ID`, and `LOGIN_AUTH0_REFRESH_TOKEN` in the private `.env`.
Set `LOGIN_AUTH0_CLIENT_SECRET` only when required by that application's client
type. The refresh token must already be issued for the intended account, app,
and API audience; the app must support the refresh-token grant.

The login suite requests one access token per test session and uses it for
PTC_003/007/008/009. Rotated refresh tokens are saved in the ignored,
permission-restricted `.local-state/login-auth0-refresh.sqlite3`; changing the
configured refresh token starts a new rotation chain. Concurrent refreshes are
serialized. No common `BEARER_TOKEN` or other suite's authentication is changed.
With no refresh settings, existing explicit login-token/storage settings apply.
PTC_002 still tests the authorization-code exchange and requires a fresh code
and matching verifier; refreshing a token does not exercise that use case.
A valid access token also does not guarantee gateway cookie-session creation;
PTC_008 still reports 401 if the gateway requires a separate application session.
