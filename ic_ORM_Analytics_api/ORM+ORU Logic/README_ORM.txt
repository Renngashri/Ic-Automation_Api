CASE CREATION, ORM AND ORU WORKFLOW GUIDE
=======================================

1. Files and first-time setup
----------------------------
Keep these files together:
  case_create.py       Shared configuration, DICOM/case APIs, routing, private logging and HTML reports.
  orm_workflow.py      ORM API, matched-state setting and ORM field assertions.
  oru_workflow.py      ORU API, PDF validation and display_name assertion.
  orm_oru_config.json       Paths, non-URL API settings and report payload.
  orm_oru_workflow_input.csv            Patient details and per-row execution conditions.
  pytest.ini           Local pytest discovery and isolation from parent fixtures.
Offline regression tests and reduced response fixtures live separately in
../regression_tests/orm_oru/. Only the three main Python files stay in this folder.

Open the terminal in this folder:
  cd "/home/docpanel/Playwright Automation/ic_modules/ORM+ORU Logic"

Install Python dependencies:
  python -m pip install -r ../requirements.txt

For PDFBASE64 ORU reports, install pdfinfo if it is not already available:
  sudo apt-get install poppler-utils
  pdfinfo -v

Source DICOM files must be present under the configured modality folders for
new-case rows. Existing-only input does not require local source DICOM files,
but orm_oru_config.json must still contain the required configuration keys.

The shared ../requirements.txt, ../.env and ../.env.example live in ic_modules,
outside tests, Analytics and ORM+ORU Logic.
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
    python3 -m pytest -s -v case_create.py

  ORM entrypoint / combined ORM + ORU execution:
    python3 -m pytest -s -v orm_workflow.py

  ORU entrypoint:
    python3 -m pytest -s -v oru_workflow.py

All three entrypoints process the same orm_oru_workflow_input.csv conditions. The filename does
not force other enabled integrations to skip. Running all three commands will
process the same input three times. Choose one command for the desired run.

Equivalent direct-script commands:
  python3 case_create.py
  python3 orm_workflow.py
  python3 oru_workflow.py

Offline regression tests only (no live APIs):
  python3 -m pytest -q
From the repository root, run:
  python3 -m pytest -c regression_tests/orm_oru/pytest.ini regression_tests/orm_oru -q

To run CASE CREATION ONLY, leave both HL7_Order and oru_check blank/null in
orm_oru_workflow_input.csv, then run the case entrypoint. To run only ORM or only ORU, enable
that column and leave the other blank/null, as described below.

3. orm_oru_workflow_input.csv columns and execution conditions
---------------------------------------------
Required header:
  Patient_MRN,Patient_Name,Patient_Accession,HL7_Order,oru_check

Patient_MRN, Patient_Name and Patient_Accession are required for every row.
MRN and accession are read as strings. The first report in the ORU payload
uses that row's PatientMrn, AccessionNumber and PatientName. ORM names and
identifiers also use the CSV values. No patient identifier is hardcoded.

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

Examples (replace sample patient identifiers before a live run):
  Patient_MRN,Patient_Name,Patient_Accession,HL7_Order,oru_check
  NEW_MRN_1,Patient One,NEW_ACC_1,Before,Before
  NEW_MRN_2,Patient Two,NEW_ACC_2,After,After
  NEW_MRN_3,Patient Three,NEW_ACC_3,Simultaneous,Simultaneous
  NEW_MRN_4,Patient Four,NEW_ACC_4,After,
  NEW_MRN_5,Patient Five,NEW_ACC_5,,After
  NEW_MRN_6,Patient Six,NEW_ACC_6,,
  EXISTING_MRN_1,Patient Seven,EXISTING_ACC_1,Existing,Existing
  EXISTING_MRN_2,Patient Eight,EXISTING_ACC_2,Existing,
  EXISTING_MRN_3,Patient Nine,EXISTING_ACC_3,,Existing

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

Optional CSV columns:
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
changing values. Absolute paths are recommended; relative paths use the current
working directory. The input file is orm_oru_workflow_input.csv (the old name was orm_input.csv).

paths
  Sample_studies_path
    Root directory containing modality folders, for example Studies Folder/CT.
    Required key; its directory must exist for new-case rows.
  Anonymized_studies_targetpath
    Destination for generated copies. Required key; used only for new-case rows.
  INPUT_SHEET_PATH
    Full path to orm_oru_workflow_input.csv. CSV, XLSX and XLS are accepted by the loader.
  OUTPUT_RESULT_PATH
    Directory for fresh HTML/Excel reports and the logs subdirectory.
  HL7_INPUT_SHEET_PATH (optional compatibility alias)
    If present, takes precedence over INPUT_SHEET_PATH.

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
    AccessionNumber and PatientName are overwritten from the current CSV row.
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
  Body: {"search_by": "mrn", "search_value": <current CSV Patient_MRN>}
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
edit orm_oru_workflow_input.csv. To select the new-case dashboard preference, change only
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
jobstatus and creationdate. Matching uses orm_oru_workflow_input.csv Patient_MRN plus the jobId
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
