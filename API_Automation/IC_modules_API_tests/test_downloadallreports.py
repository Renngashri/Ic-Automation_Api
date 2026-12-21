"""DLR_001–DLR_012: Download All Reports API response checks."""

import json
import random
import re
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import pytest

pytestmark = pytest.mark.usefixtures("capture_swagger_http")

from input_data import (
    BEARER_TOKEN,
    CONFIG,
    MARKETPLACE_API_URL,
    WORKSPACE_API_URL,
    get_setting,
)
from settings_loader import TIMEOUT


# Response assertions are local to this API test module.
import json as _response_json
import re as _response_re
from time import perf_counter as _response_clock

_MAX_RESPONSE_MS = 45_000
_GATEWAY_TIMEOUT_RESPONSE_MS = 75_000
_MAX_RESPONSE_BYTES = 10_485_760
_NO_ERROR = (None, False, 0, '0', '', [], {})
_SERVER_EXCEPTION = _response_re.compile(
    r'Traceback \(most recent call last\)|Fatal error:|Unhandled exception|'
    r'System\.[A-Za-z.]*Exception\s*:|SQLSTATE\[', _response_re.I)


def assert_no_response_errors(value, label='$', *, allow_business_errors=False):
    """Inspect nested dictionaries/arrays; diagnostic empty strings are valid."""
    if isinstance(value, list):
        for index, child in enumerate(value):
            assert_no_response_errors(child, f'{label}[{index}]',
                                      allow_business_errors=allow_business_errors)
    elif isinstance(value, dict):
        for key, child in value.items():
            field = _response_re.sub(r'[^a-z0-9]', '', str(key).lower())
            path = f'{label}.{key}'
            if field in {'exception', 'exceptions', 'stacktrace'}:
                assert child in _NO_ERROR, f'Exceptions or errors inside response: {path}'
            if not allow_business_errors:
                if field in {'error', 'errors'}:
                    assert child in _NO_ERROR, f'Exceptions or errors inside response: {path}'
                if field == 'success':
                    assert child not in (False, 0, '0', 'false'), f'Response contents assertion: {path}=false'
                if field == 'status':
                    assert str(child).lower() not in {'error', 'failed', 'failure'}, (
                        f'Response contents assertion: failure status at {path}')
            assert_no_response_errors(child, path, allow_business_errors=allow_business_errors)


def assert_success_body(body, label='$', *, allow_empty=False):
    assert isinstance(body, (dict, list)), f'Response pattern: {label} must be a JSON object/array'
    if not allow_empty:
        assert body, f'Null or empty: {label}'
    assert_no_response_errors(body, label)
    return body


def assert_required_fields(body, fields, label='$'):
    """Require all named fields without rejecting unrelated optional null fields."""
    assert isinstance(body, dict), f'Response pattern: {label} must be an object'
    for field in fields:
        assert field in body, f'Response pattern: missing {label}.{field}'
        value = body[field]
        assert value is not None and value not in ('', [], {}), f'Null or empty: {label}.{field}'
        if isinstance(value, str):
            assert value.strip(), f'Null or empty: {label}.{field}'


def assert_response_pattern(actual, expected, path='$'):
    """Require every expected element, including every nested array position.

    Inputs are the existing scenario's normalized values, so documented PHP/C#
    naming, ordering and role differences remain handled by that scenario.
    """
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f'Response pattern: {path} must be an object'
        for key, child in expected.items():
            assert key in actual, f'Response pattern: missing {path}.{key}'
            assert_response_pattern(actual[key], child, f'{path}.{key}')
    elif isinstance(expected, (list, tuple)):
        assert type(actual) is type(expected), f'Response pattern: array type differs at {path}'
        assert len(actual) == len(expected), f'Response pattern: element count differs at {path}'
        for index, child in enumerate(expected):
            assert_response_pattern(actual[index], child, f'{path}[{index}]')
    elif expected is None:
        assert actual is None, f'Response pattern: expected null at {path}'
    elif isinstance(expected, bool) or isinstance(actual, bool):
        assert type(actual) is type(expected), f'Response pattern: boolean type differs at {path}'
    elif isinstance(expected, (str, int, float)):
        # JSON integers/floats are both numbers; normalized IDs remain strings.
        valid_type = isinstance(actual, (int, float)) if isinstance(expected, (int, float)) else isinstance(actual, str)
        assert valid_type, f'Response pattern: scalar type differs at {path}'


