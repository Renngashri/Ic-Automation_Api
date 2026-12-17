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
- [Reassign_Case.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Reassign_Case.py): 1, 2, 3, 6. Assignments aren’t restored; random selection remains enabled for fallback and negative scenarios; some negative tests accept several status codes and don’t assert an exact message. It does compare state around negative requests.
- [Resolve_Issue.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Resolve_Issue.py): 1, 2, 3, 4, 6. Successful resolutions aren’t restored; eligible cases can be selected randomly; expected status codes are often lists, and state checks vary by scenario.
- [Settings_Users.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Settings_Users.py): 1, 2, 3, 6. Some scenarios modify or delete existing users without restoring them; several scenarios choose randomly among configured users; response messages aren’t consistently checked against exact expected values.
- [Search_Radiologist.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Search_Radiologist.py): 2, 3, 6. Some scenarios randomly select radiologists, and exact business messages aren’t consistently asserted. The watchlist test does attempt cleanup in finally and verifies the result.
- [View_Docs.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/View_Docs.py): 2, 3, 6. Cases and attachments are selected randomly; some failures accept a range of statuses or only require a non-empty error message. These tests are read-only, so mutation cleanup is generally not applicable.
- [Analytics.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Analytics.py): 3, 6. It checks configured status ranges and optionally valid JSON, but doesn’t consistently assert business response codes and messages.
- [Download_NewReports.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Download_NewReports.py): 3, 6. Success checks accept any 2xx response, and the unauthenticated check accepts a status-code list. These tests are read-only and include a workflow-state comparison.
- [Update_Physicians.py](/home/docpanel/Automation/Semaa/API Testing/IC Modules/tests/Update_Physicians.py): 3, 6. It has cleanup via a pytest finalizer, records case and study IDs, and checks state preservation, but exact response-message assertions are incomplete.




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
