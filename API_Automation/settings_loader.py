"""Settings loading, URL validation and diagnostic redaction helpers."""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parent
ENV_PATH = PROJECT_ROOT / '.env'
TIMEOUT = 45000
NAVIGATION_TIMEOUT = 90000
VIEWPORT = {'width': 1600, 'height': 1000}
RESULTS_DIR = PROJECT_ROOT / 'test-results'
HTML_REPORT = RESULTS_DIR / 'report.html'
ARTIFACTS_DIR = RESULTS_DIR / 'ic_modules_API_results' / 'artifacts'
HTML_RESULT_COLUMNS = (
    ('actual_status_code', 'Actual Status Code'),
    ('expected_status', 'Expected Status'),
    ('expected_result', 'Expected Result'),
)


def read_saved_settings():
    return {key: value for key, value in dotenv_values(ENV_PATH, interpolate=False).items() if value is not None}


def get_setting(name, default=None):
    value = os.environ.get(name, read_saved_settings().get(name, default))
    if name.endswith('_STORAGE_STATE') and isinstance(value, str) and value:
        path = Path(value).expanduser()
        return str(path if path.is_absolute() else PROJECT_ROOT / path)
    return value


def redact_sensitive_text(text):
    for name, value in {**read_saved_settings(), **os.environ}.items():
        if any(word in name.upper() for word in ('PASSWORD', 'TOKEN', 'COOKIE', 'VERIFIER', 'AUTH0_CODE')) and isinstance(value, str) and value:
            text = text.replace(value, '[REDACTED]')
        if name.endswith('_PAYLOAD') and isinstance(value, str):
            try:
                payload = json.loads(value)
            except ValueError:
                continue
            if isinstance(payload, dict):
                for key, secret in payload.items():
                    if any(word in key.lower() for word in ('password', 'token', 'code', 'verifier', 'csrf', 'nonce')) and isinstance(secret, str) and secret:
                        text = text.replace(secret, '[REDACTED]')
    return text


def analytics_origin(BASE_URL):
    _parts = urlsplit(BASE_URL)
    if _parts.scheme not in ('http', 'https') or not _parts.hostname or _parts.username or _parts.password or _parts.path or _parts.query or _parts.fragment:
        raise pytest.UsageError('Set BASE_URL in ic_modules/.env to an HTTP(S) origin')
    return urlunsplit((_parts.scheme, 'analytics-' + _parts.netloc, '', '', ''))
