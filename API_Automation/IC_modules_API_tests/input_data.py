"""IC module inputs: edit test data in ic_config.json and this module."""
import json
from copy import deepcopy
from pathlib import Path

import pytest
from settings_loader import (
    ENV_PATH,
    PROJECT_ROOT,
    analytics_origin,
    get_setting as _shared_get_setting,
    read_saved_settings,
    redact_sensitive_text,
)

CONFIG_PATH = Path(__file__).with_name("ic_config.json")
try:
    CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError) as exc:
    raise RuntimeError("Unable to load IC test configuration from {}".format(CONFIG_PATH)) from exc
if not isinstance(CONFIG, dict):
    raise ValueError("{} must contain a JSON object".format(CONFIG_PATH))


def get_setting(name, default=None):
    return _shared_get_setting(name, CONFIG.get(name, default))


BASE_URL = get_setting("BASE_URL", "").strip().rstrip("/")
ANALYTICS_BASE_URL = analytics_origin(BASE_URL)
WORKSPACE_API_URL = ANALYTICS_BASE_URL + "/docpanel-platformworkspace-api/api/v2"
LOGIN_GATEWAY_URL = ANALYTICS_BASE_URL + "/docpanel-auth0-gateway"
MARKETPLACE_API_URL = BASE_URL + "/r4r-marketplace-api/public/index.php/api/v1"
BEARER_TOKEN = get_setting("BEARER_TOKEN", "").strip()
IC_EMAIL = get_setting("IC_EMAIL", "")
IC_PASSWORD = get_setting("IC_PASSWORD", "")
ASSIGN_CASE_CASE_NUMBER = CONFIG["ASSIGN_CASE_CASE_NUMBER"]
ADD_RADIOLOGIST_CASE_NUMBER = CONFIG["ADD_RADIOLOGIST_CASE_NUMBER"]
ADD_TIME_CASE_NUMBER = CONFIG["ADD_TIME_CASE_NUMBER"]
CASE_DETAIL_CASE_NUMBER = CONFIG["CASE_DETAIL_CASE_NUMBER"]
OPEN_DOCUMENT_CASE_NUMBER = CONFIG["OPEN_DOCUMENT_CASE_NUMBER"]
DOCUMENT_CASE_NUMBERS = CONFIG["DOCUMENT_CASE_NUMBERS"]
SPLIT_CASE_NUMBERS = CONFIG.get("SPLIT_CASE_NUMBERS", "")
CANCEL_ADDENDUM_PENDING_CASE_NUMBERS = CONFIG["CANCEL_ADDENDUM_PENDING_CASE_NUMBERS"]
CANCEL_ADDENDUM_COMPLETED_CASE_NUMBERS = CONFIG["CANCEL_ADDENDUM_COMPLETED_CASE_NUMBERS"]
SET_PRIORITY_CASE_NUMBERS = CONFIG["SET_PRIORITY_CASE_NUMBERS"]
ADDENDUM_REQUEST_CASE_NUMBERS = CONFIG["ADDENDUM_REQUEST_CASE_NUMBERS"]
CANCEL_ADDENDUM_NONEXISTENT_CASE_ID = CONFIG["CANCEL_ADDENDUM_NONEXISTENT_CASE_ID"]
CASE_INSTRUCTION_CASE_NUMBERS = get_setting(
    "CASE_INSTRUCTION_CASE_NUMBERS", CONFIG.get("CASE_INSTRUCTION_CASE_NUMBERS", "")
)
ICMODULES_CASE_INSTRUCTION_CASE_NUMBERS = get_setting(
    "ICMODULES_CASE_INSTRUCTION_CASE_NUMBERS",
    CONFIG.get("ICMODULES_CASE_INSTRUCTION_CASE_NUMBERS", ""),
)
MOVE_TO_RTA_CASE_NUMBERS = get_setting(
    "MOVE_TO_RTA_CASE_NUMBERS", CONFIG.get("MOVE_TO_RTA_CASE_NUMBERS", "")
)
ICMODULES_MOVE_TO_RTA_CASE_NUMBERS = get_setting(
    "ICMODULES_MOVE_TO_RTA_CASE_NUMBERS",
    CONFIG.get("ICMODULES_MOVE_TO_RTA_CASE_NUMBERS", ""),
)


