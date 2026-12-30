import json
import logging
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from .diagnostics import describe_error, describe_response, quote_redacted

log = logging.getLogger("shaking_poster")

LOCKED = "X token refresh needs manual recovery; reauthorize and replace the token file"


def save_tokens(path: str | Path, tokens: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".x_tokens-", delete=False
        ) as file:
            temporary = Path(file.name)
            os.chmod(temporary, 0o600)
            json.dump(tokens, file, allow_nan=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def oauth_tokens(
    result: object, client_id: str, refresh_token: str | None = None
) -> dict[str, Any]:
    if (
        not isinstance(result, dict)
        or not isinstance(result.get("access_token"), str)
        or not result["access_token"]
        or str(result.get("token_type", "")).lower() != "bearer"
        or type(result.get("expires_in")) not in (int, float)
        or not math.isfinite(result["expires_in"])
        or result["expires_in"] <= 60
    ):
        raise ValueError(
            "X returned invalid OAuth 2.0 tokens; reauthorize and replace the token file"
        )
    refresh_token = result.get("refresh_token", refresh_token)
    if not isinstance(refresh_token, str) or not refresh_token:
        raise ValueError("X returned an invalid refresh token; authorize with offline.access")
    if "scope" in result:
        scope = result["scope"]
        if not isinstance(scope, str):
            raise ValueError("X returned invalid OAuth 2.0 scopes")
        scopes = set(scope.split())
        if not {
            "tweet.read",
            "tweet.write",
            "users.read",
            "offline.access",
        } <= scopes or not scopes & {"media", "media.write"}:
            raise ValueError("X tokens lack required posting, media or offline scopes; reauthorize")
    return {
        "client_id": client_id,
        "access_token": result["access_token"],
        "refresh_token": refresh_token,
        "expires_at": time.time() + result["expires_in"],
        "issued_at": time.time(),
        "refresh_pending": False,
    }


class XClient:
    def __init__(
        self,
        client_id: str | None,
        client_secret: str | None,
        access_token: str | None,
        refresh_token: str | None,
        token_path: str | Path,
    ) -> None:
        if not client_id:
            raise ValueError("X_CLIENT_ID is required")
        self.session = requests.Session()
        self.base = "https://api.x.com"
        self.client_id = client_id
        self.client_secret = client_secret
        self.token_path = Path(token_path)
        # In-memory posting health, reported by GET /status.
        self.last_error: str | None = None
        self.last_post_at: float | None = None
        self.tokens: dict[str, Any] = {
            "client_id": client_id,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": 0,
            "refresh_pending": False,
        }
        source = "environment"
        if self.token_path.exists():
            self._reload_tokens()
            source = "file"
        elif not access_token or not refresh_token:
            raise ValueError("Authorize first or supply X_ACCESS_TOKEN and X_REFRESH_TOKEN")
        log.info(
            "x_client_ready token_source=%s client_secret_set=%s refresh_state=%s %s",
            source,
            bool(client_secret),
            self._refresh_state(),
            self._token_details(),
        )
        # Stay running so reports are still queued and /status shows the problem.
        if self._refresh_state() == "rejected":
            self.last_error = "stage=startup reason=x_reauthorization_required"
            log.error(
                "x_token_locked action=reauthorize cause=[%s]", self.tokens.get("refresh_error")
            )

    def _refresh_state(self) -> str:
        if not self.tokens["refresh_pending"]:
            return "ok"
        # Without a recorded rejection the outcome is unknown, so X gets to decide on a retry.
        return "rejected" if self.tokens.get("refresh_error") else "unfinished"

    def _token_details(self) -> str:
        now = time.time()
        expires_at = self.tokens["expires_at"]
        details = f"access_expires_in_s={int(expires_at - now) if expires_at else 'unknown'}"
        issued_at = self.tokens.get("issued_at")
        if isinstance(issued_at, (int, float)):
            details += f" token_age_s={int(now - issued_at)}"
        return details

    def _secrets(self) -> tuple[object, ...]:
        return (self.client_secret, self.tokens["access_token"], self.tokens["refresh_token"])

    def _reload_tokens(self) -> None:
        tokens = json.loads(self.token_path.read_text(encoding="utf-8"))
        if (
            not isinstance(tokens, dict)
            or tokens.get("client_id") != self.client_id
            or not isinstance(tokens.get("access_token"), str)
            or not tokens["access_token"]
            or not isinstance(tokens.get("refresh_token"), str)
            or not tokens["refresh_token"]
            or type(tokens.get("expires_at")) not in (int, float)
            or not math.isfinite(tokens["expires_at"])
            or type(tokens.get("refresh_pending")) is not bool
        ):
            raise ValueError(
                "Invalid X token file or client ID mismatch; reauthorize and replace the token file"
            )
        self.tokens = tokens

    def _save_tokens(self, tokens: dict[str, Any]) -> None:
        save_tokens(self.token_path, tokens)

    def _check_locked(self) -> None:
        if self._refresh_state() == "rejected":
            log.error(
                "x_token_locked action=reauthorize cause=[%s]", self.tokens.get("refresh_error")
            )
            raise RuntimeError(LOCKED)

    def _refresh(self) -> None:
        self._check_locked()
        log.info("x_token_refresh_started %s", self._token_details())
        response = None
        try:
            response = self._request_refresh()
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError("X token endpoint returned an unexpected status")
            tokens = oauth_tokens(response.json(), self.client_id, self.tokens["refresh_token"])
            self._save_tokens(tokens)
        except Exception as exc:
            cause = describe_error(exc)
            if response is not None:
                cause = f"{cause} {describe_response(response, self._secrets())}".strip()
            # 400: X rejected the refresh token. 200: X already rotated it. Neither can be retried.
            rejected = response is not None and response.status_code in (200, 400)
            log.error(
                "x_token_refresh_failed action=%s %s %s",
                "reauthorize" if rejected else "retry_on_next_request",
                cause,
                self._token_details(),
            )
            if rejected:
                self._lock(cause)
            raise
        self.tokens = tokens
        log.info("x_token_refresh_completed %s", self._token_details())

    def _lock(self, cause: str) -> None:
        self.tokens = {**self.tokens, "refresh_pending": True, "refresh_error": cause}
        try:
            self._save_tokens(self.tokens)
        except OSError as exc:
            log.error("x_token_lock_not_saved %s", describe_error(exc))

    def _request_refresh(self) -> requests.Response:
        pending = {**self.tokens, "refresh_pending": True}
        self._save_tokens(pending)
        self.tokens = pending
        data = {"grant_type": "refresh_token", "refresh_token": self.tokens["refresh_token"]}
        auth = None
        if self.client_secret:
            auth = (quote(self.client_id, safe=""), quote(self.client_secret, safe=""))
        else:
            data["client_id"] = self.client_id
        # A connection left idle for hours may be silently dead; don't risk a single-use token on it.
        self.session.close()
        return self.session.post(
            self.base + "/2/oauth2/token", data=data, auth=auth, timeout=30, allow_redirects=False
        )

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            return self._send(method, path, **kwargs)
        except Exception as exc:
            self.last_error = describe_error(exc)
            raise

    def _send(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if self.token_path.exists():
            previous = self.tokens["refresh_token"]
            self._reload_tokens()
            if self.tokens["refresh_token"] != previous:
                # Written by the authorization helper or by another instance sharing the volume.
                log.info("x_tokens_changed_on_disk %s", self._token_details())
        self._check_locked()
        reason = None
        if self.tokens["refresh_pending"]:
            reason = "unfinished_refresh"
        elif time.time() >= self.tokens["expires_at"] - 60:
            reason = "access_token_expiring"
        if reason:
            log.info("x_token_refresh_needed reason=%s", reason)
            self._refresh()
        response = self.session.request(
            method,
            self.base + path,
            timeout=30,
            headers={"Authorization": f"Bearer {self.tokens['access_token']}"},
            allow_redirects=False,
            **kwargs,
        )
        # Only replay after an explicit authentication rejection, never after a timeout.
        if response.status_code == 401:
            log.warning(
                "x_token_refresh_needed reason=unauthorized endpoint=%s %s",
                path,
                describe_response(response, self._secrets()),
            )
            self._refresh()
            response = self.session.request(
                method,
                self.base + path,
                timeout=30,
                headers={"Authorization": f"Bearer {self.tokens['access_token']}"},
                allow_redirects=False,
                **kwargs,
            )
        if not 200 <= response.status_code < 300:
            log.error(
                "x_api_request_failed method=%s endpoint=%s http_status=%s %s",
                method,
                path,
                response.status_code,
                describe_response(response, self._secrets()),
            )
        response.raise_for_status()
        if not 200 <= response.status_code < 300:
            raise ValueError("X API returned an unexpected status")
        if not response.content:
            return {}
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("X API returned an invalid response object")
        return result

    def upload(self, data: bytes) -> str:
        result = self._request(
            "POST",
            "/2/media/upload/initialize",
            json={
                "media_type": "image/gif",
                "total_bytes": len(data),
                "media_category": "tweet_gif",
            },
        )
        media_id = result["data"]["id"]
        if not isinstance(media_id, str) or not media_id:
            raise ValueError("X returned an invalid media ID")
        chunk_size = 4 * 1024 * 1024
        for index, offset in enumerate(range(0, len(data), chunk_size)):
            self._request(
                "POST",
                f"/2/media/upload/{media_id}/append",
                data={"segment_index": str(index)},
                files={"media": ("replay.gif", data[offset : offset + chunk_size], "image/gif")},
            )
        result = self._request("POST", f"/2/media/upload/{media_id}/finalize")
        info = result.get("data", {}).get("processing_info")
        deadline = time.monotonic() + 300
        while info:
            state = info.get("state")
            if state == "succeeded":
                break
            if state == "failed":
                log.error(
                    "x_media_processing_failed x_error=%s",
                    quote_redacted(info.get("error"), self._secrets()),
                )
                raise RuntimeError(f"X media processing failed: {info.get('error')}")
            if state not in ("pending", "in_progress") or time.monotonic() >= deadline:
                raise RuntimeError(f"Unexpected or timed-out X media processing state: {state}")
            time.sleep(min(max(int(info.get("check_after_secs", 1)), 1), 30))
            info = self._request(
                "GET", "/2/media/upload", params={"command": "STATUS", "media_id": media_id}
            )["data"]["processing_info"]
        return media_id

    def post(self, text: str, media_id: str) -> str:
        result = self._request(
            "POST", "/2/tweets", json={"text": text, "media": {"media_ids": [media_id]}}
        )
        return self._posted(result)

    def reply(self, text: str, post_id: str) -> str:
        result = self._request(
            "POST",
            "/2/tweets",
            json={
                "text": text,
                "reply": {"in_reply_to_tweet_id": post_id},
            },
        )
        return self._posted(result)

    def _posted(self, result: dict[str, Any]) -> str:
        post_id = result["data"]["id"]
        if not isinstance(post_id, str) or not post_id:
            raise ValueError("X returned an invalid post ID")
        # Only a completed post clears an error; earlier upload calls can succeed and then fail.
        self.last_error = None
        self.last_post_at = time.time()
        return post_id