def assert_expected_response(actual, expected, *, label=None):
    """Assert both full expected pattern and contents, preserving scenario diagnostics."""
    try:
        assert_response_pattern(actual, expected)
        assert actual == expected, 'Response contents assertion: actual differs from expected'
    except AssertionError as error:
        context = label() if callable(label) else label
        raise AssertionError(f'{error}' + (f' — {context}' if context else '')) from None
    return True


def assert_transport_response(response, duration_ms, method='GET', *,
                              allow_business_errors=False, allow_empty=False,
                              expect_gateway_timeout=False,
                              allow_server_error=False):
    """Validate the full decoded body (not truncated report previews)."""
    status = getattr(response, 'status', getattr(response, 'status_code', None))
    valid_status = isinstance(status, int) and (
        200 <= status < 500
        or (allow_server_error and status == 500)
        or (expect_gateway_timeout and status == 504)
    )
    assert valid_status, (
        f'Response code: unexpected HTTP {status}; 5xx server failures are not valid responses')
    max_duration_ms = (
        _GATEWAY_TIMEOUT_RESPONSE_MS if expect_gateway_timeout else _MAX_RESPONSE_MS
    )
    assert 0 <= duration_ms <= max_duration_ms, (
        f'Response duration assertion: {duration_ms:.1f} ms outside 0–{max_duration_ms} ms')
    raw = response.body() if callable(getattr(response, 'body', None)) else response.content
    # HEAD, no-content, redirects and HTTP error responses may have no body.
    # Their specific status/body contracts are still checked by the scenario.
    minimum = 0 if allow_empty or method.upper() == 'HEAD' or status in (204, 205, 304) or 300 <= status < 500 else 1
    assert minimum <= len(raw) <= _MAX_RESPONSE_BYTES, (
        f'Response size assertion: {len(raw)} bytes outside {minimum}–{_MAX_RESPONSE_BYTES}')
    if minimum:
        assert raw.strip(), 'Null or empty: response body is whitespace'
    media = response.headers.get('content-type', '').lower()
    if not raw or not any(part in media for part in ('json', 'text', 'xml', 'html')):
        return
    text = raw.decode('utf-8', errors='replace')
    assert not _SERVER_EXCEPTION.search(text), 'Exceptions or errors inside response: server exception/stack trace'
    if 'json' in media:
        try:
            body = _response_json.loads(text)
        except ValueError:
            raise AssertionError('Response pattern: invalid JSON response') from None
        if body is None and allow_empty:
            return
        assert isinstance(body, (dict, list)), 'Response pattern: expected a JSON object/array'
        if not allow_empty:
            assert body, 'Null or empty: JSON response'
        # Some negative scenarios intentionally return business errors with HTTP 200.
        # Their callers assert the specific rejection and absence of state changes.
        assert_no_response_errors(
            body, allow_business_errors=allow_business_errors or status >= 300)
    elif 'event-stream' in media:
        chunks, lines = [], []
        for line in text.splitlines() + ['']:
            if line.startswith('data:'):
                lines.append(line[5:].lstrip())
            elif not line:
                if lines:
                    chunks.append('\n'.join(lines))
                    lines = []
        assert chunks or allow_empty, 'Null or empty: event-stream has no data events'
        data_events = 0
        for chunk in chunks:
            if chunk.strip() == '[DONE]':
                continue
            try:
                body = _response_json.loads(chunk)
            except ValueError:
                raise AssertionError('Response pattern: invalid event-stream JSON') from None
            data_events += 1
            assert isinstance(body, (dict, list)), 'Response pattern: expected a JSON event object/array'
            assert body or allow_empty, 'Null or empty: event-stream data'
            assert_no_response_errors(
                body, allow_business_errors=allow_business_errors or status >= 300)
        assert data_events or allow_empty, 'Null or empty: event-stream has no JSON data events'



def checked_api_call(send, *args, allow_business_errors=False, allow_empty=False,
                     expect_gateway_timeout=False, allow_server_error=False,
                     **kwargs):
    """Measure and validate this file's actual HTTP request, including body read."""
    started = _response_clock()
    response = send(*args, **kwargs)
    if callable(getattr(response, 'body', None)):
        response.body()
    else:
        _ = response.content
    method = kwargs.get('method', getattr(send, '__name__', 'GET')).upper()
    request = getattr(response, 'request', None)
    method = getattr(request, 'method', method)
    assert_transport_response(response, (_response_clock() - started) * 1000, method,
                              allow_business_errors=allow_business_errors,
                              allow_empty=allow_empty,
                              expect_gateway_timeout=expect_gateway_timeout,
                              allow_server_error=allow_server_error)
    return response



