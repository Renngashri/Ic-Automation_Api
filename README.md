# IC Modules API Tests

Pytest based API checks for the configured Imaging Center modules. The API URLs,
request details, and test cases are primarily defined in `config.json`.

## Run Delete Case tests

See [Delete.sh_README.md](Delete.sh_README.md) for the complete step-by-step setup and usage procedure. See [Automation_Runner_History.md](Automation_Runner_History.md) for the creation and execution history.

From the project root, run the Delete Case test module:

```bash
./script/Delete.sh
```

The runner executes `tests/test_Delete_case.py` and forwards optional pytest arguments:

```bash
./script/Delete.sh --collect-only -q
./script/Delete.sh -k DEL_001
./script/Delete.sh --swagger-html=reports/Delete_case.html
PYTHON_BIN=.venv/bin/python ./script/Delete.sh -k DEL_001
```

The module runners under `script/` enable live UAT requests automatically. Configure valid test data and credentials before running them.

## Run IC module tests

These runners load credentials from the project `.env` file where needed and
write the current consolidated Swagger-style report to
`reports/All_Modules.html`. Pass `--html=path/to/report.html` to copy it to an
additional location.

```bash
./script/Ic_resolve_issue.sh
./script/Merge_case.sh
./script/Search_Radiologist.sh
./script/Settings_Users.sh
./script/Unassign_case.sh
./script/Update_Physicians.sh
./script/View_Docs.sh
```

The Settings Users and Update Physicians runners enable their module-specific
`RUN_SETTINGS_USERS` and `RUN_UPDATE_PHYSICIANS` flags. Other pytest arguments
such as `-k CRI_001` can be passed through to the selected module runner.

You can also run pytest directly from this directory with `python3 -m pytest`;
it uses the same automatic discovery and consolidated report.

Live modules require `UAT_API_TOKEN` and any module-specific environment variables in `.env` or the shell environment.

## Merge Case case-number inputs

`script/Merge_case.sh` runs `MERGE_001`–`MERGE_005` from
`MERGE_TEST_CASES` in `config.json`. For each scenario, fill in its own
`parent_case_number` and `child_case_number` under `pairs`:

```json
"pairs": [
  {"parent_case_number": "<parent case number>", "child_case_number": "<child case number>"}
]
```

Use separate disposable, eligible cases for every pair; merge requests change
case state. The configured cases must be in the C#
Unassigned worklist for `MERGE_CONFIGURED_CONFIG.center_id`. The runner resolves
their case IDs from the worklist and confirms both numbers with the C# detail API.
It uses the cases' imaging center from their details for eligibility search and
skips pairs whose imaging centers differ.
The detail URL accepts an internal case ID, not a case number. Set
`UAT_API_TOKEN` and `UAT_DELETE_CSHARP_BASE_URL` in `.env`.

Merge scenarios call C# only. Setup GET calls are omitted from the report;
post-action verification calls are shown except for MERGE_004. MERGE_001 shows
only the search response message. `MERGE_002` and `MERGE_003` skip
before making a merge request if the C# detail APIs do not expose distinct
scan, attachment and report identities needed for verification. The older
POS/NEG merge configuration remains for legacy offline tests and is not
used by this runner.

## View Docs case-number inputs

In `config.json`, open `CONFIG` → `view_docs` → `test_cases` and set
`case_number` separately for each `DOC_...` scenario you want to run. Each
entry's `description` and `notes` explain the scenario and the required case.
For example:

```json
"DOC_001": {
  "description": "DOC_001 - Retrieve configured case details (Unassigned)",
  "notes": "DOC_001 - Enter a case number present in the Unassigned worklist. The worklist entry must include case_id.",
  "case_number": "2071829"
}
```

Change only the `case_number` value in the existing entry; keep its other
settings. Use the case number, not the internal case ID. Cases that are not
configured or do not meet the scenario's prerequisites are skipped with a reason.

## IC Resolve Issue case-number inputs

For `script/Ic_resolve_issue.sh`, enter a separate case number for each test in
`RESOLVE_ISSUE_SCENARIOS` in `config.json`. For example, update only the
`case_number` field of the existing `CRI_001` entry:

```json
"case_number": "2071829"
```

