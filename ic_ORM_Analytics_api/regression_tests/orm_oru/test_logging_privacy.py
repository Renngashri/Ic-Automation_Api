"""Regression checks for both persistent log sinks, without live API calls."""
import io
import json
import logging

import pytest
import requests

import case_create as case
from case_create import PrivacyFormatter, api_metadata


SECRETS = ['PATIENT_PRIVATE_NAME', 'MRN_PRIVATE_123', 'ACCESSION_PRIVATE_456',
           'PRIVATE_TOKEN_ABC', 'PDF_PRIVATE_BASE64', 'PRIVATE_PATH_789']


def test_formatter_discards_messages_arguments_tracebacks_and_stack():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(PrivacyFormatter())
    logger = logging.Logger('privacy-test')
    logger.addHandler(handler)
    try:
        raise ValueError(' '.join(SECRETS))
    except ValueError:
        logger.exception('Patient %s', SECRETS, stack_info=True,
                         extra={'safe_event': SECRETS[0], 'method': SECRETS[1]})
    output = stream.getvalue()
    assert not any(secret in output for secret in SECRETS)
    data = json.loads(output)
    assert data['level'] == 'ERROR'
    assert data['event'] == 'workflow_event'
    assert 'Traceback' not in output
    assert 'method' not in data


@pytest.mark.parametrize('status', [200, 400])
def test_api_file_logs_contain_metadata_only(tmp_path, monkeypatch, status):
    main = tmp_path / 'main.log'
    api = tmp_path / 'api.jsonl'
    handler = logging.FileHandler(main, encoding='utf-8')
    handler.setFormatter(PrivacyFormatter())
    logger = logging.getLogger()
    logger.addHandler(handler)
    monkeypatch.setattr(case, 'API_RESPONSE_LOG_FILE', str(api))
    monkeypatch.setattr(case, '_REPORT_API_CALLS', None)
    payload = {'PatientName': SECRETS[0], 'MRN': SECRETS[1], 'Accession': SECRETS[2],
               'Content': SECRETS[4], 'unknown': {'unlabelled': SECRETS}}

    class Response:
        status_code = status
        text = json.dumps(payload)
        def raise_for_status(self):
            if status >= 400:
                raise requests.HTTPError(' '.join(SECRETS), response=self)

    def request(**kwargs):
        # Privacy changes must not modify the actual API request.
        assert kwargs['json'] == payload
        assert kwargs['headers']['Authorization'] == SECRETS[3]
        return Response()

    monkeypatch.setattr(requests, 'request', request)
    try:
        kwargs = dict(headers={'Authorization': SECRETS[3]}, json_payload=payload,
                      data=' '.join(SECRETS))
        url = 'https://example.invalid/' + SECRETS[5] + '?mrn=' + SECRETS[1]
        if status >= 400:
            with pytest.raises(requests.HTTPError):
                case.api_request('POST', url, **kwargs)
        else:
            assert case.api_request('POST', url, **kwargs).text == json.dumps(payload)
        # Arbitrary library/free-text messages also reach these handlers safely.
        logger.warning(' '.join(SECRETS))
        handler.flush()
        combined = main.read_text() + api.read_text()
        assert not any(secret in combined for secret in SECRETS)
        for line in api.read_text().splitlines():
            record = json.loads(line)
            assert set(record) == {'timestamp', 'method', 'status_code', 'elapsed_seconds'}
            assert record['method'] == 'POST' and record['status_code'] == status
        events = [json.loads(line)['event'] for line in main.read_text().splitlines()]
        assert ('api_failure' if status >= 400 else 'api_response') in events
    finally:
        logger.removeHandler(handler)
        handler.close()


def test_json_writer_rejects_unknown_fields_and_untyped_metadata(tmp_path, monkeypatch):
    path = tmp_path / 'api.jsonl'
    monkeypatch.setattr(case, 'API_RESPONSE_LOG_FILE', str(path))
    case.write_api_response_log({'timestamp': SECRETS[0], 'method': SECRETS[1],
                                 'status_code': SECRETS[2], 'elapsed_seconds': float('nan'),
                                 'headers': {'Authorization': SECRETS[3]},
                                 'response_text': SECRETS[4], 'error': SECRETS[5]})
    assert set(json.loads(path.read_text())) == {'timestamp'}
    assert not any(secret in path.read_text() for secret in SECRETS)
    assert set(api_metadata({'status_code': True, 'elapsed_seconds': True})) == {'timestamp'}


def test_progress_output_does_not_print_patient_identifiers(capsys):
    case.write_stdout(' '.join(SECRETS))
    captured = capsys.readouterr()
    assert not any(secret in captured.out + captured.err for secret in SECRETS)
