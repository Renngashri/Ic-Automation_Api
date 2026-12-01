UPDATE_PHYSICIAN_SINGLE = {
    "physician_name": "Physician-11",
    "physician_email": "ssaa@gmail.com",
    "physician_contactno": "7765432109",
    "is_primary": True,
    "physician_local_contactno": "",
    "physician_contactno_country_code": "us",
    "physician_fax": "",
    "physician_fax_country_code": "",
}
UPDATE_PHYSICIANS_MULTIPLE = [
    {
        "physician_name": "Physician-12",
        "physician_email": "physician12@example.com",
        "physician_contactno": "7765432110",
        "is_primary": True,
        "physician_local_contactno": "",
        "physician_contactno_country_code": "us",
        "physician_fax": "",
        "physician_fax_country_code": "",
    },
    {
        "physician_name": "Physician-13",
        "physician_email": "physician13@example.com",
        "physician_contactno": "7765432111",
        "is_primary": False,
        "physician_local_contactno": "",
        "physician_contactno_country_code": "us",
        "physician_fax": "",
        "physician_fax_country_code": "",
    },
]
UPDATE_PHYSICIANS_MULTIPLE_PRIMARY = [
    {**UPDATE_PHYSICIANS_MULTIPLE[0], "is_primary": True},
    {**UPDATE_PHYSICIANS_MULTIPLE[1], "is_primary": True},
]
UPDATE_PHYSICIANS_NO_PRIMARY = [
    {**UPDATE_PHYSICIANS_MULTIPLE[0], "is_primary": False},
    {**UPDATE_PHYSICIANS_MULTIPLE[1], "is_primary": False},
]
UPDATE_PHYSICIANS_REPLACEMENT = [
    {
        "physician_name": "Replacement Physician A",
        "physician_email": "replacement.a@example.com",
        "physician_contactno": "2125550181",
        "is_primary": True,
        "physician_local_contactno": "",
        "physician_contactno_country_code": "us",
        "physician_fax": "2125550182",
        "physician_fax_country_code": "us",
    },
    {
        "physician_name": "Replacement Physician B",
        "physician_email": "replacement.b@example.com",
        "physician_contactno": "2125550183",
        "is_primary": False,
        "physician_local_contactno": "",
        "physician_contactno_country_code": "us",
        "physician_fax": "2125550184",
        "physician_fax_country_code": "us",
    },
]

SETTINGS_USER_ADD = {
    "first_name": "SSS",
    # Supplied at runtime from SETTINGS_USERS_TEST_EMAIL in .env.
    "email": "",
    "mobile_number": "+918156595354",
    "role": ["rad_tech"],
    "location": "Chennai",
    "npi_number": "",
    "degree": "",
    "fellowship": "",
    "admin_support_details": {
        "user_id": None,
        "name": "",
        "email": "",
        "mobile_number": "",
        "notification_preference": "",
    },
}
SETTINGS_USER_EDIT = {
    "first_name": "SSS",
    "mobile_number": "+918156591111",
    "location": "Chennai",
    "adminMob": True,
    "showDisableUserBtn": True,
    "suspend_user": False,
    "roles": ["rad_tech"],
    "admin_support_details": {
        "user_id": None,
        "name": "",
        "email": "",
        "mobile_number": "",
        "notification_preference": "sms",
    },
}
SETTINGS_USERS_TEST_EMAILS = [
    "ganash@gmail.com",
    "gugantestic@gmail.com",
    "ajithkumardocpanel@gmail.com",
    "sema@docpanel.com",
]