Use a Completed case with `critical_finding_published` sub-status for each
scenario except `CRI_008`, which requires `critical_finding_acknowledged`.
Successful resolve requests change case state, so provide separate eligible
cases. The test matches the case number in the Completed worklist, then checks
the returned case ID using the C# case detail API. The case detail URL accepts
an internal case ID, not a case number. Set `UAT_API_TOKEN`, `UAT_API_BASE_URL`,
and `UAT_RESOLVE_ISSUE_CSHARP_BASE_URL` in `.env` or the environment.

The runner sends resolve requests to C# only for these nine scenarios. Setup
GET requests are excluded from the report; post-action GET requests required by
the scenario are included. `CRI_008` reports a skip after checking the repeated
request and case state if no audit-record API is available to verify duplicates.

## Legacy Resolve Issue case-number inputs

For Resolve Issue, put case numbers (not internal case IDs) under
`LIVE_CASE_INPUTS.resolve_issue.case_numbers` in `config.json`. The test matches
each number in the completed worklist to get its internal ID, then calls the
C# case detail GET endpoint at `/case/{case_id}` to confirm the ID and case
number. PHP and C# resolve calls both use the ID returned by that GET. The GET
route requires an internal case ID in its path; it does not accept a case
number directly. Keep credentials in `.env` as `UAT_API_TOKEN` and
`UAT_BASE_URL`.

Each case number must be eligible for that scenario's initial worklist status.
Scenarios that run against both PHP and C# need two distinct case numbers, one
per API; CRI_002 numbers must also be Emergent or Urgent findings. CRI_006 needs
one case number, which CRI_009 reuses. CRI_008 needs acknowledged cases. Use
separate cases for state-changing scenarios such as CRI_001, CRI_002, and
CRI_003.

```json
"resolve_issue": {
  "case_numbers": {
    "CRI_001": [1234567, 1234568],
    "CRI_002": [1234569, 1234570],
    "CRI_003": [1234571, 1234572],
    "CRI_004": [1234573, 1234574],
    "CRI_005": [1234575, 1234576],
    "CRI_006": [1234577],
    "CRI_007": [1234578, 1234579],
    "CRI_008": [1234580, 1234581],
    "CRI_010": [1234582, 1234583],
    "CRI_011": [1234584, 1234585]
  }
}
```

Replace the example numbers with real eligible case numbers from your UAT
environment. Missing numbers or numbers absent from the expected worklist are
reported as skipped cases.

## Run Resolve Case tests

Resolve Case uses the case numbers you enter in
`RESOLVE_CASE_CONFIG.case_numbers_by_tc` in `config.json`; it does not pick
random cases. Enter a distinct, currently On Hold case number for each test
case ID you want to run. A missing entry skips only that test case. `RES_004`
takes an array of two case numbers. Each successful test
(RES_001, RES_002, RES_003, and RES_008) resolves its own configured case before
verifying its specific result. RES_005, RES_006, and RES_007 use separate guard
cases, which must remain On Hold.

```json
"case_numbers_by_tc": {
  "RES_001": 1234567,
  "RES_002": 1234568,
  "RES_003": 1234569,
  "RES_004": [1234570, 1234571],
  "RES_005": 1234572,
  "RES_006": 1234573,
  "RES_007": 1234574,
  "RES_008": 1234575
}
```

Use real, distinct case numbers from your UAT On Hold worklist. The descriptions
and test steps for each ID are in `RESOLVE_CASE_SCENARIOS` in `config.json`.
Configure `UAT_API_TOKEN`, `UAT_API_BASE_URL`, and
`UAT_RESOLVE_CSHARP_BASE_URL` in the project `.env` or shell environment, then
run:

```bash
./script/resolve_case.sh
```

The test reads the PHP On Hold worklist, matches your configured case numbers,
then calls the C# case detail GET using each worklist `case_id` and verifies the
returned case number and ID. The update endpoint accepts `case_number`, so the
resolve POST uses your configured case numbers; the mapped IDs are used for
case-detail and status verification. If no numbers are configured, or a number
is not currently On Hold, the live cases are skipped with the reason shown in
the HTML report. API assertion failures include the HTTP status and available
API message in the report. Tokens are read from the environment and redacted
from report URLs.

## Setup

