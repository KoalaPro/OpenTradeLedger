from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from opentradeledger.api.http_helpers import (
    _set_session_cookie,
    resolve_client_key,
)
from opentradeledger.api.schemas import (
    AuthChangePasswordRequest,
    AuthDisableRequest,
    AuthLoginRequest,
    AuthSetupRequest,
)
from opentradeledger.core.ledger_service import LedgerService
from opentradeledger.core.store import LedgerStore
from opentradeledger.core.venue_health import VenueHealthTracker
from opentradeledger.security.local_auth import (
    AUTH_COOKIE_NAME,
    AuthRateLimitError,
    AuthValidationError,
    LocalAuthManager,
)
from opentradeledger.security.vault import (
    CredentialVault,
)


def register_auth_routes(
    *, app: FastAPI, auth_manager: LocalAuthManager, ledger_service: LedgerService,
    vault: CredentialVault, health_tracker: VenueHealthTracker, store: LedgerStore,
) -> None:
    def _session_status(token: str | None) -> dict[str, Any]:
        status = auth_manager.get_status(token, demo_mode=bool(ledger_service.demo_mode))
        if status["authenticated"]:
            status["explicit_demo_mode"] = bool(ledger_service.demo_mode)
            status["account_revision"] = f"{vault.accounts_revision()}.{health_tracker.display_revision()}"
            status["last_sync_ms"] = int(store.get_meta("last_sync_ms", 0) or 0)
        return status

    @app.get("/api/v1/auth/status")
    async def auth_status(request: Request, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return _session_status(request.cookies.get(AUTH_COOKIE_NAME))

    @app.post("/api/v1/auth/setup")
    async def auth_setup(body: AuthSetupRequest, request: Request) -> Response:
        try:
            auth_manager.setup_password(body.password)
        except AuthValidationError as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})
        token, ttl = auth_manager.issue_session_token(remember=body.remember)
        st = _session_status(token)
        resp = JSONResponse(content={"ok": True, **st})
        _set_session_cookie(resp, token, ttl, body.remember, request=request)
        return resp

    @app.post("/api/v1/auth/skip")
    async def auth_skip() -> Response:
        try:
            auth_manager.skip_setup()
        except AuthValidationError as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})
        st = _session_status(None)
        return JSONResponse(content={"ok": True, **st})

    @app.post("/api/v1/auth/login")
    async def auth_login(body: AuthLoginRequest, request: Request) -> Response:
        try:
            auth_manager.authenticate(body.password, client_key=resolve_client_key(request))
        except AuthRateLimitError as exc:
            return JSONResponse(
                status_code=429,
                content={"detail": str(exc), "retry_after_sec": exc.retry_after_sec},
            )
        except AuthValidationError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})

        token, ttl = auth_manager.issue_session_token(remember=body.remember)
        st = _session_status(token)
        resp = JSONResponse(content={"ok": True, **st})
        _set_session_cookie(resp, token, ttl, body.remember, request=request)
        return resp

    @app.post("/api/v1/auth/logout")
    async def auth_logout() -> Response:
        st = _session_status(None)
        resp = JSONResponse(content={"ok": True, **st})
        resp.delete_cookie(key=AUTH_COOKIE_NAME, path="/")
        return resp

    @app.post("/api/v1/auth/change-password")
    async def auth_change_password(body: AuthChangePasswordRequest, request: Request) -> Response:
        cur_tok = request.cookies.get(AUTH_COOKIE_NAME)
        if not auth_manager.is_request_allowed(cur_tok, demo_mode=bool(ledger_service.demo_mode)):
            return JSONResponse(status_code=401, content={"detail": "Authentication required", "auth_required": True})
        try:
            auth_manager.change_password(
                body.current_password,
                body.new_password,
                client_key=resolve_client_key(request),
            )
        except AuthRateLimitError as exc:
            return JSONResponse(
                status_code=429,
                content={"detail": str(exc), "retry_after_sec": exc.retry_after_sec},
            )
        except AuthValidationError as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})

        token, ttl = auth_manager.issue_session_token(remember=body.remember)
        st = _session_status(token)
        resp = JSONResponse(content={"ok": True, **st})
        _set_session_cookie(resp, token, ttl, body.remember, request=request)
        return resp

    @app.post("/api/v1/auth/disable")
    async def auth_disable_password(body: AuthDisableRequest, request: Request) -> Response:
        cur_tok = request.cookies.get(AUTH_COOKIE_NAME)
        if not auth_manager.is_request_allowed(cur_tok, demo_mode=bool(ledger_service.demo_mode)):
            return JSONResponse(status_code=401, content={"detail": "Authentication required", "auth_required": True})
        try:
            auth_manager.disable_password(body.current_password, client_key=resolve_client_key(request))
        except AuthRateLimitError as exc:
            return JSONResponse(
                status_code=429,
                content={"detail": str(exc), "retry_after_sec": exc.retry_after_sec},
            )
        except AuthValidationError as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})

        st = _session_status(None)
        resp = JSONResponse(content={"ok": True, **st})
        resp.delete_cookie(key=AUTH_COOKIE_NAME, path="/")
        return resp
