import json
from pathlib import Path

import requests

SAFE_REASONS = {
    "Yure selected a different event": "yure_wrong_event",
    "Yure must provide live receiver data with approximate intensity labels": "yure_snapshot_invalid",
    "Yure event snapshot is missing": "yure_snapshot_missing",
    "Yure event changed during capture": "yure_event_changed",
    "Yure map does not show the snapshot's observed prefectures": "yure_map_mismatch",
    "Yure map did not animate during capture": "yure_map_not_animated",
    "X tokens lack required posting, media or offline scopes; reauthorize": "x_scopes_missing",
    "X token refresh needs manual recovery; reauthorize and replace the token file": "x_reauthorization_required",
}


def quote_redacted(value: object, secrets: tuple[object, ...]) -> str:
    """Quote a remote error value on one line, with credentials removed."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    for secret in secrets:
        if isinstance(secret, str) and secret:
            text = text.replace(secret, "[redacted]")
    return json.dumps(" ".join(text.split())[:300])


def describe_response(response: requests.Response, secrets: tuple[object, ...]) -> str:
    """Return only X's documented error fields, never the rest of the body."""
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    return " ".join(
        f"x_{key}={quote_redacted(body[key], secrets)}"
        for key in ("error", "error_description", "title", "detail", "errors")
        if key in body
    )


def describe_error(exc: Exception) -> str:
    """Describe failures without logging untrusted exception messages or request data."""
    location = "unknown"
    traceback = exc.__traceback__
    package_dir = Path(__file__).resolve().parent
    while traceback is not None:
        filename = Path(traceback.tb_frame.f_code.co_filename)
        if filename.parent == package_dir:
            location = f"{filename.name}:{traceback.tb_lineno}"
        traceback = traceback.tb_next
    details = f"error_type={type(exc).__name__} location={location}"
    if len(exc.args) == 1 and isinstance(exc.args[0], str):
        reason = SAFE_REASONS.get(exc.args[0])
        if reason:
            details += f" reason={reason}"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        status = exc.response.status_code
        if isinstance(status, int) and 100 <= status <= 599:
            details += f" http_status={status}"
    return details
