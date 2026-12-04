# Analytics API Tests

## Installation

Run these commands from the `ic_modules` repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp -n .env.example .env
```

Edit the shared `ic_modules/.env` and set `BEARER_TOKEN`. The two `*_DOMAIN` variables
should contain only the scheme and domain, with no API path. Keep this file
private; it is ignored by Git.

## Configuration

Edit `Analytics/analytics_config.py` to configure the imaging-center ID, search type and
value, selected worklist dashboards, and date filters.

- Set `ANALYTICS_SEARCH_TYPE` to `case_number` or `accession_number`.
- Set `ANALYTICS_SEARCH_VALUE` to comma-separated values. If it is blank, the
  accession checker reads the matching column from `Analytics/accession_checker_input.csv`.
- The accession checker fails if any configured value is absent from all
  dashboards and is not classified as No DICOM by the ORM fallback.
- Set `EXPORT_WORKLIST_DATE_OPTION` to `uploaded_date`, `study_date`, or
  `reported_date`.
- Set `EXPORT_WORKLIST_DATE_RANGE` to `today`, `yesterday`, `last_two_days`,
  `last_seven_days`, `last_week`, `last_month`, or `custom`. Presets calculate
  their dates when each request runs. For `custom`, set
  `EXPORT_WORKLIST_FROM_DATE` and `EXPORT_WORKLIST_TO_DATE` in `MM/DD/YYYY`
  format.
- Set each entry in `EXPORT_WORKLIST_DASHBOARDS` to `True` or `False` to choose
  which dashboards to query.

## Run

From the `ic_modules` repository root:

```bash
python -m pytest Analytics/test -s
python -m pytest Analytics/test/accession_checker.py -s
python -m pytest Analytics/test/export_worklist.py -s
```

If your terminal is already in the `Analytics` directory, use paths relative to
that directory instead:

```bash
python -m pytest test -s
python -m pytest test/accession_checker.py -s
python -m pytest test/export_worklist.py -s
```

The API tests require a valid `BEARER_TOKEN` and access to the configured API
domains. The report is written to `Analytics/test-results/report.html`.
The accession checker report shows matching case summaries grouped by Unassigned,
RTA, On hold, Posted, In progress, Completed, and No DICOM. It omits unrelated
fields from the full API response to keep the report readable. Treat identifiers
in the report as sensitive and share it only with authorized users.