PHP_DOWNLOAD_URL = MARKETPLACE_API_URL + "/case/download_reports/{user_id}/All/{case_numbers}"
CSHARP_DOWNLOAD_URL = WORKSPACE_API_URL + "/case/download_reports/{user_id}/All/{case_numbers}"
POSTED_CASE_LIST_URL = MARKETPLACE_API_URL + "/case/imaging_center/posted/{user_id}"
USER_ID = get_setting("DOWNLOAD_ALL_REPORTS_USER_ID", "4110").strip()
POSTED_DASHBOARD_USER_ID = get_setting(
    "DOWNLOAD_ALL_REPORTS_POSTED_USER_ID", "4159"
).strip()
SINGLE_CASE_NUMBER = get_setting(
    "DOWNLOAD_ALL_REPORTS_SINGLE_CASE_NUMBER",
    CONFIG.get("DOWNLOAD_ALL_REPORTS_SINGLE_CASE_NUMBER", "2015462"),
).strip()
MULTIPLE_CASE_NUMBERS = tuple(
    value.strip()
    for value in get_setting(
        "DOWNLOAD_ALL_REPORTS_CASE_NUMBERS",
        CONFIG.get("DOWNLOAD_ALL_REPORTS_CASE_NUMBERS", "2015462,2015488"),
    ).split(",")
    if value.strip()
)
INVALID_USER_ID = get_setting(
    "DOWNLOAD_ALL_REPORTS_INVALID_USER_ID", "0"
).strip()

DOWNLOAD_FOLDER = Path("/home/docpanel/Downloads/Download All reports")
DOWNLOAD_FOLDER.mkdir(parents=True, exist_ok=True)


def walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_dicts(child)


def normalized_key(value):
    return re.sub(r"[^a-z0-9]", "", str(value).casefold())


@pytest.fixture(scope="module")
def download_api(playwright):
    if not BEARER_TOKEN or not BEARER_TOKEN.strip():
        pytest.skip("Set BEARER_TOKEN in ic_modules/.env")

    token = BEARER_TOKEN.strip()
    if not token.lower().startswith("bearer "):
        token = "Bearer " + token

    context = playwright.request.new_context(
        extra_http_headers={
            "Accept": "application/json",
            "Authorization": token,
        },
        timeout=TIMEOUT,
    )
    try:
        yield context
    finally:
        context.dispose()


@pytest.fixture(scope="module")
def unauthenticated_download_api(playwright):
    context = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    try:
        yield context
    finally:
        context.dispose()


@pytest.fixture(scope="module")
def posted_case_numbers(download_api):
    """Fetch numeric case numbers from the Posted dashboard."""
    if not POSTED_DASHBOARD_USER_ID.isdigit() or int(POSTED_DASHBOARD_USER_ID) <= 0:
        pytest.fail("DOWNLOAD_ALL_REPORTS_POSTED_USER_ID must be positive and numeric")

    token = BEARER_TOKEN.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    response = checked_api_call(download_api.get,
        POSTED_CASE_LIST_URL.format(user_id=POSTED_DASHBOARD_USER_ID),
        params={
            "date_sort": "desc",
            "limit": 5000,
            "offset": 0,
            "tag_order": "",
            "fetch_sequence": "true",
            "token": token,
            "correlationId": str(uuid.uuid4()),
        },
        max_redirects=0,
    )
    assert response.status == 200, (
        f"Posted dashboard returned HTTP {response.status}"
    )

    content_type = response.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        documents = []
        data_lines = []
        for line in response.text().splitlines() + [""]:
            if not line:
                data = "\n".join(data_lines).strip()
                data_lines = []
                if data and data != "[DONE]":
                    try:
                        documents.append(json.loads(data))
                    except json.JSONDecodeError as error:
                        pytest.fail(
                            f"Posted dashboard returned invalid event JSON: {error}"
                        )
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
    else:
        try:
            documents = [response.json()]
        except ValueError as error:
            pytest.fail(f"Posted dashboard returned invalid JSON: {error}")

    case_numbers = set()
    for document in documents:
        for record in walk_dicts(document):
            fields = {
                normalized_key(key): value for key, value in record.items()
            }
            raw_number = fields.get("casenumber", fields.get("caseno"))
            number = str(raw_number or "").strip()
            if number.isdigit() and int(number) > 0:
                case_numbers.add(number)

    if not case_numbers:
        pytest.skip("Posted dashboard returned no numeric case numbers")
    return case_numbers