CONFIG = {
    "request_timeout_seconds": 30,
    "update_physicians": {
        "worklist_path": "/r4r-marketplace-api/public/index.php/api/v1/case/imaging_center/{worklist}/{img_center_id}",
        "worklist": "unassigned",
        "img_center_id": 4159,
        "worklist_list_path": ["content"],
        "worklist_case_id_fields": ["case_id", "Case_id"],
        "case_detail_path": "/docpanel-platformworkspace-api/api/v2/case/{case_id}",
        # Set this path if the case object is nested in the GET response.
        "case_detail_object_path": ["data"],
        "case_id_path": ["case", "case_id"],
        "study_id_path": ["study", "study_id"],
        "physicians_field": "requesting_physician",
        "update_method": "POST",
        "update_path": "/docpanel-platformworkspace-api/api/v2/study/updatestudyphysicianslist",
        "update_payload": {
            "study_id": "{study_id}",
            "physicianlist": "{physicians}",
        },
        "update_response_list_path": ["content", "shorted_physicianlist"],
        "update_error_path": ["response", "error"],
        "expected_update_error": 0,
        "verification_fields": ["physician_name", "physician_email", "physician_contactno", "physician_fax"],
        "update_response_fields": ["physician_name", "physician_email", "physician_contactno", "physician_fax", "is_primary"],
        "expected_update_status": 200,
        "expected_update_error_path": ["response", "error"],
        "test_cases": {
            "STP-001": {
                "scenario": "Verify study physician list update with valid physician details",
                "physicians": [UPDATE_PHYSICIAN_SINGLE],
                "expected_outcome": "success",
                "expected_statuses": [200],
                "expected_error_values": [0],
            },
            "STP-002": {
                "scenario": "Verify update with multiple physicians",
                "physicians": UPDATE_PHYSICIANS_MULTIPLE,
                "expected_outcome": "success",
                "expected_statuses": [200],
                "expected_error_values": [0],
            },
            "STP-003": {
                "scenario": "Verify primary physician assignment",
                "physicians": UPDATE_PHYSICIANS_MULTIPLE,
                "expected_outcome": "success",
                "expected_statuses": [200],
                "expected_error_values": [0],
                "expected_primary_physician": "Physician-12",
            },
            "STP-004": {
                "scenario": "Verify update with missing study_id",
                "physicians": [UPDATE_PHYSICIAN_SINGLE],
                "expected_outcome": "validation_error",
                "expected_statuses": [200, 400, 422],
                "expected_error_values": [1],
                "remove_payload_fields": ["study_id"],
                "verify_unchanged": True,
            },
            "STP-005": {
                "scenario": "Verify update with invalid study_id",
                "physicians": [UPDATE_PHYSICIAN_SINGLE],
                "expected_outcome": "validation_error",
                "expected_statuses": [200, 400, 404, 422],
                "expected_error_values": [1],
                "payload_overrides": {"study_id": "999999999999"},
                "verify_unchanged": True,
            },
            "STP-006": {
                "scenario": "Verify update with missing physicianlist",
                "physicians": [UPDATE_PHYSICIAN_SINGLE],
                "expected_outcome": "validation_error",
                "expected_statuses": [200, 400, 422],
                "expected_error_values": [1],
                "remove_payload_fields": ["physicianlist"],
                "verify_unchanged": True,
            },
            "STP-007": {
                "scenario": "Verify update with empty physicianlist array",
                "physicians": [],
                "expected_outcome": "validation_error",
                "expected_statuses": [200, 400, 422],
                "expected_error_values": [0, 1],
                "payload_overrides": {"physicianlist": []},
                "verify_unchanged": True,
            },
            "STP-008": {
                "scenario": "Verify update with null physicianlist",
                "physicians": [],
                "expected_outcome": "validation_error",
                "expected_statuses": [200, 400, 422],
                "expected_error_values": [1],
                "payload_overrides": {"physicianlist": None},
                "verify_unchanged": True,
            },
            "STP-009": {
                "scenario": "Verify update with missing physician_name",
                "physicians": [{
                    "physician_email": "missing.name@example.com",
                    "physician_contactno": "7765432112",
                    "is_primary": True,
                    "physician_local_contactno": "",
                    "physician_contactno_country_code": "us",
                    "physician_fax": "",
                    "physician_fax_country_code": "",
                }],
                "expected_outcome": "validation_error",
                "expected_statuses": [200, 400, 422],
                "expected_error_values": [1],
                "verify_unchanged": True,
            },
            "STP-010": {
                "scenario": "Verify update without authentication token",
                "physicians": [UPDATE_PHYSICIAN_SINGLE],
                "expected_outcome": "unauthorized",
                "expected_statuses": [200, 401, 403],
                "expected_error_values": [1],
                "without_auth": True,
                "verify_unchanged": True,
            },
            "STP-011": {
                "scenario": "Verify updated physician details persist after API update",
                "physicians": [UPDATE_PHYSICIANS_REPLACEMENT[0]],
                "expected_outcome": "success",
                "expected_statuses": [200],
                "expected_error_values": [0],
            },
            "STP-012": {
                "scenario": "Verify updating existing physician without duplication",
                "physicians": [],
                "requires_existing_physician": True,
                "existing_physician_updates": {
                    "physician_email": "updated.existing@example.com",
                    "physician_contactno": "2125550191",
                },
                "expected_outcome": "success",
                "expected_statuses": [200],
                "expected_error_values": [0],
                "expected_list_behavior": "replace_with_single_updated_entry",
            },
            "STP-013": {
                "scenario": "Verify duplicate physician entries in physicianlist",
                "physicians": [UPDATE_PHYSICIAN_SINGLE, UPDATE_PHYSICIAN_SINGLE],
                "expected_outcome": "success",
                "expected_statuses": [200],
                "expected_error_values": [0],
                "expected_duplicate_occurrences": 1,
            },
            "STP-014": {
                "scenario": "Verify multiple physicians marked as primary",
                "physicians": UPDATE_PHYSICIANS_MULTIPLE_PRIMARY,
                "expected_outcome": "conditional_success",
                "expected_statuses": [200, 400, 422],
                "expected_error_values": [0, 1],
                "expected_primary_count": 1,
                "verify_unchanged": True,
            },
            "STP-015": {
                "scenario": "Verify physician list with no primary physician",
                "physicians": UPDATE_PHYSICIANS_NO_PRIMARY,
                "expected_outcome": "success",
                "expected_statuses": [200],
                "expected_error_values": [0],
                "expected_primary_count": 0,
            },
            "STP-016": {
                "scenario": "Verify physician list replacement behavior",
                "physicians": UPDATE_PHYSICIANS_REPLACEMENT,
                "requires_existing_physician": True,
                "expected_outcome": "success",
                "expected_statuses": [200],
                "expected_error_values": [0],
                "expected_list_behavior": "replace",
            },
            "STP-017-empty": {
                "scenario": "Verify physician_name with empty string",
                "physicians": [{**UPDATE_PHYSICIAN_SINGLE, "physician_name": ""}],
                "expected_outcome": "validation_error",
                "expected_statuses": [200, 400, 422],
                "expected_error_values": [1],
                "verify_unchanged": True,
            },
            "STP-017-whitespace": {
                "scenario": "Verify physician_name with whitespace",
                "physicians": [{**UPDATE_PHYSICIAN_SINGLE, "physician_name": "   "}],
                "expected_outcome": "validation_error",
                "expected_statuses": [200, 400, 422],
                "expected_error_values": [1],
                "verify_unchanged": True,
            },
            "STP-018-within-limit": {
                "scenario": "Verify contact and fax at supported maximum length",
                "physicians": [{
                    **UPDATE_PHYSICIAN_SINGLE,
                    "physician_contactno": "123456789012345",
                    "physician_fax": "123456789012345",
                }],
                "expected_outcome": "success",
                "expected_statuses": [200],
                "expected_error_values": [0],
                "configured_boundary_length": 15,
            },
            "STP-018-over-limit": {
                "scenario": "Verify contact and fax exceeding supported maximum length",
                "physicians": [{
                    **UPDATE_PHYSICIAN_SINGLE,
                    "physician_contactno": "1234567890123456",
                    "physician_fax": "1234567890123456",
                }],
                "expected_outcome": "validation_error",
                "expected_statuses": [200, 400, 422],
                "expected_error_values": [1],
                "verify_unchanged": True,
                "configured_boundary_length": 15,
            },
            "STP-019": {
                "scenario": "Verify email, contact and fax with supported special characters",
                "physicians": [{
                    **UPDATE_PHYSICIAN_SINGLE,
                    "physician_email": "physician+uat@example.com",
                    "physician_contactno": "+1-202-555-0147",
                    "physician_fax": "+1 (202) 555-0198",
                }],
                "expected_outcome": "success",
                "expected_statuses": [200],
                "expected_error_values": [0],
            },
            "STP-020": {
                "scenario": "Verify update using another worklist study ID without access",
                "physicians": [UPDATE_PHYSICIAN_SINGLE],
                "expected_outcome": "unauthorized",
                "expected_statuses": [200, 401, 403, 404],
                "expected_error_values": [1],
                "study_id_from_other_worklist_case": True,
                "verify_unchanged": True,
            },
            "STP-021": {
                "scenario": "Verify repeated identical physician update request",
                "physicians": UPDATE_PHYSICIANS_REPLACEMENT,
                "expected_outcome": "success",
                "expected_statuses": [200],
                "expected_error_values": [0],
                "repeat_request_count": 2,
                "expected_list_behavior": "replace",
            },
            "STP-022": {
                "scenario": "Verify physician update does not affect another study",
                "physicians": UPDATE_PHYSICIANS_REPLACEMENT,
                "expected_outcome": "success",
                "expected_statuses": [200],
                "expected_error_values": [0],
                "verify_other_study_unchanged": True,
                "expected_list_behavior": "replace",
            },
        },
    },
    "settings_users": {
        "admin_id": 4159,
        "paths": {
            "add_user": "/docpanel-platformworkspace-api/api/v2/admin/add_user/{admin_id}",
            "list_user": "/docpanel-platformworkspace-api/api/v2/admin/list_user/{admin_id}",
            "edit_user": "/docpanel-platformworkspace-api/api/v2/admin/{admin_id}/update_user/{user_id}",
            "change_password": "/docpanel-platformworkspace-api/api/v2/admin/change_password/{admin_id}",
            "delete_user": "/docpanel-platformworkspace-api/api/v2/admin/users_deleted",
        },
        "methods": {
            "add_user": "PUT",
            "list_user": "GET",
            "edit_user": "PUT",
            "change_password": "PUT",
            "delete_user": "POST",
        },
        "host_path": "/web/",
        "add_payload": {"add_users": ["{user}"], "host": "{web_host}"},
        "change_password_payload": {"host": "{web_host}", "user_id": "{user_id}"},
        "delete_payload": {"user_ids": ["{user_id}"]},
        "response_metadata_path": ["response"],
        "response_error_path": ["response", "error"],
        "expected_response_error": 0,
        "user_list_path": ["content"],
        "user_list_keys": ["users", "user_list", "userlist", "data"],
        "user_id_fields": ["user_id", "id"],
        "email_field": "email",
        "search_fields": ["user_id", "first_name", "last_name", "email", "mobile_number", "role_name", "role"],
        "verify_edit_fields": ["first_name", "email", "mobile_number"],
        "test_email_env": "SETTINGS_USERS_TEST_EMAIL",
        "test_emails": SETTINGS_USERS_TEST_EMAILS,
        "expected_statuses": [200],
        "add_expected_statuses": [200, 201],
        "add_user_test_cases": {
            "ADM_TC_01": {
                "scenario": "Verify adding a new user with valid details and role",
                "user": SETTINGS_USER_ADD,
                "verify_fields": [
                    "first_name", "email", "mobile_number", "role_name",
                ],
                "expected_role_name": "Rad Tech",
            },
        },
        "duplicate_user_test_cases": {
            "ADM_TC_02": {
                "scenario": "Verify adding a user with an already registered email",
                "user": SETTINGS_USER_ADD,
                "email_candidates_source": "test_emails",
                "expected_statuses": [200, 400, 409, 422],
            },
        },
        "invalid_user_test_cases": {
            "ADM_TC_03": {
                "scenario": "Verify adding a user with invalid mandatory details",
                "user": SETTINGS_USER_ADD,
                "invalid_email": "invalid-email-format",
                "first_name_prefix": "ADM_TC_03_INVALID",
                "expected_statuses": [200, 400, 422],
            },
        },
        "user_list_test_cases": {
            "ADM_TC_04": {
                "scenario": "Verify retrieving the IC user list",
                "required_fields": ["email", "role"],
                "minimum_users": 1,
            },
        },
        "search_user_test_cases": {
            "ADM_TC_05": {
                "scenario": "Verify searching for an existing user in the IC user list",
                "search_field": "email",
                "search_values_source": "test_emails",
                "compare_fields": ["user_id", "first_name", "email", "mobile_number", "role"],
            },
            "ADM_TC_06": {
                "scenario": "Verify searching for a user who does not exist in the IC user list",
                "search_field": "email",
                "query_prefix": "adm-tc-06-no-match",
                "query_domain": "example.invalid",
            },
        },
        "edit_user_test_cases": {
            "ADM_TC_07": {
                "scenario": "Verify updating an existing user's details and role",
                "user_id": 4384,
                "payload": SETTINGS_USER_EDIT,
                "expected_fields": ["first_name", "mobile_number", "location"],
                "preserve_fields": ["user_id", "email", "status"],
                "expected_role_codes": ["rad_tech"],
                "expected_statuses": [200],
            },
            "ADM_TC_08": {
                "scenario": "Verify editing a user with an invalid user ID",
                "invalid_user_id": 999999999999,
                "payload": SETTINGS_USER_EDIT,
                "email_prefix": "adm-tc-08-no-user",
                "email_domain": "example.invalid",
                "first_name_prefix": "ADM_TC_08_INVALID",
                "expected_statuses": [200, 400, 404, 422],
                "snapshot_fields": [
                    "user_id", "first_name", "last_name", "email", "mobile_number",
                    "location", "status", "role", "role_name",
                ],
            },
        },
        "change_password_test_cases": {
            "ADM_TC_09": {
                "scenario": "Verify initiating the change-password process for a valid user",
                "user_id": 4384,
                "expected_statuses": [200],
            },
            "ADM_TC_10": {
                "scenario": "Verify change-password request using an invalid user ID",
                "invalid_user_id": 999999999999,
                "expected_statuses": [200, 400, 404, 422],
                "snapshot_fields": [
                    "user_id", "first_name", "last_name", "email", "mobile_number",
                    "location", "status", "role", "role_name",
                ],
            },
        },
        "delete_user_test_cases": {
            "ADM_TC_11": {
                "scenario": "Verify deleting an existing user",
                "user_email_candidates_source": "test_emails",
                "expected_statuses": [200],
                "status_field": "status",
                "inactive_status_values": ["inactive", "deleted", "disabled", "0", "false"],
            },
            "ADM_TC_12": {
                "scenario": "Verify deleting a user with an invalid user ID",
                "invalid_user_id": 999999999999,
                "expected_statuses": [200, 400, 404, 422],
                "snapshot_fields": [
                    "user_id", "first_name", "last_name", "email", "mobile_number",
                    "location", "status", "role", "role_name",
                ],
            },
        },
        "test_cases": {
            "SU-001": {
                "scenario": "Add, search, edit, change password and delete an admin user",
                "user": SETTINGS_USER_ADD,
                "edit_values": SETTINGS_USER_EDIT,
                "workflow": ["add_user", "list_user", "edit_user", "change_password", "delete_user"],
            },
        },
    },
    "search_radiologist": {
        "path": "/roomsexceptionapi/analytics/user/search_rad_list",
        "method": "POST",
        "list_path": ["content", "groups"],
        "group_items_field": "rads",
        "response_metadata_path": ["response"],
        "response_error_field": "error",
        "expected_response_error": 0,
        "test_cases": {
            "RAD-001": {
                "payload": {"filter_type": "all_radiologists", "page_limit": 2000,
                            "rad_id": "", "fetch_roomregion": True},
                "expected_status": 200,
                "id_field": "user_id",
                "identity_fields": ["user_id", "first_name", "last_name"],
                "search_id_field": "rad_id",
                "page_limit_field": "page_limit",
            },
        },
    },
    "img_center_id": 4159,
    "worklist": {
        "method": "GET",
        "path": (
            "/r4r-marketplace-api/public/index.php/api/v1/case/"
            "imaging_center/completed/{img_center_id}"
        ),
        "actionable_critical_finding_types": [
            "Emergent Finding",
            "Urgent Finding",
        ],
        "initial_status_field": "sub_status",
        "initial_status_value": "critical_finding_published",
        "resolved_status_field": "sub_status",
        "resolved_status_value": "critical_finding_acknowledged",
    },
    "view_docs": {
        "worklist_path": (
            "/r4r-marketplace-api/public/index.php/api/v1/case/"
            "imaging_center/{worklist}/{imaging_center_id}"
        ),
        "worklist_method": "GET",
        "file_content_method": "POST",
        "file_content_path": (
            "/r4r-marketplace-api/public/index.php/api/v1/getfilecontent"
        ),
        "file_url_field": "fileurl",
        "worklist_content_field": "content",
        "case_id_field": "case_id",
        "attachment_urls_field": "other_attachment_urls",
        "attachments_field": "other_attachments",
        "attachment_metadata_fields": [
            "url",
            "name",
            "display_name",
            "timestamp",
            "type",
        ],
        "non_empty_attachment_metadata_fields": [
            "url",
            "name",
            "display_name",
            "timestamp",
        ],
        "optional_attachment_metadata_fields": [
            "user_display_name",
            "accession_number",
            "modality_group",
            "study_date",
            "description",
            "key",
        ],
        "pdf": {
            "file_extensions": [".pdf"],
            "header_signature": b"%PDF-",
            "end_marker": b"%%EOF",
            "content_types": ["application/pdf"],
        },
        "test_cases": {
            "DOC_001": {
                "worklist": "unassigned",
                "expected_status": 200,
                "required_case_fields": ["case_id"],
            },
            "DOC_002": {
                "worklist": "unassigned",
                "expected_status": 200,
                "required_attachment_metadata_fields": (
                    "attachment_metadata_fields"
                ),
            },
            "DOC_003": {
                "worklist": "unassigned",
                "expected_status": 200,
                "file_content_expected_status": 200,
                "file_content_type_config": "pdf",
                "attachment_file_extensions": ["pdf"],
            },
            "DOC_004": {
                "worklist": "unassigned",
                "worklist_expected_status": 200,
                "file_url": "not-a-valid-file-url",
                "expected_error_statuses": [400, 404, 422],
                "http_200_error_status": 200,
                "error_message_fields": [
                    "message",
                    "Message",
                    "error",
                    "detail",
                ],
                "file_content_type_config": "pdf",
            },
            "DOC_005": {
                "worklist": "unassigned",
                "worklist_expected_status": 200,
                "file_content_type_config": "pdf",
                "requests": [
                    {
                        "case": "missing_fileurl",
                        "include_file_url": False,
                    },
                    {
                        "case": "empty_fileurl",
                        "include_file_url": True,
                        "file_url_value": "",
                    },
                ],
                "expected_http_status": 200,
                "error_flag_path": ["response", "error"],
                "expected_error_flag": 1,
                "error_message_path": ["response", "message"],
                "expected_error_message": (
                    "We are unable to process your request as following few "
                    "field(s) are missing - fileurl"
                ),
            },
            "DOC_006": {
                "worklist": "unassigned",
                "expected_status": 200,
                "invalid_case_id": "4f4585$2@",
            },
            "DOC_007": {
                "worklist": "unassigned",
                "worklist_expected_status": 200,
                "unauthorized_statuses": [401, 403],
                "file_content_type_config": "pdf",
            },
            "DOC_008": {
                "worklist": "unassigned",
                "expected_status": 200,
                "attachment_fields": [
                    "other_attachment_urls",
                    "other_attachments",
                ],
                "expected_attachment_value": None,
            },
        },
    },
    "resolve_payload": {
        "img_center_id": 4159,
        "case_id": "{case_id}",
        "resolve_note": "Automated pytest resolve verification",
    },
    "resolve_apis": {
        "php": {
            "method": "POST",
            "path": (
                "/r4r-marketplace-api/public/index.php/api/v1/"
                "settings/critical_finding_resolve"
            ),
        },
        "csharp": {
            "method": "POST",
            "url": (
                "https://analytics-uat.docpanel.com/"
                "docpanel-platformworkspace-api/api/v2/settings/"
                "critical_finding_resolve"
            ),
        },
    },
    "download_reports": {
        "output_directory": "/home/docpanel/Downloads/New Reports",
        "imaging_center_name": "",
        "zip_extension": ".zip",
        "date_formats": ["%Y-%m-%d", "%Y%m%d"],
        "apis": {
            "php": {
                "method": "GET",
                "path": (
                    "/r4r-marketplace-api/public/index.php/api/v1/"
                    "case/download_reports/4110/New"
                ),
                "case_ids": [],
            },
            "csharp": {
                "method": "GET",
                "url": (
                    "https://analytics-uat.docpanel.com/"
                    "docpanel-platformworkspace-api/api/v2/"
                    "case/download_reports/4159/New/"
                    "20262831,20262845,20262974"
                ),
                "case_ids": ["20262831", "20262845", "20262974"],
            },
        },
        "unauthorized_expected_status_codes": [401, 403],
        "case_id_field": "case_id",
        "worklist_comparison_fields": [],
        "test_cases": {
            "DNR_001": {
                "apis": ["php", "csharp"],
            },
            "DNR_002": {
                "apis": ["php", "csharp"],
            },
            "DNR_003": {
                "apis": ["php", "csharp"],
            },
            "DNR_004": {
                "apis": ["php", "csharp"],
            },
            "DNR_005": {
                "apis": ["php", "csharp"],
            },
            "DNR_006": {
                "apis": ["php", "csharp"],
            },
            "DNR_007": {
                "apis": ["php", "csharp"],
            },
            "DNR_008": {
                "apis": ["php", "csharp"],
            },
            "DNR_007": {
                "apis": ["php", "csharp"],
            },
            "DNR_008": {
                "apis": ["php", "csharp"],
            },
        },
    },
    "reassign_case": {
        "opt_in_env_var": "RUN_REASSIGN_CASE",
        "opt_in_value": "1",
        "posted_worklist_path": (
            "/r4r-marketplace-api/public/index.php/api/v1/case/"
            "imaging_center/posted/{worklist_img_center_id}"
        ),
        "non_posted_worklist_path": (
            "/r4r-marketplace-api/public/index.php/api/v1/case/"
            "imaging_center/{worklist}/{worklist_img_center_id}"
        ),
        "non_posted_worklist": "completed",
        "non_posted_status_value": "completed",
        "worklist_img_center_id": 4159,
        "assign_img_center_id": 4110,
        "analytics_base_url": "https://analytics-uat.docpanel.com",
        "assign_path": (
            "/roomsexceptionapi/Action/case/assign_cases/"
            "{assign_img_center_id}"
        ),
        "method": "POST",
        "worklist_method": "GET",
        "response_list_field": "content",
        "case_id_fields": ["Case_id", "case_id"],
        "case_status_field": "case_status",
        "case_status_value": "posted",
        "diagnostic_fields": ["case_status", "radiologist_id", "radiologist_lists"],
        "diagnostic_worklists": ["posted", "unassigned"],
        "diagnostic_delay_seconds": 3,
        "reassignment_result_path_template": "reports/{test_case_id}_result.json",
        "response_object_field": "response",
        "response_content_field": "content",
        "response_error_field": "error",
        "response_message_field": "message",
        "verification": {
            "worklist": "posted",
            "case_status_field": "case_status",
            "radiologist_list_field": "radiologist_lists",
            "radiologist_id_field": "radiologist_id",
            "assignment_fields": {
                "assign_type": "assign_type",
                "tat": "tat",
            },
            "unchanged_fields": [
                "state",
                "modality",
                "modality_group",
                "case_number",
            ],
        },
        "case_payload_fields": {
            "state": "state",
            "modality": "modality",
            "modality_group": "modality_group",
            "case_number": "case_number",
        },
        "payload": {
            "radiologist_list": "106",
            "report_required_by": "2026-11-20 04:12:00",
            "assign_overflow_type": 0,
            "host": "https://uat.docpanel.com/web/",
            "tat": "18",
            "service_type": "6",
            "location": "",
            "health_plan": "",
            "changed": False,
            "unavailable_radiologist_list": "",
            "manual_assign_reason": "",
            "preset_id": "",
            "assign_type": "manual",
        },
        "expected_http_status": 200,
        "expected_response_error": 0,
        "expected_returned_case_count": 1,
        "negative_expected_http_statuses": [200, 400, 401, 403, 404, 422],
        "invalid_case_id": 999999999,
        "invalid_radiologist_id": "999999",
        "invalid_auth_token": "invalid-test-token",
        "negative_success_error_value": 0,
        "negative_success_message": "successfully posted",
        "non_posted_expected_processed_count": 0,
        "test_cases": {
            "REASSIGN_001": {
                "scenario_type": "success",
                "record_worklist_diagnostics": True,
                "save_reassignment_result": True,
                "case_count": 1,
                "expected_http_status": 200,
                "expected_response_error": 0,
                "expected_success_message": (
                    "{case_count} case(s) have been successfully posted"
                ),
                "expected_returned_case_count": 1,
            },
            "REASSIGN_002": {
                "scenario_type": "success",
                "record_worklist_diagnostics": True,
                "save_reassignment_result": True,
                "case_count": 2,
                "expected_http_status": 200,
                "expected_response_error": 0,
                "expected_success_message": (
                    "{case_count} case(s) have been successfully posted"
                ),
                "expected_returned_case_count": 2,
            },
            "REASSIGN_003": {
                "scenario_type": "verify_worklist",
                "scenario": "Verify single reassigned case in Posted",
                "source_test_case": "REASSIGN_001",
                "case_count": 1,
                "worklist": "posted",
                "case_status_field": "case_status",
                "expected_case_status": "posted",
                "radiologist_list_field": "radiologist_lists",
                "radiologist_id_field": "radiologist_id",
            },
            "REASSIGN_004": {
                "scenario_type": "verify_worklist",
                "scenario": "Verify multiple reassigned cases in Posted",
                "source_test_case": "REASSIGN_002",
                "case_count": 2,
                "worklist": "posted",
                "case_status_field": "case_status",
                "expected_case_status": "posted",
                "radiologist_list_field": "radiologist_lists",
                "radiologist_id_field": "radiologist_id",
            },
            "REASSIGN_005": {
                "scenario_type": "invalid_radiologist",
                "scenario": "Invalid radiologist ID is rejected",
                "case_count": 1,
                "radiologist_list": "999999",
                "expected_http_statuses": [200, 400, 422],
            },
            "REASSIGN_006": {
                "scenario_type": "non_posted_case",
                "scenario": "Case outside Posted status is not reassigned",
                "case_count": 1,
                "expected_http_statuses": [200, 400, 404, 422],
                "expected_processed_count": 0,
            },
            "REASSIGN_007": {
                "scenario_type": "invalid_case_id",
                "scenario": "Nonexistent case ID is rejected",
                "case_count": 1,
                "invalid_case_id": 999999999,
                "expected_http_statuses": [200, 400, 404, 422],
            },
            "REASSIGN_008": {
                "scenario_type": "missing_radiologist",
                "scenario": "Missing radiologist_list is rejected",
                "case_count": 1,
                "expected_http_statuses": [200, 400, 422],
            },
            "REASSIGN_009": {
                "scenario_type": "missing_cases",
                "scenario": "Missing cases array is rejected",
                "case_count": 1,
                "cases_value": [],
                "expected_http_statuses": [200, 400, 422],
            },
            "REASSIGN_010": {
                "scenario_type": "invalid_auth",
                "scenario": "Invalid authentication is rejected",
                "case_count": 1,
                "expected_http_statuses": [401, 403],
            },            "REASSIGN_011": {
                "scenario_type": "success",
                "scenario": "Verify assignment response and final case details",
                "case_count": 1,
                "verify_final_details": True,
                "save_reassignment_result": True,
                "expected_http_status": 200,
                "expected_response_error": 0,
                "expected_success_message": (
                    "{case_count} case(s) have been successfully posted"
                ),
                "expected_returned_case_count": 1,
            },

        },
    },
    "test_cases": {
        "CRI_001": {
            "resolve_apis": ["php", "csharp"],
        },
        "CRI_002": {
            "resolve_api": "php",
        },
        "CRI_003": {
            "resolve_apis": ["php", "csharp"],
            "max_response_time_ms": 2000,
            "max_response_size_bytes": 1048576,
        },
        "CRI_004": {
            "api": "php",
            "resolve_note": "",
            "expected_response_codes": [400, 422],
            "unchanged_status_field": "sub_status",
            "unchanged_status_value": "critical_finding_published",
        },
        "CRI_005": {
            "api": "php",
            "invalid_case_id": -1,
            "expected_response_codes": [400, 404, 422],
            "unchanged_status_field": "sub_status",
            "unchanged_status_value": "critical_finding_published",
        },
        "CRI_006": {
            "api": "php",
            "missing_fields": ["case_id", "img_center_id"],
            "expected_response_codes": {
                "case_id": [400, 422],
                "img_center_id": [400, 422],
            },
            "unchanged_status_field": "sub_status",
            "unchanged_status_value": "critical_finding_published",
        },
        "CRI_007": {
            "api": "php",
            "expected_response_codes": [401, 403],
            "unchanged_status_field": "sub_status",
            "unchanged_status_value": "critical_finding_published",
        },
        "CRI_008": {
            "api": "php",
            "initial_status_field": "sub_status",
            "initial_status_value": "critical_finding_acknowledged",
            "response_error_field": "error",
            "response_error_value": 1,
            "response_message_field": "message",
            "response_message_value": "Requested case is not available",
            "final_status_field": "sub_status",
            "final_status_value": "critical_finding_acknowledged",
        },
        "CRI_009": {
            "api": "php",
            "reuse_case_from": "CRI_006",
            "failed_request_missing_field": "case_id",
            "expected_response_codes": [400, 422],
            "unchanged_fields": ["status", "sub_status"],
            "sub_status_field": "sub_status",
            "initial_sub_status": "critical_finding_published",
            "unchanged_response_message": (
                "This failed case {case_id} remains unchanged after the failed request"
            ),
        },
    },
}

