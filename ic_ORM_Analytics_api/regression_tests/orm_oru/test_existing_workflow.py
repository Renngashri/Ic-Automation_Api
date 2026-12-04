"""Existing mode must never anonymize, upload DICOM, or create a case."""
import csv
import copy
from pathlib import Path

import pytest
import requests

import case_create as case
import orm_workflow as orm
import oru_workflow as oru


@pytest.fixture(autouse=True)
def block_live_network(monkeypatch):
    def reject(*args, **kwargs):
        raise AssertionError('Offline test attempted a live API')
    monkeypatch.setattr(requests.sessions.Session, 'request', reject)


@pytest.fixture
def primary():
    return {'case_id': 123, 'case_number': 456, 'patent_id': 'MRN-EXISTING',
            'assession_number': 'ACC-EXISTING', 'patent_name': 'Old patient name',
            'study_instance_id': '1.2.3', 'study_date': '2026-11-30',
            'modality': 'CT', 'patent_gender': 'Female', 'status': 'unassigned'}


@pytest.mark.parametrize('entrypoint', ['case', 'orm', 'oru'])
@pytest.mark.parametrize('orm_mode,oru_mode', [('Existing', 'Existing'), ('Existing', ''), ('', 'Existing'), ('Before', 'Existing'), ('After', 'Existing'), ('Simultaneous', 'Existing'), ('Existing', 'Before'), ('Existing', 'After'), ('Existing', 'Simultaneous')])
def test_existing_runs_only_enabled_integrations(tmp_path, monkeypatch, primary, entrypoint, orm_mode, oru_mode):
    sheet = tmp_path / 'orm_oru_workflow_input.csv'
    with sheet.open('w', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['Patient_MRN', 'Patient_Name', 'Patient_Accession', 'HL7_Order', 'oru_check'])
        writer.writerow(['MRN-EXISTING', 'CSV patient name', 'ACC-EXISTING', orm_mode, oru_mode])
    monkeypatch.setattr(case, 'INPUT_SHEET_PATH', str(sheet))
    monkeypatch.setattr(case, 'OUTPUT_RESULT_PATH', str(tmp_path))
    monkeypatch.setattr(case, 'Sample_studies_path', str(tmp_path / 'missing-sources'))
    monkeypatch.setattr(case, 'Anonymized_studies_targetpath', str(tmp_path / 'not-created'))
    calls = []
    def forbidden(*args, **kwargs):
        pytest.fail('Existing mode invoked new-case/DICOM logic')
    for name in ('anonymize_primary_study', 'read_studies_from_output_folders', 'check_study_in_docpanel',
                 'upload_study_to_dcm4chee', 'verify_study_in_dcm4chee', 'create_case', 'delete_output_folders'):
        monkeypatch.setattr(case, name, forbidden)
    def routing(row, capture):
        assert row['patient_mrn'] == 'MRN-EXISTING'
        calls.append('routing')
        return [primary]
    monkeypatch.setattr(case, 'fetch_routing_primaries', routing)
    def settings(capture):
        calls.append('settings')
        return 1
    monkeypatch.setattr(orm, 'apply_orm_matched_state', settings)
    def order(row, studies, timing, capture):
        assert row['patient_mrn'] == 'MRN-EXISTING'
        assert row['patient_accession'] == 'ACC-EXISTING'
        assert row['patient_name'] == 'CSV patient name'
        assert studies[0]['study_instance_uid'] == '1.2.3'
        assert studies[0]['study_date'] == '20261130'
        assert studies[0]['patient_sex'] == 'F'
        calls.append('ORM')
        return {'success': True, '_http_status_code': 200}
    def report(row, timing, capture):
        assert row['patient_name'] == 'CSV patient name'
        calls.append('ORU')
        return {'success': True, '_http_status_code': 200}
    monkeypatch.setattr(orm, 'send_hl7_request', order)
    monkeypatch.setattr(oru, 'send_report_request', report)
    def verify(row, case_id, number, order_capture, report_capture, capture):
        assert case_id == '123' and number == '456'
        assert ('ORM' in calls) == (orm_mode == 'Existing')
        assert ('ORU' in calls) == (oru_mode == 'Existing')
        assert 'orm_matched_state' not in order_capture
        calls.append('validation')
        capture['status'] = 'Successfully updated'
    monkeypatch.setattr(case, 'verify_case_updates', verify)
    runner = {'case': case.run_case_workflow, 'orm': orm.run_orm_workflow, 'oru': oru.run_oru_workflow}[entrypoint]
    results, path = runner()
    case.assert_workflow_results(results, path)
    assert calls.count('settings') == 0
    assert calls.count('routing') == 1
    assert calls[-1] == 'validation'
    assert results[0]['Case Mode'] == 'Existing'
    assert results[0]['Case Number'] == '456'
    assert results[0]['Case create response'] == 'Skipped (Existing case)'
    assert Path(path).with_suffix('.html').exists()
    assert not (tmp_path / 'not-created').exists()


