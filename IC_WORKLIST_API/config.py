import os


# Set the API bearer token in the environment or replace this value locally.
TOKEN = os.getenv("CRITICAL_FINDING_AUTH") or os.getenv("API_AUTH_TOKEN") or "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.eyJpc3MiOiJPbmxpbmUgSldUIEJ1aWxkZXIiLCJpYXQiOjE3Mjk2NTM0NzksImV4cCI6MTkxODk1NTg4MiwiYXVkIjoid3d3LmV4YW1wbGUuY29tIiwic3ViIjoianJvY2tldEBleGFtcGxlLmNvbSJ9.IrE1f9lpr4CZ5pvzwXGMoPizQQky5RkGHeUN_K3MNs0"


# API base URLs
CRITICAL_FINDING_BASE_URL = os.getenv(
    "CRITICAL_FINDING_BASE_URL",
    "https://analytics-uat.docpanel.com/docpanel-platformworkspace-api/api/v2",
)
SENDING_PREFERENCE_BASE_URL = os.getenv(
    "SENDING_PREFERENCE_BASE_URL",
    "https://analytics-uat.docpanel.com/roomsexceptionapi/api",
)
CRITICAL_FINDING_ADMIN_BASE_URL = os.getenv(
    "CRITICAL_FINDING_ADMIN_BASE_URL",
    "https://uat.docpanel.com/r4r-marketplace-api/public/index.php/api/v1",
)

# Peer review API base URL
PEER_REVIEW_BASE_URL = os.getenv(
    "PEER_REVIEW_BASE_URL",
    "https://uat.docpanel.com",
)
