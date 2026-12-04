"""Retain report history and clean up only verified study uploads."""
from datetime import datetime
from pathlib import Path

import pytest

import case_create as case


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    sheet = tmp_path / 'orm_oru_workflow_input.csv'
    sheet.write_text('Patient_MRN,Patient_Name,Patient_Accession,HL7_Order,oru_check\nM,N,A,,\n')
    monkeypatch.setattr(case, 'INPUT_SHEET_PATH', str(sheet))
    monkeypatch.setattr(case, 'OUTPUT_RESULT_PATH', str(tmp_path))
    monkeypatch.setattr(case, 'CASE_DETAILS_EXCEL', str(tmp_path / 'custom_summary.xlsx'))
    monkeypatch.setattr(case, 'Sample_studies_path', str(tmp_path))
    monkeypatch.setattr(case, 'Anonymized_studies_targetpath', str(tmp_path / 'anonymous'))
    monkeypatch.setattr(case, 'anonymize_primary_study', lambda row: [])
    monkeypatch.setattr(case, 'read_studies_from_output_folders', lambda folders: [])
    monkeypatch.setattr(case, 'create_case', lambda *a: {'caseId': 1, 'caseNumber': 2})
    return tmp_path


def test_run_preserves_all_existing_outputs_and_unrelated_files(workflow):
    names = [
        'case_execution_results_20261130_123000_123456.xlsx',
        'orm_execution_results_20261130_123000_123456.html',
        'oru_execution_results_20261130_123000.xlsx',
        'orm_execution_results_20261130_123000_123456.xlsx.tmp.xlsx',
        'orm_execution_results_20261130_123000_123456.html.tmp',
        'update_only_validation_20261130_123000.json',
        'custom_summary.xlsx', 'notes.txt', 'orm_oru_config.json',
    ]
    for name in names:
        (workflow / name).write_bytes(b'original contents')
    logs = workflow / 'logs'
    logs.mkdir()
    (logs / names[0]).write_bytes(b'original log')
    case.run_case_workflow()
    assert all((workflow / name).read_bytes() == b'original contents' for name in names)
    assert (logs / names[0]).read_bytes() == b'original log'


def test_each_run_retains_previous_reports_even_with_identical_clock(workflow, monkeypatch):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 11, 30, 12, 30)
            return value if tz is None else value.replace(tzinfo=tz)
    monkeypatch.setattr(case, 'datetime', FrozenDatetime)
    first, first_path = case.run_case_workflow()
    original_excel = Path(first_path).read_bytes()
    original_html = Path(first_path).with_suffix('.html').read_bytes()
    second, second_path = case.run_case_workflow()
    assert first[0]['Execution Status'] == second[0]['Execution Status'] == 'PASS'
    assert first_path != second_path
    assert Path(first_path).read_bytes() == original_excel
    assert Path(first_path).with_suffix('.html').read_bytes() == original_html
    assert Path(second_path).exists()
    assert Path(second_path).with_suffix('.html').exists()


def test_setup_failure_retains_previous_reports(workflow, monkeypatch):
    _, path = case.run_case_workflow()
    original = Path(path).read_bytes()
    def fail():
        raise ValueError('Invalid input sheet')
    monkeypatch.setattr(case, 'load_hl7_input_sheet', fail)
    with pytest.raises(ValueError, match='Invalid input sheet'):
        case.run_case_workflow()
    assert Path(path).read_bytes() == original
    assert Path(path).with_suffix('.html').exists()


def test_run_does_not_follow_existing_report_symlinks(workflow):
    target = workflow / 'notes.txt'
    target.write_text('original notes')
    link = workflow / 'orm_execution_results_20261130_123000.html'
    link.symlink_to(target)
    case.run_case_workflow()
    assert link.is_symlink()
    assert target.read_text() == 'original notes'


@pytest.mark.parametrize('outcome', ['success', 'case_failure', 'upload_failure',
                                     'partial_upload', 'verify_failure', 'disabled'])
def test_study_cleanup_happens_after_verified_upload(workflow, monkeypatch, outcome):
    import requests

    def block_network(*args, **kwargs):
        raise AssertionError('Offline test must not call live APIs')

    monkeypatch.setattr(requests.sessions.Session, 'request', block_network)
    source = workflow / 'samples'
    source.mkdir()
    original = source / 'original.dcm'
    original.write_bytes(b'original study')
    folder = workflow / 'anonymous' / 'Primary-test'
    folder.mkdir(parents=True)
    dicom = folder / 'image.dcm'
    dicom.write_bytes(b'anonymized study')
    unrelated = folder.parent / 'keep.txt'
    unrelated.write_text('keep')
    study = {'study_instance_uid': '1.2.3', 'image_count': 1,
             'folder_path': str(folder), 'dicom_files': [str(dicom)]}
    monkeypatch.setattr(case, 'Sample_studies_path', str(source))
    monkeypatch.setattr(case, 'DELETE_ANONYMIZED_FOLDER_AFTER_SUCCESS', outcome != 'disabled')
    monkeypatch.setattr(case, 'POST_UPLOAD_STUDY_SETTLE_SECONDS', 0)
    monkeypatch.setattr(case, 'anonymize_primary_study', lambda row: [str(folder)])
    monkeypatch.setattr(case, 'read_studies_from_output_folders', lambda folders: [study])
    monkeypatch.setattr(case, 'check_study_in_docpanel', lambda uid: None)

    def upload(study):
        assert dicom.exists()
        if outcome == 'upload_failure':
            raise RuntimeError('Upload failed')
        return 0 if outcome == 'partial_upload' else 1

    def verify(uid):
        assert dicom.exists()
        if outcome == 'verify_failure':
            raise RuntimeError('Verification failed')

    def create(*args):
        assert folder.exists() == (outcome == 'disabled')
        if outcome == 'case_failure':
            raise RuntimeError('Case creation failed after upload')
        return {'caseId': 1, 'caseNumber': 2}

    monkeypatch.setattr(case, 'upload_study_to_dcm4chee', upload)
    monkeypatch.setattr(case, 'verify_study_in_dcm4chee', verify)
    monkeypatch.setattr(case, 'create_case', create)
    results, _ = case.run_case_workflow()
    assert results[0]['Execution Status'] == (
        'PASS' if outcome in ('success', 'disabled') else 'FAIL')
    assert folder.exists() == (outcome in (
        'upload_failure', 'partial_upload', 'verify_failure', 'disabled'))
    assert original.read_bytes() == b'original study'
    assert unrelated.read_text() == 'keep'
