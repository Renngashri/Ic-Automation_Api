"""Keep Analytics API runs on the repository's Swagger-style HTML reporter."""

import sys
from pathlib import Path

import pytest

_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
_REPOSITORY_PARENT = _REPOSITORY_ROOT.parent
if str(_REPOSITORY_PARENT) not in sys.path:
    sys.path.insert(0, str(_REPOSITORY_PARENT))

from ic_modules.swagger_report import HttpCapture, collect_report, write_report, sanitize_analytics_report, prepare_report_path


from ic_modules.Analytics.analytics_config import REPORT_RETENTION_DAYS


_REPORT_PATH = _REPOSITORY_ROOT / "Analytics" / "test-results" / "report.html"


def pytest_configure(config):
    config.option.htmlpath = None
    if not config.option.collectonly:
        prepare_report_path(_REPORT_PATH, retention_days=REPORT_RETENTION_DAYS)
    if not hasattr(config, "_swagger_results"):
        config._swagger_results = {}
        config._analytics_owns_swagger_report = True


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    result = yield
    report = result.get_result()
    sanitize_analytics_report(report)
    if getattr(item.config, "_analytics_owns_swagger_report", False):
        collect_report(item.config, report, item)


@pytest.fixture
def capture_swagger_http(request, monkeypatch):
    """Capture Requests calls only for Analytics tests that explicitly opt in."""
    from requests.sessions import Session

    calls = []
    request.node._swagger_calls = calls
    capture = HttpCapture(calls, metadata_only=True)
    monkeypatch.setattr(Session, "request", capture.wrap(Session.request, "GET", requests_style=True))


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_sessionfinish(session, exitstatus):
    yield
    if getattr(session.config, "_analytics_owns_swagger_report", False):
        write_report(_REPORT_PATH, session.config._swagger_results)