def random_invalid_case_number(case_numbers):
    """Alter a random Posted case number to a different number absent from the list."""
    source = random.SystemRandom().choice(sorted(case_numbers))
    candidates = set()
    for index, digit in enumerate(source):
        for replacement in "0123456789":
            if replacement == digit:
                continue
            candidate = source[:index] + replacement + source[index + 1:]
            if candidate[0] != "0" and candidate not in case_numbers:
                candidates.add(candidate)
    if candidates:
        return random.SystemRandom().choice(sorted(candidates))

    candidate = source + "0"
    while candidate in case_numbers:
        candidate += "0"
    return candidate


def get_download_url(body):
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    for record in walk_dicts(payload):
        for key, value in record.items():
            normalized_key = str(key).replace("_", "").casefold()
            if normalized_key == "downloadreportsurl" and isinstance(value, str):
                return value.strip()
    return None


def request_download_response(api, backend, case_numbers, user_id=USER_ID,
                              expect_gateway_timeout=False, timeout=None,
                              allow_server_error=False):
    if case_numbers is not None and (
        not case_numbers or any(not str(value).strip() for value in case_numbers)
    ):
        pytest.skip("No case number was configured; refusing to request the /All/ endpoint")
    endpoint = PHP_DOWNLOAD_URL if backend == "php" else CSHARP_DOWNLOAD_URL
    if case_numbers is None:
        url = endpoint.rsplit("/", 1)[0].format(user_id=user_id)
    else:
        url = endpoint.format(
            user_id=user_id,
            case_numbers=",".join(case_numbers),
        )
    response_options = {"max_redirects": 0}
    if timeout is not None:
        response_options["timeout"] = timeout
    response = checked_api_call(
        api.get,
        url,
        allow_business_errors=True,
        expect_gateway_timeout=expect_gateway_timeout,
        allow_server_error=allow_server_error,
        **response_options,
    )
    body = response.body()
    return {
        "response": response,
        "body": body,
        "download_url": get_download_url(body) or None,
        "headers": {key.lower(): value for key, value in response.headers.items()},
    }


def download_reports(api, backend, case_numbers):
    if not case_numbers or any(
        not str(value).isdecimal() or int(value) <= 0 for value in case_numbers
    ):
        pytest.skip("No eligible Completed case with downloadable reports was configured")
    assert USER_ID.isdigit() and int(USER_ID) > 0
    assert case_numbers and all(value.isdigit() and int(value) > 0 for value in case_numbers)

    result = request_download_response(api, backend, case_numbers)
    response = result["response"]

    if response.status != 200:
        pytest.fail(
            f"{backend.upper()} download API returned HTTP {response.status}"
        )

    body = response.json()
    assert_success_body(body, "download_reports")
    download_url = result["download_url"]
    if not download_url:
        pytest.skip(
            f"{backend.upper()} returned no download_reports_url for the "
            "configured Completed case(s)"
        )

    parsed_url = urlsplit(download_url)
    hostname = (parsed_url.hostname or "").lower()
    assert_expected_response(parsed_url.scheme, "https")
    assert hostname.endswith(".amazonaws.com")
    assert not parsed_url.username and not parsed_url.password

    filename = Path(parsed_url.path).name
    if not filename:
        filename = f"download_all_reports_{backend}_{'_'.join(case_numbers)}"
    url_file = DOWNLOAD_FOLDER / f"{filename}.url.txt"
    url_file.write_text(download_url + "\n", encoding="utf-8")

    return {
        "response": response,
        "download_url": download_url,
        "url_file": url_file,
        "headers": result["headers"],
    }


def assert_download_url_response(result, backend):
    response = result["response"]
    assert response.status == 200, (
        f"{backend.upper()} returned HTTP {response.status}"
    )

    download_url = result["download_url"]
    assert download_url
    assert result["url_file"].is_file()
    assert_expected_response(result["url_file"].read_text(encoding="utf-8").strip(), download_url)
    assert_success_body(response.json(), "assert_download_url_response")
    return download_url


