# Automation Runner Creation and Execution History

## 1. Objective

The objective was to create one shell script that runs all Python automation test modules from the project root.

Project location:

```text
/home/docpanel/Automation/Semaa/API Testing/IC/Ic-Automation_Api
```

The test modules are located in:

```text
/tests/test_*.py
```

## 2. Initial Script Creation

The initial script was created with the name:

```text
runner.sh
```

Its purpose was to:

- Determine the project directory automatically
- Run each `tests/test_*.py` module separately
- Continue running after module failures
- Print a summary of passed and failed modules
- Return exit code `1` if one or more modules failed

## 3. Initial Script Content

```bash
#!/usr/bin/env bash

set -u

PROJECT_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd "$PROJECT_ROOT" || exit 1

PYTHON_BIN=${PYTHON_BIN:-python3}
PYTEST_ARGS=("$@")
failed_scripts=0
passed_scripts=0

printf 'Running IC automation scripts from: %s\n' "$PROJECT_ROOT"

for test_script in tests/test_*.py; do
    [[ -f "$test_script" ]] || continue

    printf '\n=== %s ===\n' "$test_script"
    if "$PYTHON_BIN" -m pytest "$test_script" -v --tb=short "${PYTEST_ARGS[@]}"; then
        passed_scripts=$((passed_scripts + 1))
    else
        failed_scripts=$((failed_scripts + 1))
    fi
done

printf '\nAutomation summary: %d passed, %d failed\n' "$passed_scripts" "$failed_scripts"

if (( failed_scripts > 0)); then
    exit 1
fi

exit 0
```

## 4. Renaming the Script

The script was renamed safely using `mv`:

```bash
mv runner.sh Merge_Delete.sh
```

The contents and executable state were preserved. The file was made executable:

```bash
chmod +x Merge_Delete.sh
```

The final script name is:

```text
Merge_Delete.sh
```

## 5. Documentation Updates

References to the old `runner.sh` name were replaced in `README.md`.

The following commands were documented:

```bash
./Merge_Delete.sh
./Merge_Delete.sh --collect-only -q
./Merge_Delete.sh -k DEL_001
PYTHON_BIN=.venv/bin/python ./Merge_Delete.sh -m 'not live'
```

A separate procedure document was also created:

```text
Merge_Delete.sh_README.md
```

## 6. Final Script Validation

Before running live tests, validate the script:

```bash
cd "/home/docpanel/Automation/Semaa/API Testing/IC/Ic-Automation_Api"
test -x Merge_Delete.sh
bash -n Merge_Delete.sh
```

Shell syntax validation command:

```bash
bash -n Merge_Delete.sh
```

## 7. Collection-Only Validation

To verify that all test modules are discovered without running live API requests:

```bash
./Merge_Delete.sh --collect-only -q
```

Example validation result:

```text
Automation summary: 10 passed, 0 failed
```

This means all 10 Python test modules were successfully invoked in collection-only mode.

## 8. Running the Script

Run every automation module:

```bash
cd "/home/docpanel/Automation/Semaa/API Testing/IC/Ic-Automation_Api"
./Merge_Delete.sh
```

The script executes modules through commands such as:

```bash
python3 -m pytest tests/test_Analytics.py -v --tb=short
python3 -m pytest tests/test_Assign_cases.py -v --tb=short
python3 -m pytest tests/test_Delete_case.py -v --tb=short
python3 -m pytest tests/test_Download_NewReports.py -v --tb=short
python3 -m pytest tests/test_Reassign_Case.py -v --tb=short
python3 -m pytest tests/test_Resolve_Issue.py -v --tb=short
python3 -m pytest tests/test_Search_Radiologist.py -v --tb=short
python3 -m pytest tests/test_Settings_Users.py -v --tb=short
python3 -m pytest tests/test_Update_Physicians.py -v --tb=short
python3 -m pytest tests/test_View_Docs.py -v --tb=short
```

## 9. Running a Single Scenario Through the Script

```bash
./Merge_Delete.sh -k DEL_001
```

Use a virtual environment interpreter when needed:

```bash
PYTHON_BIN=.venv/bin/python ./Merge_Delete.sh -k DEL_001
```

## 10. Live-Test Authentication

Live tests should use environment variables instead of hardcoded credentials.

Example `.env` values:

```dotenv
UAT_API_TOKEN=your_api_token
UAT_AUTH_SCHEME=Bearer
```

Load behavior is managed by the pytest modules and `python-dotenv`.

## 11. Final Output

At completion, the script prints:

```text
Automation summary: <passed modules> passed, <failed modules> failed
```

Exit codes:

- `0`: all modules passed
- `1`: one or more modules failed

## 12. Safety Guidelines

- Do not commit `.env` or API tokens
- Review disposable case IDs in `config.json` before live Delete Case runs
- Use only cases marked `"disposable": true`
- Run collection-only or `-m 'not live'` when live mutation is not required
- Review module-specific opt-in variables before running mutation tests