# Radiologist endpoints: change IDs and response paths for the target UAT data.
CONFIG["radiologist_apis"] = {
    "expected_status": 200,
    "client_id": 4110,
    "radiologist_id": 613,
    "country": "USA",
    "timezone": "America/New_York",
    "lookback_days": 89,
    "worklist_payload": {"service_type": "6", "user_id": 4110, "location": "", "health_plan": "", "fetch_roomregion": True},
    "worklist_path": "/roomsexceptionapi/analytics/user/radiologist_list",
    "worklist_list_path": ["content", "favorites", "radiologist_list"],
    "worklist_id_field": "user_id",
    "worklist_tests": {
        "RAD-002": {
            "method": "POST",
            "path_key": "worklist_path",
            "payload_key": "worklist_payload",
            "response_path_key": "worklist_list_path",
            "expected_status": 200,
            "error_path": ["response", "error"],
            "expected_error": 0,
            "required_fields": ["user_id", "first_name", "last_name"],
            "non_empty_fields": ["user_id"],
            "expected_values": {},
        },
    },
    "watchlist_ic_id": 4110,
    "filter_params": {"type": 1, "_id": 0},
    "metrics_payload": {"type": "", "date_format": "week", "pagevalue": "radiologistview", "radid": None},
    "cases": {
        "my_radiologists": {"method": "POST", "path": "/roomsexceptionapi/analytics/user/radiologist_list", "payload": "worklist", "response_path": ["content", "favorites", "radiologist_list"], "response_type": "list"},
        "rad_profile": {"method": "POST", "path": "/docpanel-platformworkspace-api/api/v2/user/show", "payload": "profile", "response_path": ["content"]},
        "get_state": {"method": "GET", "path": "/docpanel-platformworkspace-api/api/v2/get_state/{country}", "response_path": ["content"]},
        "rad_search_filter": {"method": "POST", "path": "/docpanel-platformworkspace-api/api/v2/user/rad_search_redesign_filter", "payload": "filter_params"},
        "roomregionmaster": {"method": "POST", "path": "/roomsexceptionapi/analytics/roomregionmaster", "payload": "empty", "response_path": ["content"]},
        **{
            name: {"method": "POST", "base_env": "UAT_BASE_URL", "path": f"/analytics/client/{name}", "payload": "metrics", "metric_type": metric_type, **extra}
            for name, metric_type, extra in (
                ("casescount", "", {}), ("slatatmetricsmedian", "", {}),
                ("modalitycasescount", "modality group", {"response_type": "list"}),
                ("roomcasescount", "Rooms", {"response_type": "list"}),
                ("volumetrend", "", {}), ("addendumbyradiologist", "", {}),
                ("addendumbyroom", "", {}), ("addendumtrend", "", {}),
                ("addendumbymodality", "", {}), ("casesreadmodality", "", {}),
                ("casesreadroom", "", {}),
                ("casesreadradiologist", "", {"response_type": "list", "item_field": "merged_json"}),
            )
        },
    },
    "watchlist_paths": {
        "add": "/docpanel-platformworkspace-api/api/v2/user/add_to_watchlist",
        "remove": "/docpanel-platformworkspace-api/api/v2/user/remove_from_watchlist",
    },
    "watchlist_tests": {
        "RAD-003": {
            "method": "POST", "expected_status": 200,
            "error_path": ["response", "error"], "expected_error": 0,
            "radiologist_ids_field": "radiologist_list", "ic_id_field": "ic_id",
            "selection_search_case": "RAD-001",
            "selection_id_field": "user_id",
            "selection_identity_fields": ["user_id", "first_name", "last_name"],
            "selection_expected_values": {"active_status": 1},
        },
    },
    "details_tests": {
        "RAD-004": {
            "profile_method": "POST", "profile_path_key": "rad_profile",
            "profile_payload_fields": ["id", "user_id"],
            "passport_method": "GET",
            "passport_path": "/docpanel-platformworkspace-api/api/v2/radpassport/{radiologist_id}",
            "expected_status": 200, "error_path": ["response", "error"], "expected_error": 0,
            "content_path": ["content"], "profile_id_field": "user_id",
            "profile_required_fields": ["user_id", "first_name", "last_name"],
            "profile_non_empty_fields": ["user_id", "first_name"],
            "passport_header_field": "Training_dropdown",
            "passport_section_fields": ["category", "category_desc", "has_mandatory_fields", "group"],
        },
    },
    "master_analytics_tests": {
        "RAD-005": {
            "endpoints": [
                {"case_key": "get_state", "required_fields": ["id", "name", "abbr"], "require_results": True},
                {"case_key": "rad_search_filter", "payload_key": "filter_params",
                 "response_type": "object", "check_response_error": False,
                 "required_response_keys": ["modality_filter", "specialty_filter", "sub_spcialty_filter",
                                            "working_hours_filter", "read_type_filter", "patient_age_filter"],
                 "display_response_values": True},
                {"case_key": "roomregionmaster", "required_fields": ["room_id", "room_name"], "require_results": True},
            ],
            "expected_status": 200, "check_response_error": True,
            "required_fields_non_null": True,
            "error_path": ["response", "error"], "expected_error": 0,
            "response_required_fields": ["error", "sys_msg", "message"],
        },
        "RAD-006": {
            "endpoints": [
                {"case_key": "casescount", "required_fields": ["type", "count"]},
                {"case_key": "slatatmetricsmedian", "required_fields": ["total_cases", "active_radiologists"]},
                {"case_key": "modalitycasescount"},
                {"case_key": "roomcasescount"},
                {"case_key": "volumetrend", "required_fields": ["merged_json"]},
            ],
            "expected_status": 200, "check_response_error": False,
            "required_fields_non_null": False,
        },
        "RAD-007": {
            "endpoints": [
                {"case_key": "addendumbyradiologist", "required_fields": ["merged_json"]},
                {"case_key": "addendumbyroom", "required_fields": ["merged_json"]},
                {"case_key": "addendumtrend", "required_fields": ["merged_json"]},
                {"case_key": "addendumbymodality", "required_fields": ["merged_json"]},
            ],
            "expected_status": 200, "check_response_error": False,
            "required_fields_non_null": False, "display_response_values": True,
        },
        "RAD-008": {
            "endpoints": [
                {"case_key": "casesreadmodality", "required_fields": ["merged_json"]},
                {"case_key": "casesreadroom", "required_fields": ["merged_json"]},
                {"case_key": "casesreadradiologist", "required_fields": ["merged_json"]},
            ],
            "expected_status": 200, "check_response_error": False,
            "required_fields_non_null": False, "display_response_values": True,
        },
    },
}