# Login API identities, URL defaults and non-secret request inputs.
LOGIN_API_CONFIG = {
    "base_url": BASE_URL + "/r4r-marketplace-api/public/index.php/api/v3",
    "gateway_url": LOGIN_GATEWAY_URL,
    "role_lookup_email": "shripalanivel@gmail.com",
    "auth0_email": "shripalanivel@gmail.com",
    "auth0_role": "4",
    "password_email": get_setting("IC_EMAIL", ""),
    "password_role": get_setting("LOGIN_ROLE", "1"),
    "verification_email": "DavidBrown@gmail.com",
    "verification_role": "2",
    "registration_email": get_setting("LOGIN_PTC_007_EMAIL", "testvaishu@gmail.com"),
    "registration_source": "Auth0",
    "consumer_email": "testpatient100@gmail.com",
    "consumer_role": "3",
    "token_path": get_setting("LOGIN_TOKEN_PATH", "access_token"),
}


# --------------------------------------------------------------------------
# IC modules: Move-to-RTA API settings
# --------------------------------------------------------------------------
RTA_CONFIG = {
    "img_center_id": 4110,
    "ready_case_source": {
        "url": MARKETPLACE_API_URL + "/case/imaging_center/readytoassign/4159"
    },
    "timestamp_contract": {
        "field": "initial_rta_datetime",
        "ready_status": "readytoassign",
        "naive_timezone_offset_minutes": 0,
        "clock_tolerance_seconds": 30,
        "backend_timing_tolerance_seconds": 30
    },
    "migration_contract": {
        "status_codes": {"php": 200, "csharp": 200},
        "success_messages": {
            "updated": ["Successfully updated", "Updated successfully", "Update successful"],
            "moved_to_ready_to_assign": [
                "successfully cases are moved to the ready to assign status",
                "Cases successfully moved to ready to assign status",
                "Cases moved to the ready to assign status successfully"
            ]
        }
    },
    "endpoints": {
        "php": MARKETPLACE_API_URL + "/case/update_ready_to_assign_for_ic_cases/{img_center_id}",
        "csharp": WORKSPACE_API_URL + "/case/update_ready_to_assign_for_ic_cases/{img_center_id}"
    },
    "case_source": {
        "backend": "php",
        "method": "GET",
        "url": MARKETPLACE_API_URL + "/case/imaging_center/unassigned/4159",
        "token_env": "BEARER_TOKEN",
        "params": {
            "date_sort": "desc",
            "limit": 5000,
            "offset": 0,
            "tag_order": "",
            "fetch_sequence": "true"
        },
        "body": None,
        "records_path": "content",
        "id_field": "case_id",
        "center_field": "img_center_id",
        "status_field": "case_status",
        "unassigned_status": "unassigned"
    }
}


def load_rta_config():
    """Return independent settings from this module's IC inputs."""
    settings = deepcopy(RTA_CONFIG)
    settings["ready_case_source"] = dict(settings["case_source"], **settings["ready_case_source"])
    return settings


# Hold-status tests consume configured cases in order; successful hold scenarios
# move those cases out of Ready To Assign.
HOLD_CONFIG = {
    "case_numbers": get_setting(
        "HOLD_CASE_NUMBERS",
        "2071902, 2071904, 2071905, 2071906, 2071907, 2071909, 2071910, 2071911, 2071912, 2071913, 2071914, 2071916, 2071917, 2071919, 2071920, 2071926, 2071927, 2071928, 2071930, 2071932, 2071934, 2071935, 2071938, 2071939, 2071943, 2071944, 2071945, 2071948, 2071949, 2071950"),
}


