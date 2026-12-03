import pytest
from pytest_html import extras


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()

    summary = getattr(item, "api_status_summary", None)
    if summary:
        report.extras = getattr(report, "extras", [])
        labels = getattr(item, "api_status_labels", None) or (
            "POST Status", "IC GET Status", "Overall"
        )
        parts = [
            f"{labels[index] if index < len(labels) else f'Status {index + 1}'}: {value}"
            for index, value in enumerate(summary)
        ]
        report.extras.append(extras.text(
            " | ".join(parts),
            name="API Status Result",
        ))

    response_details = getattr(item, "api_response_details", None)
    if response_details:
        report.extras = getattr(report, "extras", [])
        lines = []
        for operation, details in response_details:
            if isinstance(details, dict):
                status = details.get("http_status", "")
                message = details.get("response_message", "")
                body = details.get("response_body", "")
                lines.append(f"{operation}\nHTTP status: {status}\nResponse message: {message}")
                if body:
                    lines.append(f"Response body:\n{body}")
            else:
                lines.append(f"{operation}\n{details}")
        report.extras.append(extras.text(
            "\n\n".join(lines),
            name="Execution logs",
        ))