# Merge tests draw case identifiers and patient identifiers from the worklist.
CONFIG["merge_case"] = {
    "worklist_img_center_id": 4159,
    "lookup_img_center_id": 4110,
    "analytics_base_url": "https://analytics-uat.docpanel.com",
    "worklist_path": "/r4r-marketplace-api/public/index.php/api/v1/case/imaging_center/unassigned/{img_center_id}",
    "php_lookup_path": "/r4r-marketplace-api/public/index.php/api/v1/ost/merge_case_from_backend/{mrn}/{primary_case_no}/{mode}/{img_center_id}",
    "csharp_mrn_lookup_path": "/docpanel-platformworkspace-api/api/v2/getcases/ost/merge_case_from_backend/{mrn}/{mode}/{img_center_id}",
    "csharp_case_lookup_path": "/docpanel-platformworkspace-api/api/v2/ost/merge_case_from_backend/{case_numbers}/{primary_case_no}/{mode}/{img_center_id}",
    "php_merge_path": "/r4r-marketplace-api/public/index.php/api/v1/case/merge/{parent_case_id}",
    "csharp_merge_path": "/docpanel-platformworkspace-api/api/v2/case/merge/{parent_case_id}",
    "php_primary_case_no": "0",
    "php_mode": "5",
    "csharp_mrn_mode": "5",
    "csharp_case_mode": "5",
    "case_id_fields": ["case_id", "CaseId", "caseId", "Case_id"],
    "mrn_fields": ["patent_id1", "mrn", "mrn_number", "mrnNumber", "MRN"],
    "case_number_fields": ["case_number", "case_no", "caseNumber", "CaseNumber"],
    "list_fields": ["content", "data", "cases"],
    "status_field": "case_status",
    "status_value": "unassigned",
    "expected_http_status": 200,
    "merge_options": {"scan": True, "attachment": True, "collaboration": False, "report": True, "delete": False},
    "opt_in_env_var": "RUN_MERGE_CASE",
    "test_cases": {
        "MERGE_001": {"lookup_apis": ["php", "csharp_mrn"]},
        "MERGE_002": {"apis": ["php", "csharp"]},
    },
    "comparison_fields": ["case_status"],
    "merged_data_fields": ["other_attachment_urls", "other_attachments"],
    "message_field": "message",
    "error_field": "error",
}

# Each worklist uses the same document checks as Unassigned.
for offset, worklist, section in (
    (8, "readytoassign", "ReadyToAssign"),
    (16, "onhold", "On Hold"),
    (24, "posted", "Posted"),
    (32, "inprogress", "In Progress"),
    (40, "completed", "Completed"),
):
    for case_number in range(1, 9):
        source = CONFIG["view_docs"]["test_cases"][f"DOC_{case_number:03d}"]
        CONFIG["view_docs"]["test_cases"][f"DOC_{case_number + offset:03d}"] = {
            **source,
            "worklist": worklist,
            "worklist_section": section,
        }
