"""
Client for the Moodle web services (REST protocol, webservice/rest/server.php).
"""

from typing import Any, Dict

import requests

from app.models.organization import Organization
from app.moodle.import_students import _internal_url


class MoodleWebServiceError(Exception):
    def __init__(self, errorcode: str, message: str):
        super().__init__(message)
        self.errorcode = errorcode


def _flatten(name: str, value: Any, out: Dict[str, Any]) -> None:
    """Moodle expects nested parameters as groups[0][name]=..."""
    if isinstance(value, dict):
        for key, item in value.items():
            _flatten(f"{name}[{key}]", item, out)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _flatten(f"{name}[{index}]", item, out)
    else:
        out[name] = value


def call(organization: Organization, token: str, function: str, **params) -> Any:
    data: Dict[str, Any] = {
        "wstoken": token,
        "wsfunction": function,
        "moodlewsrestformat": "json",
    }
    for name, value in params.items():
        _flatten(name, value, data)

    base_url = (organization.lms_api_url or "").rstrip("/")
    url = _internal_url(f"{base_url}/webservice/rest/server.php")
    try:
        response = requests.post(url, data=data, timeout=30)
        result = response.json() if response.content else None
    except (requests.RequestException, ValueError) as e:
        raise MoodleWebServiceError(
            "connection_failed", "Moodle is not reachable."
        ) from e

    # Moodle reports errors with HTTP 200 and an errorcode in the body
    if isinstance(result, dict) and "errorcode" in result:
        message = result.get("message") or result["errorcode"]
        if result.get("debuginfo"):
            message = f"{message} ({result['debuginfo']})"
        raise MoodleWebServiceError(result["errorcode"], message)
    return result
