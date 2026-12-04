import json
from html.parser import HTMLParser

import pytest
import requests

import case_create as case
from case_create import report_value, write_results_html


class ParsedReport(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def test_html_report_contains_evidence_and_escapes_untrusted_text(tmp_path):
    attack = '<script>alert("payload")</script>'
    row = {'Case Number': '42', '_patient_mrn': 'TEST-MRN', 'Execution Status': 'FAIL',
           'Error Details': attack, 'Order Type': 'After', 'ORU Type': 'No ORU',
           '_api_calls': [{'method': 'POST', 'url': 'https://example.invalid/order', 'status_code': 400,
                           'elapsed_seconds': 1.25, 'headers': {'Authorization': 'PRIVATE-TOKEN'},
                           'json_payload': {'Notes': attack}, 'response_text': json.dumps({'message': attack})}]}
    path = tmp_path / 'report.html'
    write_results_html([row], path)
    html = path.read_text()
    assert attack not in html
    assert '&lt;script&gt;' in html
    assert 'PRIVATE-TOKEN' not in html
    assert 'HTTP 400' in html and 'TEST-MRN' in html and '1.25s' in html
    parser = ParsedReport()
    parser.feed(html)
    assert len([tag for tag, attrs in parser.tags if tag == 'script']) == 1
    assert not any(tag == 'script' and 'src' in attrs for tag, attrs in parser.tags)
    assert any(tag == 'details' and attrs.get('class') == 'operation post' for tag, attrs in parser.tags)
    assert not path.with_suffix('.html.tmp').exists()


def test_report_omits_pdf_payload_and_redacts_signed_urls():
    value = report_value({'Reports': [{'ContentType': 'PDFBASE64', 'Content': 'A' * 1000}],
                          'url': 'https://example.invalid/file?X-Amz-Signature=secret-signature&part=2'})
    assert '1000 characters' in value['Reports'][0]['Content']
    assert 'secret-signature' not in value['url']
    assert 'part=2' in value['url']


@pytest.mark.parametrize('http_status', [200, 500])
def test_api_capture_records_http_call_once_even_on_error(monkeypatch, http_status):
    class Response:
        status_code = http_status
        text = '{"message":"test"}'
        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError('Server failed', response=self)
    capture = []
    monkeypatch.setattr(case, '_REPORT_API_CALLS', capture)
    monkeypatch.setattr(case, 'write_api_response_log', lambda *a: None)
    monkeypatch.setattr(requests, 'request', lambda **kw: Response())
    if http_status == 500:
        with pytest.raises(requests.HTTPError):
            case.api_request('POST', case.ROUTING_URL, headers={'Authorization': 'secret'}, json_payload={'search_by': 'mrn'})
    else:
        case.api_request('POST', case.ROUTING_URL, headers={'Authorization': 'secret'}, json_payload={'search_by': 'mrn'})
    assert len(capture) == 1
    assert capture[0]['status_code'] == http_status
    assert capture[0]['response_text'] == {'message': 'test'}
    assert capture[0]['headers']['Authorization'] == '[REDACTED]'


def test_report_refresh_replaces_previous_results(tmp_path):
    path = tmp_path / 'report.html'
    write_results_html([{'Case Number': 'FIRST', 'Execution Status': 'FAIL'}], path)
    write_results_html([{'Case Number': 'SECOND', 'Execution Status': 'PASS'}], path)
    html = path.read_text()
    assert 'FIRST' not in html and 'Case SECOND' in html
