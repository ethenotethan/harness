"""Bearer and Apple WebSocket fallback authentication for the API adapter."""

from __future__ import annotations

import hmac
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiohttp import web

logger = logging.getLogger("gateway.platforms.api_server")


class APIRequestAuthMixin:
    @staticmethod
    def _auth_failed_response() -> web.Response:
        from aiohttp import web

        return web.json_response(
            {"error": {"message": "Invalid gateway API key (API_SERVER_KEY)", "type": "gateway_auth_error",
                       "code": "gateway_auth_failed"}},
            status=401)

    def _check_auth(self, request: web.Request, *, expected_key: str | None = None) -> web.Response | None:
        """Validate the Bearer token; None when OK, else a 401. The no-key branch (connect()
        refuses to start without API_SERVER_KEY) exists for tests/manual wiring on the default
        listener only; named profiles fail closed rather than inherit the owner's key."""
        from gateway.platforms.api_server import _api_request_profile

        profile = _api_request_profile.get()
        if expected_key is None:
            expected_key = self._expected_api_key()
        if not expected_key:
            if not (profile and profile != "default"):
                return None
            logger.warning(
                "API server rejected request for profile %r: no profile-scoped "
                "API_SERVER_KEY is configured; %s",
                profile, self._request_audit_log_suffix(request))
            return self._auth_failed_response()
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
            # Compare as bytes: compare_digest raises TypeError on non-ASCII str, and the
            # token is raw client input — a stray byte must 401, not 500.
            if hmac.compare_digest(token.encode(), expected_key.encode()):
                return None
        logger.warning("API server rejected invalid API key: %s", self._request_audit_log_suffix(request))
        return self._auth_failed_response()

    def _check_ws_auth(self, request: web.Request, *, expected_key: str | None = None) -> web.Response | None:
        """Authenticate a WebSocket upgrade with an Apple-client fallback."""
        if expected_key is None:
            expected_key = self._expected_api_key()
        query_key = request.query.get("api_key", "")
        if expected_key and query_key and hmac.compare_digest(
            query_key.encode(), expected_key.encode()
        ):
            return None
        return self._check_auth(request, expected_key=expected_key)