# IC API rows 46/50 and PlatformWorkspace API row 75: case instructions.
# Share the existing authorized IC tokens/case source; keep request data here.
CASE_INSTRUCTION_CONFIG = {
    "img_center_id": RTA_CONFIG["img_center_id"],
    "case_source": deepcopy(RTA_CONFIG["case_source"]),
    "timeout_ms": 30000,
    "ui": {
        "detail_url": BASE_URL + "/web/#/icCaseDetail/{case_id}/Unassigned%20Cases",
        "case_root": "#caseDetailPageId",
        "section": '#studyCase .border-line:has(h4:text-is("Case Instruction"))',
        "summary": 'span[ng-mouseover*="tooltipinstruction"]',
        "open_modal": '[ng-click="openInstruction()"]:visible',
        "modal": "#commoninstructionmodal",
        "rows": "#Instructtbody > tr",
        "empty_text": "N/A",
        "summary_length": 60,
        "timeout_ms": 20000,
    },
    "author": {
        "User": get_setting("CASE_INSTRUCTION_USER", "Rengashri Palanivel"),
        "UserId": int(get_setting("CASE_INSTRUCTION_USER_ID", "3357")),
        "EventType": "os_supervisor",
        "InstructionType": "User Defined",
    },
    "backends": {
        "php": {"endpoint": MARKETPLACE_API_URL + "/case/{case_id}"},
        "csharp": {"endpoint": WORKSPACE_API_URL + "/case/instruction/{case_id}"},
    },
    "detail_endpoint": MARKETPLACE_API_URL + "/case/{case_id}",
    "detail_params": {"user_id": get_setting("SPLIT_USER_ID", "4159")},
    "detail_contract": {
        "rows_path": "content", "id_field": "case_id", "center_field": "img_center_id",
        "status_field": "case_status", "study_field": "study_id", "instructions_field": "instructions",
    },
    "success_contract": {"status_code": 200, "error_path": "response.error", "error_value": 0},
    "scenarios": {
        "INS_001": {"label": "valid_user_defined_instruction", "texts": ["test"], "show": True},
        "INS_002": {"label": "special_characters", "texts": ["Check <>&\"' / \\ + = % # @ ! ?"], "show": True},
        "INS_003": {"label": "unicode_characters", "texts": ["Patient note: café, naïve, résumé — follow-up"], "show": True},
        "INS_004": {"label": "multiple_instructions", "texts": ["First instruction", "Second instruction"], "show": True},
        "INS_005": {"label": "show_true", "texts": ["Visible instruction"], "show": True},
        "INS_006": {"label": "show_false", "texts": ["Hidden instruction"], "show": False},
        "INS_007": {"label": "delete_existing_instructions", "texts": [], "seed_existing": True},
        "INS_008": {"label": "delete_already_empty", "texts": []},
        "INS_009": {"label": "empty_instruction_validation", "texts": [""], "show": True},
        "INS_010": {"label": "whitespace_instruction_validation", "texts": ["   \t\n"], "show": True},
    },
}


def load_case_instruction_config():
    return deepcopy(CASE_INSTRUCTION_CONFIG)


# Study information case selection; the APIs resolve its case ID and study IDs.
STUDY_INFORMATION_CONFIG = {
    "case_number": get_setting(
        "STUDY_CASE_NUMBER", CONFIG.get("STUDY_CASE_NUMBER", "2071867")
    ),
    # Confirmed absent with GET before STUDY_011 sends a PUT.
    "nonexistent_case_id": get_setting("STUDY_NONEXISTENT_CASE_ID", "2147483647"),
    # Set reject/accept when the API's validation policy is known. Observe records
    # the outcome and still verifies persistence and restores accepted bad inputs.
    "validation_policy": {"STUDY_012": "observe", "STUDY_013": "observe"},
    "invalid_contact": "invalid-phone",
    "invalid_dosage": {"ContrastDosage": "not-a-number", "RadiationDosage": "invalid"},
}