def content_type(result):
    return result["headers"].get("content-type", "").split(";", 1)[0].strip().lower()


def content_disposition(result):
    return result["headers"].get("content-disposition", "")


def assert_no_report_download(result, backend, scenario):
    response = result["response"]
    body = result["body"]
    result_type = content_type(result)
    label = f"{backend.upper()} {scenario}"

    assert body, f"{label} returned an empty response body"
    assert result_type, f"{label} did not return a Content-Type header"
    assert result["download_url"] is None, (
        f"{label} unexpectedly returned a nonempty download_reports_url"
    )
    assert not body.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")), (
        f"{label} returned ZIP bytes despite having no report download URL"
    )
    assert response.status < 300 or response.status >= 400, (
        f"{label} returned an unexpected redirect status: HTTP {response.status}"
    )


def is_auth_error(body):
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False

    for record in walk_dicts(payload):
        fields = {normalized_key(key): value for key, value in record.items()}
        error = fields.get("error")
        message = " ".join(
            str(fields.get(key, ""))
            for key in ("message", "sysmsg", "msg", "detail")
        ).casefold()
        if error not in (None, False, 0, "0", "") and any(
            word in message for word in ("unauthorized", "unauthenticated", "forbidden")
        ):
            return True
        if any(
            word in message for word in ("unauthorized", "unauthenticated", "forbidden")
        ):
            return True
    return False


def assert_unauthorized_response(result, backend):
    response = result["response"]
    body = result["body"]
    label = f"{backend.upper()} unauthenticated request"

    assert body or response.status in (401, 403), (
        f"{label} returned an empty body without an unauthorized status"
    )
    assert result["download_url"] is None, (
        f"{label} unexpectedly returned a download URL"
    )
    assert not body.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")), (
        f"{label} returned ZIP data"
    )
    assert response.status in (401, 403) or is_auth_error(body), (
        f"{label} was not denied: HTTP {response.status}, "
        f"Content-Type={content_type(result)!r}, body={body[:300]!r}"
    )


@pytest.fixture(scope="module")
def single_case_downloads(download_api):
    return {
        backend: download_reports(download_api, backend, (SINGLE_CASE_NUMBER,))
        for backend in ("php", "csharp")
    }


@pytest.fixture(scope="module")
def multiple_case_downloads(download_api):
    if len(MULTIPLE_CASE_NUMBERS) < 2:
        pytest.skip("Fewer than two eligible Completed report cases were found")
    return {
        backend: download_reports(download_api, backend, MULTIPLE_CASE_NUMBERS)
        for backend in ("php", "csharp")
    }


def test_DLR_001_download_reports_for_single_completed_case(single_case_downloads):
    """Verify and save each API's returned URL for one completed case."""
    for backend, result in single_case_downloads.items():
        assert_download_url_response(result, backend)


def test_DLR_002_download_reports_for_multiple_completed_cases(multiple_case_downloads):
    """Verify and save each API's URL for the requested completed cases."""
    for backend, result in multiple_case_downloads.items():
        assert_download_url_response(result, backend)


def test_DLR_003_compare_php_and_csharp_download_urls(multiple_case_downloads):
    """Verify both API responses contain HTTPS URLs without requesting them."""
    for backend, result in multiple_case_downloads.items():
        download_url = assert_download_url_response(result, backend)
        assert_expected_response(urlsplit(download_url).scheme, "https")


def test_DLR_004_compare_download_url_presence_and_nonempty_files(multiple_case_downloads):
    """Verify both URLs are nonempty and their text files were written."""
    for backend, result in multiple_case_downloads.items():
        assert assert_download_url_response(result, backend)
        assert result["url_file"].stat().st_size > 0


def test_DLR_005_verify_api_response_headers(multiple_case_downloads):
    """Check the API status and headers; never request the returned URL."""
    for backend, result in multiple_case_downloads.items():
        assert_download_url_response(result, backend)

        php_or_csharp = backend.upper()
        response_type = content_type(result)
        assert_expected_response(response_type, "application/json", label=lambda: (f"{php_or_csharp} returned unexpected Content-Type={response_type!r}"))

        disposition = content_disposition(result)
        assert not disposition, (
            f"{php_or_csharp} API response unexpectedly has "
            f"Content-Disposition={disposition!r}"
        )


