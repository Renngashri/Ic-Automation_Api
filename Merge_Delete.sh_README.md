# Merge_Delete.sh Step-by-Step Procedure

## 1. Purpose

`Merge_Delete.sh` runs every Python automation module under `tests/test_*.py` one module at a time.

The script:

- Starts from the directory containing `Merge_Delete.sh`
- Uses `python3` by default
- Runs each test module with verbose pytest output
- Continues to the next module if one module fails
- Prints a passed/failed module summary
- Exits with status `1` if any module fails
- Exits with status `0` when every module passes

## 2. Prerequisites

From the project root, ensure Python and pytest dependencies are available:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-test.txt
```

Create or update `.env` with the required authentication values:

```dotenv
UAT_API_TOKEN=your_api_token
UAT_AUTH_SCHEME=Bearer
```

Live tests may require additional environment variables documented by their specific test modules.

## 3. Script Location

Place the script in the project root:

```text
Ic-Automation_Api/
├── Merge_Delete.sh
├── config.json
├── pytest.ini
└── tests/
```

## 4. Script Contents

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

## 5. Make the Script Executable

Run this once from the project root:

```bash
chmod +x Merge_Delete.sh
```

Verify executable permissions and shell syntax:

```bash
test -x Merge_Delete.sh && bash -n Merge_Delete.sh
```

## 6. Run All Automation Scripts

```bash
./Merge_Delete.sh
```

The script runs modules in this pattern:

```text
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

## 7. Run Without Live API Calls

Use pytest's marker and collection options:

```bash
./Merge_Delete.sh --collect-only -q
./Merge_Delete.sh -m 'not live'
```

## 8. Run a Specific Test Scenario

Forward a pytest filter to every module:

```bash
./Merge_Delete.sh -k DEL_001
```

Modules containing no matching test will report no selected tests.

## 9. Use a Virtual-Environment Python

```bash
PYTHON_BIN=.venv/bin/python ./Merge_Delete.sh
```

## 10. Output

At the end of the run, the script prints:

```text
Automation summary: 10 passed, 0 failed
```

The report plugin may also generate module HTML reports under `reports/`.

## 11. Exit Codes

- `0`: all automation modules completed successfully
- `1`: one or more modules failed or live test validation failed
- Other pytest codes are recorded as module failures by the runner

## 12. Safe Execution Notes

- Live Delete Case tests can delete configured UAT cases
- Use only disposable cases marked `"disposable": true`
- Keep API tokens in `.env` or shell environment variables
- Do not commit `.env` or authentication secrets
- Review `config.json` and test-specific opt-in variables before running live mutation tests