OPEN_DOCUMENT_CONFIG = {
    "endpoint": MARKETPLACE_API_URL + "/getfilecontent",
    "method": "POST",  # Confirmed working Postman method; GET returns HTTP 405.
    "reference_field": "fileurl",
    "reference_location": "json",
    "extra_params": {},
    "timeout_ms": 30000,
    "pdf_url": get_setting("OPEN_PDF_URL", "https://s3.amazonaws.com/r4r-dev-files/v0.1/reports_data/4110/DocPanel-MRNPID_SEP16_07-118544-09-16-2026.pdf"),
    "non_pdf_url": get_setting("OPEN_NON_PDF_URL", ""),
    "supported_extensions": ["png", "jpg", "jpeg", "gif", "txt", "csv", "xlsx", "docx"],
    # Binary responses are used directly. For a base64 JSON envelope, configure
    # the dotted path to its encoded content (e.g. content.filecontent).
    "base64_content_path": "",
    # Optional known source hashes: {document_url: sha256_hex}. Useful for
    # verifying exact identity when storage denies anonymous source downloads.
    "expected_sha256": {},
    "invalid_reference": "not-a-valid-document-reference",
    # OPEN_008 follows the supplied protected-endpoint requirement.
    "authentication_required": True,
    "ui": {
        "case_root": "#caseDetailPageId",
        "attachment_heading": ".documentOutDiv h5.documentlink",
        # Optional second click when the first click opens an attachment preview.
        "open_in_new_tab_selector": 'span.ic-button-text:text-is("Open in New tab"):visible',
    },
}


# Split-case URLs, credentials, response field paths and fresh input data are
# supplied by this input module; example: docs/ic_split_cases.example.json.
SPLIT_CASE_CONFIG = {
    "timeout_ms": 45000,
    "ui": {
        "detail_url": BASE_URL + "/web/#/icCaseDetail/{case_id}/{tab}",
        "tabs": {"unassigned": "Unassigned Cases", "readytoassign": "Ready to Assign"},
        "case_root": "#caseDetailPageId",
        "actions_button": "Actions",
        "open_split": '[ng-click*="fnOpenSplitCaseModal"]:visible',
        "modal": "#modalSplitcase",
        "submit_button": "Split Case",
        "success_modal": "#MergeSplitCaseSuccess",
        "success_text": "successfully split",
        "study_checkboxes": 'input[name="SC"]',
        "copy_prefixes": {"scan": "SS", "attachment": "SA", "collaboration": "SC"},
    },
    "selection": {
        "mode": "configured",
        "reuse_source_cases": True,
        "seed": get_setting("SPLIT_RANDOM_SEED") or None,
        "plan_file": get_setting("SPLIT_SELECTION_PLAN", "").strip(),
        "img_center_id": RTA_CONFIG["img_center_id"],
        "case_source": deepcopy(RTA_CONFIG["case_source"]),
        "case_sources": [
            dict(deepcopy(RTA_CONFIG["case_source"]), name="Unassigned", expected_status="unassigned"),
            dict(deepcopy(RTA_CONFIG["case_source"]), **RTA_CONFIG["ready_case_source"],
                 name="Ready to Assign", expected_status="readytoassign"),
        ],
        "prior_count_field": "prior_count",
        "docs_field": "attachments",  # API field backing the dashboard Docs column.
        "discovery_page_size": 100,
        "case_number_field": "case_number",
        "max_detail_requests": int(get_setting("SPLIT_MAX_CANDIDATES", "100")),
        "discovery_timeout_seconds": 20,
        "discovery_request_timeout_ms": 10000,
        "max_combinations": 100,
        "study_id_field": "study_id",
        "priority": ["POS-03", "POS-05", "POS-10", "POS-11", "POS-12", "POS-06", "POS-09", "POS-08", "POS-07", "POS-13", "POS-01", "POS-02", "POS-04",
                     "POS-14", "POS-15", "POS-16", "POS-17", "POS-18", "POS-19", "POS-20"],
        "flags": {"scan": True, "attachment": True, "collaboration": True},
        "scenario_rules": {
            "POS-06": {"requires": ["collaboration"]},
            "POS-07": {"flags": {"scan": False}, "requires": ["scan"]},
            "POS-08": {"flags": {"attachment": False}, "requires": ["attachment"]},
            "POS-09": {"flags": {"collaboration": False}, "requires": ["collaboration"]},
            "POS-10": {"flags": {"collaboration": False}, "requires": ["scan", "attachment", "collaboration"]},
            "POS-11": {"flags": {"attachment": False}, "requires": ["scan", "attachment", "collaboration"]},
            "POS-12": {"flags": {"scan": False}, "requires": ["scan", "attachment", "collaboration"]},
            "POS-13": {"source_status": "unassigned"},
        },
    },
    "backends": {
        "php": {
            "endpoint": MARKETPLACE_API_URL + "/split_cases/{case_id}",
            "token_env": "BEARER_TOKEN",
            "payload_fields": ["SplitCaseInfo", "StudyId", "Scan", "Attachment", "Collaboration"],
        },
        "csharp": {
            "endpoint": WORKSPACE_API_URL + "/split_cases/{case_id}",
            "token_env": "BEARER_TOKEN",
            "payload_fields": ["splitCaseInfo", "studyId", "scan", "attachment", "collaboration"],
        },
    },
    "scenarios": {},
}
# The supplied GET endpoint returns content[] study rows, with series[] scans.
# Both writes use the shared UAT case-detail reader; override for separate DBs.
for _split_backend in SPLIT_CASE_CONFIG["backends"].values():
    _split_backend.update({
        "detail_endpoint": MARKETPLACE_API_URL + "/case/{case_id}",
        "priors_endpoint": MARKETPLACE_API_URL + "/case/priors/{case_id}",
        "collaboration_endpoint": MARKETPLACE_API_URL + "/collaboration/get_comments/{case_id}/{user_id}",
        "collaboration_page_size": 100,
        "collaboration_contract": {"error_path": "response.error", "error_value": 0,
                                   "records_path": "content.comments", "fingerprint_paths": ["content"]},
        "study_metadata_paths": ["description", "study_date"],
        "priors_contract": {"error_path": "response.error", "error_value": 0,
                            "studies_path": "content.0.priors", "study_id_path": "study_id",
                            "null_scans_empty": True,
                            "scans_path": "series", "scan_id_path": "SeriesInstanceUid",
                            "scan_fingerprint_paths": ["SeriesInstanceUid", "SeriesImageCount"]},
        "response_contract": {
            "error_path": "response.error",
            "error_value": 0,
            "status_code": 200,
            "destinations_path": "content",
            "case_id_path": "case_id",
        },
        "detail_params": {"user_id": get_setting("SPLIT_USER_ID", "4159"),
                          "viewer_local_accelerator": "undefined"},
        "required_source_status": "unassigned",
        "detail_contract": {
            "error_path": "response.error", "error_value": 0,
            "case_id_path": "content.0.case_id", "row_case_id_path": "case_id",
            "status_path": "case_status",
            "studies_path": "content", "study_id_path": "study_id",
            "scans_path": "series", "scan_id_path": "SeriesInstanceUid",
            "scan_fingerprint_paths": ["SeriesInstanceUid", "SeriesImageCount"],
            "attachments_path": "other_attachments", "attachment_id_path": "url",
            "null_resources_empty": True,
        },
    })