@pytest.mark.parametrize('candidate_mode', ['missing', 'wrong_accession', 'ambiguous', 'wrong_mrn'])
def test_existing_lookup_requires_unique_mrn_and_accession(monkeypatch, primary, candidate_mode):
    candidates = [primary]
    if candidate_mode == 'missing':
        candidates = []
    elif candidate_mode == 'wrong_accession':
        primary['assession_number'] = 'OTHER'
    elif candidate_mode == 'wrong_mrn':
        primary['patent_id'] = 'OTHER'
    else:
        candidates.append(copy.deepcopy(primary))
    monkeypatch.setattr(case, 'fetch_routing_primaries', lambda *a: candidates)
    with pytest.raises(AssertionError, match='requires exactly one case'):
        case.resolve_existing_case({'patient_mrn': 'MRN-EXISTING', 'patient_accession': 'ACC-EXISTING', 'hl7_order': 'Existing'}, {})


def test_existing_oru_only_does_not_require_study_metadata(monkeypatch, primary):
    for key in ('study_instance_id', 'modality', 'study_date'):
        del primary[key]
    monkeypatch.setattr(case, 'fetch_routing_primaries', lambda *a: [primary])
    result = case.resolve_existing_case({'patient_mrn': 'MRN-EXISTING', 'patient_accession': 'ACC-EXISTING', 'hl7_order': 'No ORM'}, {})
    assert result == ('123', '456', [])


@pytest.mark.parametrize('orm_mode,oru_mode', [('Existing', 'After'), ('Before', 'Existing'), ('Existing', 'Simultaneous')])
def test_existing_ignores_other_column_timing(tmp_path, monkeypatch, orm_mode, oru_mode):
    sheet = tmp_path / 'orm_oru_workflow_input.csv'
    sheet.write_text('Patient_MRN,Patient_Name,Patient_Accession,HL7_Order,oru_check\nM,N,A,{},{}\n'.format(orm_mode, oru_mode))
    monkeypatch.setattr(case, 'INPUT_SHEET_PATH', str(sheet))
    row = case.load_hl7_input_sheet()[0]
    assert row['hl7_order'] == ('Existing' if orm_mode == 'Existing' else 'No ORM')
    assert row['oru_order'] == ('Existing' if oru_mode == 'Existing' else 'No ORU')


@pytest.mark.parametrize('value', ['existing', 'Existing', ' EXISTING '])
def test_existing_value_is_case_insensitive(value):
    assert case.normalize_hl7_order(value) == 'Existing'
    assert case.normalize_oru_check(value, 'No ORM') == 'Existing'


def test_mixed_csv_applies_setting_only_to_new_case_rows(tmp_path, monkeypatch):
    sheet = tmp_path / 'mixed.csv'
    sheet.write_text('Patient_MRN,Patient_Name,Patient_Accession,HL7_Order,oru_check\nNEW,Name,A,After,\nOLD,Name,B,Existing,\n')
    monkeypatch.setattr(case, 'INPUT_SHEET_PATH', str(sheet))
    monkeypatch.setattr(case, 'Sample_studies_path', str(tmp_path))
    monkeypatch.setattr(case, 'Anonymized_studies_targetpath', str(tmp_path / 'dicom'))
    monkeypatch.setattr(case, 'OUTPUT_RESULT_PATH', str(tmp_path))
    settings_calls = []
    monkeypatch.setattr(orm, 'apply_orm_matched_state', lambda capture: settings_calls.append('settings') or 1)
    monkeypatch.setattr(case, 'anonymize_primary_study', lambda row: [])
    monkeypatch.setattr(case, 'read_studies_from_output_folders', lambda folders: [])
    monkeypatch.setattr(case, 'create_case', lambda *a: {'caseId': 1, 'caseNumber': 2})
    monkeypatch.setattr(case, 'resolve_existing_case', lambda *a: ('123', '456', []))
    monkeypatch.setattr(orm, 'send_hl7_request', lambda *a: {'success': True, '_http_status_code': 200})
    verified = []
    def verify(row, case_id, number, orm_capture, report_capture, capture):
        verified.append(row['patient_mrn'])
        if row['patient_mrn'] == 'NEW':
            assert orm_capture['orm_matched_state'] == 1
        else:
            assert 'orm_matched_state' not in orm_capture
        capture['status'] = 'Successfully updated'
    monkeypatch.setattr(case, 'verify_case_updates', verify)
    results, path = case.run_case_workflow()
    case.assert_workflow_results(results, path)
    assert settings_calls == ['settings']
    assert verified == ['NEW', 'OLD']
    assert results[1]['ORM Matched State'] == 'Skipped (Existing case)'
    assert results[1]['Dashboard Validation'] == 'Skipped (Existing case)'
    assert results[1]['ORM Settings Response'] == 'Skipped (Existing case)'