From the project root, create and activate a virtual environment, then install
the test dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-test.txt
```

If creating the virtual environment fails because `venv` is unavailable, install
your operating system's Python venv package (for example, `python3-venv` on
Ubuntu or Debian), then retry.

## Run Settings Users tests

The tests are disabled by default. To run them, create a `.env` file in the
project root with these settings:

```dotenv
UAT_API_TOKEN=your_api_token
ANALYTICS_UAT_BASE_URL=https://your-analytics-uat-host
UAT_BASE_URL=https://your-uat-host
UAT_AUTH_SCHEME=Bearer
SETTINGS_USERS_TEST_EMAIL=your-test-user@example.com
```

`UAT_AUTH_SCHEME` defaults to `Bearer`. `SETTINGS_USERS_TEST_EMAIL` is optional
if test email addresses are configured in `config.json`. Keep `.env` private and
do not commit credentials.

Run this from the project root in Bash:

```bash
RUN_SETTINGS_USERS=1 python -m pytest tests/Settings_Users.py
```

Without the virtual environment activated, use `python3` instead of `python`:

```bash
RUN_SETTINGS_USERS=1 python3 -m pytest tests/Settings_Users.py
```

These are live API tests. Some cases add, edit, change the password of, or delete
users. Use a UAT environment and test accounts that are safe for those actions.

## Run without making live API calls

To check test collection without enabling live API requests, run:

```bash
python -m pytest --collect-only tests/Settings_Users.py
```

## Run Download New Reports tests

The download tests use `UAT_API_TOKEN` and optionally
`ANALYTICS_UAT_BASE_URL` from the environment. Authentication uses
`UAT_AUTH_SCHEME` (defaults to `Bearer`). Test inputs and endpoint paths are
configured under `download_reports` in `config.json`.

Run the C# Download New Reports tests from the project root:

```bash
./script/Download_NewReports.sh
```

The tests call only the C# API. Its returned `fileurl` is sent in an
authenticated `POST` to the configured `getfilecontent` endpoint to retrieve
the ZIP. Positive checks reuse the first response and downloaded file within a
test run. The suite contains C# validation scenarios only; PHP/C# comparison
scenarios have been removed. DNR_008 remains skipped because its workflow check
needs a worklist endpoint outside the configured download endpoints.

Filename metadata validation requires the service timezone and imaging-center
name to be set in `config.json` or in `.env` as
`DOWNLOAD_REPORTS_TIMEZONE` and `DOWNLOAD_REPORTS_IMAGING_CENTER_NAME`.
Invalid-case, invalid-report-type, and partial-failure cases
remain disabled until their exact API response contracts are confirmed.

## Dependencies

The Python test dependencies are listed in `requirements-test.txt`.

\\\\\test cards and API calls\\\\



update pytest code using given modifications below with hardcode free parameterized in config and authetication from env, u have to update this with existing tests




REVIEWED

Test modules with gaps
- [Assign_cases.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Assign_cases.py): 1, 3, 4, 6. Successful assignments have no cleanup; status checks allow any 2xx response, rejection checks are broad, and failed requests don’t compare record state before and after.
- [Resolve_Issue.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Resolve_Issue.py): 1, 2, 3, 4, 6. Successful resolutions aren’t restored; eligible cases can be selected randomly; expected status codes are often lists, and state checks vary by scenario.
- [Settings_Users.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Settings_Users.py): 1, 2, 3, 6. Some scenarios modify or delete existing users without restoring them; several scenarios choose randomly among configured users; response messages aren’t consistently checked against exact expected values.
- [Search_Radiologist.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Search_Radiologist.py): 2, 3, 6. Some scenarios randomly select radiologists, and exact business messages aren’t consistently asserted. The watchlist test does attempt cleanup in finally and verifies the result.
- [View_Docs.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/View_Docs.py): 2, 3, 6. Each DOC scenario uses its own case_number in CONFIG.view_docs.test_cases. The configured worklist resolves it to case_id, then the C# case detail API verifies both identifiers before the document API runs. Missing cases or required attachments are skipped with a reason. Setup GET calls are omitted from the report.
- [Analytics.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Analytics.py): 3, 6. It checks configured status ranges and optionally valid JSON, but doesn’t consistently assert business response codes and messages.
- [Download_NewReports.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Download_NewReports.py): 3, 6. Success checks accept any 2xx response, and the unauthenticated check accepts a status-code list. These tests are read-only and include a workflow-state comparison.
- [Update_Physicians.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Update_Physicians.py): 3, 6. It has cleanup via a pytest finalizer, records case and study IDs, and checks state preservation, but exact response-message assertions are incomplete.

### Reassign Case inputs and report

`tests/test_Reassign_Case.py` uses only C# APIs and explicit case numbers from `LIVE_CASE_INPUTS.reassign` in `config.json`; it has no random case selection or Playwright flow. Enter the numbers under their test case IDs, for example: `"REASSIGN_001": {"case_numbers": [20262857]}`. `REASSIGN_001` takes one Posted case number, `REASSIGN_002` takes two, and negative tests that need a real case require their own number. Leave the list empty when no case is configured; the test is skipped with a reason. `REASSIGN_003` and `REASSIGN_004` verify successful results from `REASSIGN_001` and `REASSIGN_002`.

`tests/test_unassign_case.py` selects eligible cases from the configured RTA or Unassigned worklists. Selection is randomized and avoids reusing a case within the run. PHP-only scenarios continue to call PHP and validate its response and resulting state. Scenarios that used to compare PHP and C# now call C# only and assert the C# response and state; no PHP request or parity assertion is included in those reports. Multiple-case scenarios select three cases and send one request per case because neither API has a configured bulk endpoint. UI-only scenarios remain skipped in the API-only run.

For each configured number, the runner calls the C# case detail endpoint `/docpanel-platformworkspace-api/api/v2/case/{case_number}` to resolve `case_id`, then sends the C# reassignment request. Setup GETs are omitted from the report; GETs used to verify state after an action are shown. C# request parameters, HTTP status, response body, and assertion failure reason are included. The token is read from `UAT_API_TOKEN` in the project `.env` file or environment.




PROBLEM SOLVING:   what is the solution for?

### Delete Case

Configure explicit case pairs in `DELETE_CASE_INPUTS` in `config.json`. Each
scenario needs its own verified disposable PHP and C# IDs; the two services
share a case store. The example IDs are disabled until `disposable` is set to
`True`. Use keys such as `DEL_021_success`, `DEL_021_error`, and
`DEL_024_GET`, `DEL_024_POST`, `DEL_024_PUT` for variants. `DEL_023` needs
three pairs; `DEL_004` requires no case. Invalid-ID and authentication tests
need valid guard cases so the post-request check can confirm they remain unchanged.

The Delete Case test reads `Ic-Automation_Api/.env`: use `UAT_API_TOKEN` for
both PHP and C# API requests. Do not put tokens in the case configuration. From the
`Ic-Automation_Api` directory, run:

```bash
"$HOME/.venvs/ic-modules-api-testing/bin/python" -m pytest tests/test_Delete_case.py --run-live -v --tb=short --swagger-html=reports/Delete_case.html
```

Live tests delete configured UAT cases. Select a scenario with `-k DEL_001`
when only that scenario has configured inputs.
Expanded live-run report results show the API,
full URL, HTTP method and status, redacted request inputs, API messages, and
response body. Authentication values and token query parameters are redacted.
Future `test_*.py` modules discovered by this pytest project use the same
per-file report plugin; call `capture_response(request.node, response, backend)`
for each received API response to include its request and response details.
The legacy project report also captures mocked HTTP exchanges in offline
Delete Case checks, including endpoint URL, redacted headers, status, and response.
The report is written to `Ic-Automation_Api/reports/Delete_case.html` when
`--swagger-html=reports/Delete_case.html` is used.

Delete Case scenarios use the IDs configured in `DELETE_CASE_INPUTS`. Each
scenario sends one DELETE per backend, then uses a case-detail GET to verify the
resulting state. There is no pre-request GET or repeat DELETE. Worklists do not
select cases.


DELETE CASE

python3 -m pytest tests/test_Delete_case.py -v --tb=short

The Delete case live run uses these 11 scenarios for both APIs:

#	Scenario	What it checks
1	DEL_001	Delete a valid Unassigned case
2	DEL_002	Delete a Ready to Assign case
3	DEL_003	Delete an already deleted case
4	DEL_004	Missing case ID
5	DEL_005	String case ID
6	DEL_006	Negative case ID
7	DEL_007	Zero case ID
8	DEL_008	Decimal case ID
9	DEL_009	Very large case ID
10	DEL_010	Missing authorization
11	DEL_011	Invalid token
Each listed test exercises both APIs using distinct configured case IDs where needed.


cd Ic-Automation_Api
python3 -m pytest tests/test_Delete_case.py -v --tb=short


cd "/home/docpanel/Automation/Semaa/API Testing/IC/Ic-Automation_Api"
python3 -m pytest 'tests/test_Delete_case.py::test_delete_case[DEL_001-unassigned]' -v --tb=short



cd Ic-Automation_Api
python3 -m pytest tests/test_Analytics.py


can u display only "AssertionError: " part under 'Failure details' in html report always? update it

update the html report with display only "AssertionError: " part under 'Failure details' always? update it.


~/Automation/Semaa/API Testing/IC/Ic-Automation_Api$ python3 -m pytest -v -s --run-live tests/test_Delete_case.py


./script/Analytics.sh
./script/Assign_cases.sh

./script/case_type.sh
./script/Settings_Users.sh
./script/Download_NewReports.sh



docpanel@docpanel-standardpc:~/Automation/Semaa/API Testing/IC$ cd Ic-Automation_Api/
docpanel@docpanel-standardpc:~/Automation/Semaa/API Testing/IC/Ic-Automation_Api$ cd script/
docpanel@docpanel-standardpc:~/Automation/Semaa/API Testing/IC/Ic-Automation_Api/script$ ./Assign_cases.sh


Yes, mostly. The Resolve Issue module in [test_Resolve_Issue.py (line 671)](/home/docpanel/Automation/Semaa/API Testing/IC/Ic-Automation_Api/tests/test_Resolve_Issue.py:671) implements scenarios corresponding to your CRI_001–CRI_009, including PHP/C# resolution, status checks, invalid requests, missing authentication, and repeat resolution.
There’s a config mismatch to be aware of: RESOLVE_ISSUE_SCENARIOS in [config.json (line 9641)](/home/docpanel/Automation/Semaa/API Testing/IC/Ic-Automation_Api/config.json:9641) doesn’t match that test module’s scenarios—the first four entries describe finding cases in the Completed worklist. The test code’s scenario descriptions are under a separate CONFIG.test_cases section.


DEL_003-க்கு DEL_001-ல் பயன்படுத்தாத தனி, ஏற்கெனவே deleted ஆன pair கொடுங்கள். DEL_005–DEL_011-க்கு delete ஆகாத valid guard cases கொடுங்கள்.{
  "headers": {
    "Accept": "application/json",
    "Authorization": "[REDACTED]"
  },
  "query_parameters": {},
  "test_context": {
    "path_parameters": {
      "case_id": 20263296
    },
    "Case_id": 20263296
  },
  "Case_id": 20263296
}






naan manuala config la caseno separate ah ovoru tc kum kodupen nee get api 'https://analytics-uat.docpanel.com/docpanel-platformworkspace-api/api/v2/case/20262857' vachu config la iruka case no oda caseid eduthu api la run panu, reportla correct aana api calls, parameterized inputs like case_id,... actual response varanum, tc-no, tc-description num meaningful la irukanum.

suppose case illana skip aganum, correct skip reason(s) podu and fail agura cases ku api assertion correct reason(s) ah podu then update pani report la display panu

suppose api comparison irunthal php api ah exclude panitu C# api enpoints matum run panu C# api oda actual response ah display panu,

intha test cases than use panriya.          configla anthantha tc-no ku correctana description note  tc-no starting layea podu

Random case selection workflow ku use panina old tcs parameterized inputs ellam configa la irunthu safe ah remove panu

suppose api comparison irunthal php and c# comparison la, php api ah ignore panitu reportla yum omit panidu, assertion c# validaton ku matum podu, comparison pannave koodathu, C# api oda actual response message ah display panu,

php api matum ulla tcs exclude panaatha, assertion php api validation ku podu, php api oda actual response message ah display panu,. get api calls matum reportla display pannakudathu ,omit panu(tcs la after action verification mention pani irunthal matum get api calls ah reportla display panu)