del _split_backend

# A separate dashboard/account supplies collaboration fixtures only.
_split_collab_user = get_setting("SPLIT_COLLAB_USER_ID", "320")
_split_collab_source = dict(
    deepcopy(RTA_CONFIG["case_source"]),
    token_env="BEARER_TOKEN",
    url=MARKETPLACE_API_URL + "/case/imaging_center/unassigned/" + _split_collab_user,
)
SPLIT_CASE_CONFIG["data_scopes"] = {
    "collaboration": {
        "scenarios": ["POS-06", "POS-09", "POS-10", "POS-11", "POS-12"],
        "selection": {
            "img_center_id": get_setting("SPLIT_COLLAB_IMG_CENTER_ID", _split_collab_user),
            "discovery_timeout_seconds": int(get_setting("SPLIT_COLLAB_DISCOVERY_TIMEOUT_SECONDS", "60")),
            "case_source": _split_collab_source,
            "case_sources": [dict(
                deepcopy(_split_collab_source), name="Collaboration Ready to Assign",
                expected_status="readytoassign",
                url=get_setting("SPLIT_COLLAB_RTA_URL", MARKETPLACE_API_URL + "/case/imaging_center/readytoassign/" + _split_collab_user),
            )],
        },
        "backends": {name: {
            "token_env": "BEARER_TOKEN",
            "detail_params": dict(backend["detail_params"], user_id=_split_collab_user),
        } for name, backend in SPLIT_CASE_CONFIG["backends"].items()},
    },
}
del _split_collab_user, _split_collab_source


