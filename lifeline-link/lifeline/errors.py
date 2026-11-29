"""Error taxonomy built from the captured sandbox responses.

Three error shapes have been seen:
1. Flat object (Location Retrieval / Verification):
       {"message", "status", "code", "sandbox"}
   Some codes carry an API prefix ("LOCATION_RETRIEVAL.UNABLE_TO_LOCATE"), some don't
   ("SERVICE_NOT_APPLICABLE"), so we always compare on the part after the last dot.
2. List (Network Availability):
       {"errors": [{"code", "issue", "suggested_action", "field", "value", "location", "link"}]}
3. Gateway error (seen live, any API, when the token is rejected):
       {"okapi_error": "CLIENT ERROR [401]: Authorisation required"}
4. Item list inside a partial success (Loss of Connectivity 207):
       {"subscriptions": [...], "errors": [{"code", "status", ...}]}
   (fields per the portal description; the exact 207 body has not been captured yet)
"""
from __future__ import annotations

from typing import Any

from .models import ApiError, ErrorCategory

C = ErrorCategory

CODE_CATEGORY: dict[str, ErrorCategory] = {
    # location retrieval / verification
    "UNABLE_TO_LOCATE": C.NO_LOCATION,
    "UNABLE_TO_FULFILL_MAX_AGE": C.CONSTRAINT_NOT_MET,      # note: double L in the code
    "UNABLE_TO_FULFILL_MAX_SURFACE": C.CONSTRAINT_NOT_MET,
    "SERVICE_NOT_APPLICABLE": C.NOT_ELIGIBLE,
    "UNSUPPORTED_IDENTIFIER": C.NOT_ELIGIBLE,
    "IDENTIFIER_NOT_FOUND": C.NOT_MONITORED,
    "PERMISSION_DENIED": C.NOT_MONITORED,
    "AREA_NOT_COVERED": C.AREA_NOT_COVERED,
    # loss of connectivity (207 item errors)
    "AUTHORIZATION_ERROR": C.NOT_MONITORED,
    "SUBSCRIPTION_EXISTS": C.ALREADY_EXISTS,
    # our own mistakes: raise a system alert, never a crew verdict
    "INVALID_AREA": C.CLIENT_BUG,        # "The requested area is too small"
    "OUT_OF_RANGE": C.CLIENT_BUG,
    "INVALID_ARGUMENT": C.CLIENT_BUG,
    "MISSING_IDENTIFIER": C.CLIENT_BUG,
    # transport
    "TRANSPORT_ERROR": C.TRANSIENT,
    "UNAUTHENTICATED": C.AUTH,
}


def normalise_code(raw: str | None) -> str:
    if not raw:
        return ""
    return str(raw).rsplit(".", 1)[-1].strip().upper()


def categorise(code: str, http_status: int | None) -> ErrorCategory:
    if code in CODE_CATEGORY:
        return CODE_CATEGORY[code]
    if http_status is None or http_status == 0 or http_status >= 500:
        return C.TRANSIENT
    if http_status == 400:
        return C.CLIENT_BUG
    if http_status == 401:
        return C.AUTH
    if http_status == 403:
        return C.NOT_MONITORED
    return C.UNKNOWN


def _make(api: str, status: int | None, raw_code: Any, message: Any, subject: Any = None) -> ApiError:
    code = normalise_code(raw_code) or (f"HTTP_{status}" if status is not None else "UNKNOWN")
    return ApiError(
        api=api,
        http_status=status,
        code=code,
        raw_code=str(raw_code) if raw_code is not None else None,
        message=str(message or ""),
        category=categorise(code, status),
        subject=str(subject) if subject is not None else None,
    )


def parse_errors(api: str, http_status: int | None, body: Any) -> list[ApiError]:
    """Turn any error body into a list of ApiError. Never raises."""
    if isinstance(body, dict):
        items = body.get("errors")
        if isinstance(items, list) and items:
            out = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                out.append(_make(
                    api,
                    item.get("status", http_status),
                    item.get("code"),
                    item.get("issue") or item.get("message") or item.get("detail"),
                    item.get("msisdn") or item.get("phoneNumber"),
                ))
            if out:
                return out
        if "code" in body:
            return [_make(api, body.get("status", http_status), body.get("code"), body.get("message"))]
        if "okapi_error" in body:
            code = "UNAUTHENTICATED" if http_status == 401 else None
            return [_make(api, http_status, code, body["okapi_error"])]
    return [_make(api, http_status, None, f"Unrecognised error body: {str(body)[:200]}")]
