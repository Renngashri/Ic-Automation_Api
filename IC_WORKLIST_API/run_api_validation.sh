#!/bin/bash
set -e
cd "$(dirname "$0")"
pytest -v test_critical_finding_settings.py test_sending_preferences.py test_peer_review.py test_account_settings.py
python create_xlsx_previews.py
