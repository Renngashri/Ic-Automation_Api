# Delete Case Runner

`script/Delete.sh` runs only `tests/test_Delete_case.py` with live UAT requests enabled. It changes to the project root based on the script location, so it can be invoked from any working directory. Extra arguments are passed to pytest.

From the `Ic-Automation_Api` directory:

```bash
./script/Delete.sh
```

From the parent directory:

```bash
./Ic-Automation_Api/script/Delete.sh
```

To write an HTML report:

```bash
./script/Delete.sh --swagger-html=reports/Delete_case.html
```

This runner sends live API requests and may delete configured UAT cases. Set `UAT_API_TOKEN` and configure valid disposable case data before running it.

To use a virtual environment or select a scenario:

```bash
PYTHON_BIN=.venv/bin/python ./script/Delete.sh -k DEL_001
./script/Delete.sh --collect-only -q
```

The script defaults to `python3`; set `PYTHON_BIN` to override it.
