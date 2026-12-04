"""Common IC settings. Payloads and scenarios live in input_data.py."""
from .settings_loader import (
    PROJECT_ROOT, read_saved_settings, get_setting, redact_sensitive_text, analytics_origin, ENV_PATH,
)

BASE_URL = get_setting('BASE_URL', '').strip().rstrip('/')
ANALYTICS_BASE_URL = analytics_origin(BASE_URL)
WORKSPACE_API_URL = ANALYTICS_BASE_URL + '/docpanel-platformworkspace-api/api/v2'
LOGIN_GATEWAY_URL = ANALYTICS_BASE_URL + '/docpanel-auth0-gateway'
MARKETPLACE_API_URL = BASE_URL + '/r4r-marketplace-api/public/index.php/api/v1'
BEARER_TOKEN = get_setting('BEARER_TOKEN', '').strip()
IC_EMAIL = get_setting('IC_EMAIL', '')
IC_PASSWORD = get_setting('IC_PASSWORD', '')
TIMEOUT = 45000
NAVIGATION_TIMEOUT = 90000
VIEWPORT = {'width': 1600, 'height': 1000}
RESULTS_DIR = PROJECT_ROOT / 'test-results'
HTML_REPORT = RESULTS_DIR / 'report.html'
ARTIFACTS_DIR = RESULTS_DIR / 'artifacts'
HTML_RESULT_COLUMNS = (
    ('actual_status_code', 'Actual Status Code'),
    ('expected_status', 'Expected Status'),
    ('expected_result', 'Expected Result'),
)