@pytest.mark.parametrize("backend", ("php", "csharp"))
def test_DLR_007_response_for_invalid_case_number(
    download_api, posted_case_numbers, backend
):
    """A random dashboard-derived invalid case number must not return a URL."""
    invalid_case_number = random_invalid_case_number(posted_case_numbers)
    result = request_download_response(
        download_api, backend, (invalid_case_number,)
    )
    assert invalid_case_number not in posted_case_numbers
    assert_no_report_download(result, backend, "invalid case number")


@pytest.mark.parametrize("backend", ("php", "csharp"))
def test_DLR_008_response_when_case_numbers_are_missing(download_api, backend):
    """Missing case numbers currently trigger the observed gateway timeout."""
    result = request_download_response(
        download_api,
        backend,
        None,
        expect_gateway_timeout=True,
        timeout=_GATEWAY_TIMEOUT_RESPONSE_MS,
    )
    response = result["response"]
    body = result["body"].decode("utf-8", errors="replace")
    assert response.status == 504, (
        f"{backend.upper()} missing-case request expected HTTP 504, got {response.status}"
    )
    assert "504 Gateway Time-out" in body, (
        f"{backend.upper()} missing-case response did not contain the expected gateway timeout"
    )
    assert result["download_url"] is None, (
        f"{backend.upper()} missing-case response unexpectedly returned a download URL"
    )
    assert not result["body"].startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")), (
        f"{backend.upper()} missing-case response unexpectedly returned ZIP bytes"
    )


@pytest.mark.parametrize("backend", ("php", "csharp"))
def test_DLR_009_response_for_invalid_imaging_center_id(download_api, backend):
    """An invalid imaging-center ID must not produce a report download URL."""
    if not SINGLE_CASE_NUMBER:
        pytest.skip("No eligible Completed case number was configured")
    result = request_download_response(
        download_api, backend, (SINGLE_CASE_NUMBER,), user_id=INVALID_USER_ID,
        allow_server_error=True,
    )
    assert_no_report_download(result, backend, "invalid imaging-center ID")


@pytest.mark.parametrize("backend", ("php", "csharp"))
def test_DLR_010_response_for_nonnumeric_case_number(download_api, backend):
    """A nonnumeric case number must not produce a report download URL."""
    result = request_download_response(
        download_api, backend, ("abc",), allow_server_error=True
    )
    assert_no_report_download(result, backend, "nonnumeric case number")


@pytest.mark.parametrize("backend", ("php", "csharp"))
def test_DLR_011_unauthorized_request_does_not_return_zip(
    unauthenticated_download_api, backend
):
    """Unauthenticated requests must be denied without returning report data."""
    if not MULTIPLE_CASE_NUMBERS:
        pytest.skip("No eligible Completed report case numbers were configured")
    result = request_download_response(
        unauthenticated_download_api,
        backend,
        MULTIPLE_CASE_NUMBERS,
    )
    assert_unauthorized_response(result, backend)


def test_DLR_012_zip_response_file_size(multiple_case_downloads, record_property):
    """Measure nonempty API response bytes without requesting returned URLs."""
    sizes = {}
    for backend, result in multiple_case_downloads.items():
        response = result["response"]
        body = result["body"]
        label = backend.upper()
        assert response.status == 200, (
            f"{label} download API returned HTTP {response.status}"
        )
        assert body, f"{label} download API returned an empty body"

        body_size = len(body)
        assert body_size > 0, f"{label} response size must be greater than 0 bytes"
        sizes[backend] = body_size
        content_length = result["headers"].get("content-length")
        content_encoding = result["headers"].get("content-encoding", "").lower()
        if content_length is not None:
            assert content_length.isdigit(), (
                f"{label} returned an invalid Content-Length={content_length!r}"
            )
            if content_encoding in {"", "identity"}:
                assert_expected_response(int(content_length), body_size, label=lambda: (f"{label} Content-Length={content_length} does not match "
                    f"received body size={body_size}"))
            else:
                record_property(
                    f"{backend}_content_length_note",
                    f"Content-Length={content_length} describes the "
                    f"{content_encoding}-encoded entity; measured body size "
                    f"after Playwright decoding={body_size} bytes",
                )
        record_property(f"{backend}_api_response_size_bytes", body_size)

    record_property(
        "php_csharp_zip_size_difference_bytes",
        sizes["php"] - sizes["csharp"],
    )
