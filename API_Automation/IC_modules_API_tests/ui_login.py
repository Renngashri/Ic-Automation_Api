"""IC browser login using this suite's settings."""
from playwright.sync_api import expect
from input_data import BASE_URL, IC_EMAIL, IC_PASSWORD, redact_sensitive_text
from settings_loader import NAVIGATION_TIMEOUT, TIMEOUT

LOGIN_EMAIL = '#email'
LOGIN_PASSWORD = 'input[type="password"]'


def login_imaging_center(page, email=None, password=None, wait_for_dashboard=True):
    """Wait for the dashboard UI without waiting for unrelated resources to load."""
    page.set_default_timeout(TIMEOUT)
    page.set_default_navigation_timeout(NAVIGATION_TIMEOUT)
    # Enter the email flow directly; the landing page may redirect here itself
    # and therefore does not reliably expose a separate "Sign in" button.
    page.goto(BASE_URL + '/login/', wait_until='domcontentloaded')
    page.locator(LOGIN_EMAIL).fill(IC_EMAIL if email is None else email)
    page.get_by_role('button', name='Continue', exact=True).click(no_wait_after=True)

    # Single-role accounts go straight to password; multi-role accounts first
    # ask which workspace to use. Wait for either visible next step.
    role = page.get_by_text('Imaging Center', exact=True)
    password_field = page.locator(LOGIN_PASSWORD)
    expect(role.and_(page.locator(':visible')).or_(
        page.locator(LOGIN_PASSWORD + ':visible')).first).to_be_visible(timeout=TIMEOUT)
    if role.is_visible():
        role.click(no_wait_after=True)
    password_field.fill(IC_PASSWORD if password is None else password)
    with page.expect_response(lambda response: response.request.method == 'POST'
                              and response.url.split('?')[0].rstrip('/').endswith('/login'),
                              timeout=TIMEOUT) as submitted:
        page.get_by_role('button', name='Continue', exact=True).click(no_wait_after=True)
    response = submitted.value
    assert response.ok, f'IC UI login returned HTTP {response.status}'
    body = response.json()
    result = body.get('response', body)
    message = redact_sensitive_text(str(result.get('message', 'Login rejected')))
    assert result.get('error') in (None, 0, '0', False, ''), f'IC UI login rejected: {message}'
    if wait_for_dashboard:
        # Hash routing does not create a new DOMContentLoaded event. Wait for
        # the authenticated route, excluding the intermediate login screen.
        page.wait_for_url(
            lambda url: url.startswith(BASE_URL + '/web/#/')
            and url.split('/web/#/', 1)[1].split('?', 1)[0].strip('/') not in ('', 'login'),
            wait_until='commit', timeout=NAVIGATION_TIMEOUT,
        )
        expect(page.locator('a.tab-padding-left').filter(
            has_text='Ready to Assign',
        )).to_be_visible(timeout=NAVIGATION_TIMEOUT)