def split_case_scope(settings, scope):
    """Keep source/account overrides local to the configured scenario group."""
    scoped = deepcopy(settings)
    override = settings["data_scopes"][scope]
    scoped["selection"].update(deepcopy(override.get("selection", {})))
    for name, values in override.get("backends", {}).items():
        scoped["backends"][name].update(deepcopy(values))
    return scoped


def load_split_case_config():
    """Return Python inputs with an optional legacy JSON override."""
    settings = deepcopy(SPLIT_CASE_CONFIG)
    filename = get_setting("SPLIT_CASE_CONFIG_FILE", "").strip()
    if not filename:
        return settings
    path = Path(filename).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    try:
        overrides = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise pytest.UsageError("Cannot read SPLIT_CASE_CONFIG_FILE as JSON") from exc
    if not isinstance(overrides, dict):
        raise pytest.UsageError("Split-case configuration must be a JSON object")
    for backend, values in overrides.get("backends", {}).items():
        if backend not in settings["backends"] or not isinstance(values, dict):
            raise pytest.UsageError("Split-case backends must be php/csharp objects")
        settings["backends"][backend].update(values)
    settings.update({key: value for key, value in overrides.items() if key != "backends"})
    return settings



CASE_COUNTS = {"RTA_001": 1, "RTA_002": 2, "RTA_003": 1, "RTA_004": 2, "RTA_005": 1}
CASE_COUNTS.update({"RTA_006": 1, "RTA_007": 1, "RTA_008": 1, "RTA_009": 3, "RTA_010": 1})
CASE_COUNTS.update({"RTA_011": 1, "RTA_012": 1, "RTA_013": 1})


SPLIT_EXPECTED_RESULTS = {
    "POS-10": "Scan=true, Attachment=true, Collaboration=false; attachments copied and comments excluded",
    "POS-11": "Scan=true, Attachment=false, Collaboration=true; comments copied and attachments excluded",
    "POS-12": "Scan=false, Attachment=true, Collaboration=true; selected-study DICOM retained, attachments/comments copied",
    "POS-14": "Both authenticated APIs return the configured success status, JSON and business success; new cases persist",
    "POS-15": "Original study, resources, metadata, status and collaboration remain unchanged after splitting",
    "POS-16": "New cases contain exactly the selected prior studies, metadata and expected attachments/comments",
    "POS-17": "Valid configured bearer authentication succeeds for both split APIs",
    "POS-18": "PHP/C# HTTP status codes are identical and match each configured success contract",
    "POS-19": "PHP/C# successful JSON response bodies are identical, ignoring object key order only",
    "POS-20": "PHP/C# responses contain non-empty, identical success messages at the same JSON paths",
}


SPLIT_SCENARIOS = [
    pytest.param("POS-01", id="POS-01_valid_study"),
    pytest.param("POS-02", id="POS-02_single_from_multiple_studies"),
    pytest.param("POS-03", id="POS-03_multiple_studies"),
    pytest.param("POS-04", id="POS-04_scan_enabled"),
    pytest.param("POS-05", id="POS-05_attachment_enabled"),
    pytest.param("POS-06", id="POS-06_collaboration_enabled_all_options"),
    pytest.param("POS-07", id="POS-07_scan_disabled_attachment_collaboration_enabled"),
    pytest.param("POS-08", id="POS-08_attachment_disabled_scan_collaboration_enabled"),
    pytest.param("POS-09", id="POS-09_collaboration_disabled_scan_attachment_enabled"),
    pytest.param("POS-10", id="POS-10_scan_attachment_enabled"),
    pytest.param("POS-11", id="POS-11_scan_collaboration_enabled"),
    pytest.param("POS-12", id="POS-12_attachment_collaboration_enabled"),
    pytest.param("POS-13", id="POS-13_eligible_unassigned_case"),
    pytest.param("POS-14", id="POS-14_successful_api_response"),
    pytest.param("POS-15", id="POS-15_original_case_after_split"),
    pytest.param("POS-16", id="POS-16_resulting_case_after_split"),
    pytest.param("POS-17", id="POS-17_valid_authentication"),
    pytest.param("POS-18", id="POS-18_http_status_comparison"),
    pytest.param("POS-19", id="POS-19_response_body_comparison"),
    pytest.param("POS-20", id="POS-20_success_message_comparison"),
]
