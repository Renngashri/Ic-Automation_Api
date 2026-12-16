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
need valid guard cases for checking that the cases remain unchanged.

The Delete Case test reads `Ic-Automation_Api/.env`: use `UAT_API_TOKEN` for
both PHP and C# API requests. Set `UAT_DELETE_EXPIRED_TOKEN` only when running
the expired-token test. Do not put tokens in the case configuration. From the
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

Delete Case scenarios use the IDs configured in `DELETE_CASE_INPUTS`. They use
case-detail API observations before and after the request to verify the expected
state; worklist endpoints are not used to select or verify cases.


DELETE CASE 

python3 -m pytest tests/test_Delete_case.py -v --tb=short

Each API (PHP and C#) is covered by these 24 live test cases:

#	Scenario	What it checks
1	DEL_013	Delete an assigned case
2	DEL_017	Delete a case with attachments
3	DEL_018	Delete a case with multiple studies
4	DEL_001	Delete an unassigned case
5	DEL_002	Delete a Ready to Assign case
6	DEL_003	Repeated delete / idempotency
7	DEL_004	DELETE request without a case ID
8	DEL_005	Alphabetic case ID
9	DEL_006	Negative case ID
10	DEL_007	Zero case ID
11	DEL_008	Decimal case ID
12	DEL_009	Oversized case ID
13	DEL_010	Missing authentication
14	DEL_011	Invalid token
15	DEL_012	Expired token
16	DEL_014	Delete an in-progress case
17	DEL_015	Delete a completed case
18	DEL_020	PHP/C# response parity
19	DEL_023	Performance check (3 samples per API)
20	DEL_021_success	Status-parity success variant
21	DEL_021_error	Status-parity rejection variant
22	DEL_024_GET	GET method handling
23	DEL_024_POST	POST method handling
24	DEL_024_PUT	PUT method handling
Each listed test exercises both APIs. The performance test runs three case samples for each API; that’s still one pytest test case per API.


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