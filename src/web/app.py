"""Mino Web FastAPI application factory (Phase 1: security/auth foundation + formal login UI)."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from .auth import (
    AuthStore,
    InvalidCredentialsError,
    InvalidPasswordError,
    LoginRateLimiter,
    SESSION_COOKIE_NAME,
    SessionExpiredError,
    valid_password,
)
from .config import WebSettings

logger = logging.getLogger(__name__)

MAX_POST_BODY_BYTES = 65536

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self'; "
    "media-src 'self'; "
    "font-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self'"
)

SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": CSP_HEADER,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
}


def _apply_security_headers(response: Response) -> Response:
    response.headers.setdefault("Content-Security-Policy", CSP_HEADER)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    return response


def _request_id(request: Request) -> str:
    rid = getattr(request.state, "request_id", None)
    if isinstance(rid, str) and rid:
        return rid
    rid = f"req-{uuid.uuid4().hex}"
    request.state.request_id = rid
    return rid


def error_response(
    status_code: int,
    error_code: str,
    message: str,
    *,
    request: Request | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    rid = _request_id(request) if request is not None else f"req-{uuid.uuid4().hex}"
    response = JSONResponse(
        {
            "success": False,
            "error_code": error_code,
            "message": message,
            "request_id": rid,
        },
        status_code=status_code,
        headers=headers,
    )
    return _apply_security_headers(response)


def _parse_unique_json_object(raw_body: bytes) -> dict[str, Any]:
    if len(raw_body) > MAX_POST_BODY_BYTES:
        raise ValueError("payload_too_large")

    def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate_json_key")
            result[key] = value
        return result

    parsed = json.loads(raw_body.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    if not isinstance(parsed, dict):
        raise ValueError("json_object_required")
    return parsed


def create_app(
    settings: WebSettings,
    auth: AuthStore,
    *,
    rate_limiter: LoginRateLimiter | None = None,
) -> FastAPI:
    """Create the Mino Web FastAPI application with strict network/auth/CSP boundaries."""
    application = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    web_root = Path(__file__).resolve().parent
    templates = Environment(
        loader=FileSystemLoader(web_root / "templates"),
        autoescape=select_autoescape(["html", "xml"]),
    )
    limiter = rate_limiter or LoginRateLimiter(
        window_seconds=settings.rate_limit.window_seconds,
        max_failures=settings.rate_limit.max_failures,
        cooldown_seconds=settings.rate_limit.cooldown_seconds,
    )
    login_lock = asyncio.Lock()

    def render_page(
        template_name: str,
        request: Request,
        *,
        include_workspace_context: bool = False,
        **context: Any,
    ) -> HTMLResponse:
        account = getattr(request.state, "account", None) if include_workspace_context else None
        inject_workspace = bool(include_workspace_context and account is not None)
        html = templates.get_template(template_name).render(
            include_workspace_context=inject_workspace,
            csrf=account["csrf"] if inject_workspace else "",
            account_user=account["username"] if inject_workspace else "",
            visible_accounts=settings.visible_accounts if inject_workspace else (),
            default_account=settings.default_account if inject_workspace else "",
            **context,
        )
        return HTMLResponse(html)

    @application.middleware("http")
    async def security_boundary(request: Request, call_next: Any) -> Response:
        rid = _request_id(request)

        # 1. Direct-peer CIDR admission (forwarded headers are never trusted).
        if not request.client or not settings.network.permits_peer(request.client.host):
            return error_response(
                403,
                "FORBIDDEN_PEER",
                "访问来源不在允许网段内",
                request=request,
            )

        # 2. Strict socket-destination numeric Host validation (single Host header).
        origin = settings.network.origin(request.scope, request.headers, settings.port)
        if origin is None:
            return error_response(
                403,
                "FORBIDDEN_HOST",
                "不允许的访问主机",
                request=request,
            )

        # 3. Session resolution.
        token = request.cookies.get(SESSION_COOKIE_NAME, "")
        try:
            account = await run_in_threadpool(auth.session, token)
        except (sqlite3.Error, OSError):
            logger.exception("Auth store unavailable during session lookup [%s]", rid)
            return error_response(
                503,
                "AUTH_STORE_UNAVAILABLE",
                "认证服务暂不可用，请稍后重试",
                request=request,
            )
        request.state.account = account

        path = request.url.path
        is_public_path = path == "/login" or path.startswith("/static/")

        # Enforce session before write checks for protected paths (design §6.1).
        if not is_public_path and account is None:
            if path.startswith("/api/"):
                return error_response(
                    401,
                    "AUTH_REQUIRED",
                    "请先登录",
                    request=request,
                )
            response: Response = RedirectResponse("/login", status_code=303)
            return _apply_security_headers(response)

        # 4. Non-safe method protection: Content-Length, Origin, JSON Content-Type, CSRF.
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            cl_headers = request.headers.getlist("content-length")
            if (
                len(cl_headers) != 1
                or not cl_headers[0].isascii()
                or not cl_headers[0].isdigit()
                or int(cl_headers[0]) > MAX_POST_BODY_BYTES
            ):
                return error_response(
                    413,
                    "PAYLOAD_TOO_LARGE",
                    "请求体过大或缺少有效长度",
                    request=request,
                )
            content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if request.headers.getlist("origin") != [origin] or content_type != "application/json":
                return error_response(
                    403,
                    "FORBIDDEN_ORIGIN",
                    "仅接受同源 JSON 请求",
                    request=request,
                )
            if path != "/login":
                csrf_token = request.headers.get("x-csrf-token", "")
                expected_csrf = str(account["csrf"]) if account else ""
                if not expected_csrf or not hmac.compare_digest(csrf_token, expected_csrf):
                    return error_response(
                        403,
                        "CSRF_FAILED",
                        "安全校验失败，请刷新页面后重试",
                        request=request,
                    )

        try:
            response = await call_next(request)
        except (sqlite3.Error, OSError):
            logger.exception("Store/OS error while handling [%s] %s %s", rid, request.method, path)
            return error_response(
                503,
                "AUTH_STORE_UNAVAILABLE",
                "服务暂不可用，请稍后重试",
                request=request,
            )
        except Exception:
            logger.exception("Unhandled error while handling [%s] %s %s", rid, request.method, path)
            return error_response(
                500,
                "INTERNAL_ERROR",
                "服务内部异常，请稍后重试",
                request=request,
            )

        return _apply_security_headers(response)

    @application.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        status = int(exc.status_code)
        if status == 404:
            return error_response(404, "NOT_FOUND", "请求的资源不存在", request=request)
        if status == 405:
            return error_response(405, "METHOD_NOT_ALLOWED", "不支持的请求方法", request=request)
        return error_response(status, "HTTP_ERROR", "请求处理失败", request=request)

    @application.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        return error_response(422, "INVALID_QUERY_PARAM", "请求参数格式不正确", request=request)

    @application.exception_handler(Exception)
    async def generic_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        rid = _request_id(request)
        logger.exception("Unhandled route exception [%s] %s", rid, request.url.path)
        return error_response(500, "INTERNAL_ERROR", "服务内部异常，请稍后重试", request=request)

    @application.get("/login")
    def login_page(request: Request) -> HTMLResponse:
        return render_page("login.html", request)

    @application.post("/login")
    async def login_submit(request: Request) -> JSONResponse:
        raw_body = await request.body()
        if len(raw_body) > MAX_POST_BODY_BYTES:
            return error_response(413, "PAYLOAD_TOO_LARGE", "请求体过大", request=request)
        try:
            payload = _parse_unique_json_object(raw_body)
        except (ValueError, UnicodeDecodeError):
            return error_response(400, "INVALID_REQUEST", "请提供有效的登录 JSON 请求", request=request)

        if set(payload) != {"username", "password"} or not isinstance(payload["username"], str) or not isinstance(payload["password"], str):
            return error_response(400, "INVALID_REQUEST", "请填写用户名和密码", request=request)

        peer_ip = settings.network.canonical_peer_ip(request.client.host if request.client else "")
        retry_after = limiter.check(peer_ip)
        if retry_after > 0:
            return error_response(
                429,
                "RATE_LIMITED",
                "登录尝试过于频繁，请稍后重试",
                request=request,
                headers={"Retry-After": str(retry_after)},
            )

        async with login_lock:
            retry_after = limiter.check(peer_ip)
            if retry_after > 0:
                return error_response(
                    429,
                    "RATE_LIMITED",
                    "登录尝试过于频繁，请稍后重试",
                    request=request,
                    headers={"Retry-After": str(retry_after)},
                )

            try:
                token = await run_in_threadpool(
                    auth.login,
                    payload["username"],
                    payload["password"],
                )
            except (sqlite3.Error, OSError):
                logger.exception("Auth store error during login [%s]", _request_id(request))
                return error_response(
                    503,
                    "AUTH_STORE_UNAVAILABLE",
                    "认证服务暂不可用，请稍后重试",
                    request=request,
                )

            if token is None:
                cooldown = limiter.record_failure(peer_ip)
                if cooldown > 0:
                    return error_response(
                        429,
                        "RATE_LIMITED",
                        "登录失败次数过多，已触发冷却限制，请稍后重试",
                        request=request,
                        headers={"Retry-After": str(cooldown)},
                    )
                return error_response(
                    401,
                    "INVALID_CREDENTIALS",
                    "用户名或密码不正确",
                    request=request,
                )

            limiter.record_success(peer_ip)

        response = JSONResponse({"success": True, "username": payload["username"]})
        response.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            httponly=True,
            samesite="strict",
            secure=(request.url.scheme == "https"),
            max_age=settings.session_ttl_seconds,
            path="/",
        )
        return response

    @application.post("/api/logout")
    async def logout_submit(request: Request) -> JSONResponse:
        raw_body = await request.body()
        if len(raw_body) > MAX_POST_BODY_BYTES:
            return error_response(413, "PAYLOAD_TOO_LARGE", "请求体过大", request=request)
        try:
            payload = _parse_unique_json_object(raw_body)
        except (ValueError, UnicodeDecodeError):
            return error_response(400, "INVALID_REQUEST", "退出请求格式无效", request=request)
        if payload:
            return error_response(400, "INVALID_REQUEST", "退出请求不得包含多余字段", request=request)

        token = request.cookies.get(SESSION_COOKIE_NAME, "")
        try:
            await run_in_threadpool(auth.logout, token)
        except (sqlite3.Error, OSError):
            logger.exception("Auth store error during logout [%s]", _request_id(request))
            return error_response(
                503,
                "AUTH_STORE_UNAVAILABLE",
                "认证服务暂不可用，请稍后重试",
                request=request,
            )

        response = JSONResponse({"success": True})
        response.delete_cookie(
            SESSION_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="strict",
            secure=(request.url.scheme == "https"),
        )
        return response

    @application.post("/api/password")
    async def change_password_submit(request: Request) -> JSONResponse:
        raw_body = await request.body()
        if len(raw_body) > MAX_POST_BODY_BYTES:
            return error_response(413, "PAYLOAD_TOO_LARGE", "请求体过大", request=request)
        try:
            payload = _parse_unique_json_object(raw_body)
        except (ValueError, UnicodeDecodeError):
            return error_response(400, "INVALID_REQUEST", "修改密码请求格式无效", request=request)

        expected_keys = {"current_password", "new_password", "confirmation"}
        if set(payload) != expected_keys or any(not isinstance(payload[k], str) for k in expected_keys):
            return error_response(400, "INVALID_REQUEST", "请完整填写密码修改字段", request=request)

        if payload["new_password"] != payload["confirmation"]:
            return error_response(400, "PASSWORD_MISMATCH", "两次输入的新密码不一致", request=request)

        if not valid_password(payload["new_password"]) or not valid_password(payload["current_password"]):
            return error_response(400, "INVALID_REQUEST", "密码不能为空且不能超过 1024 字符", request=request)

        token = request.cookies.get(SESSION_COOKIE_NAME, "")
        try:
            await run_in_threadpool(
                auth.change_password,
                token,
                payload["current_password"],
                payload["new_password"],
            )
        except InvalidCredentialsError:
            return error_response(401, "INVALID_CREDENTIALS", "当前密码不正确", request=request)
        except SessionExpiredError:
            return error_response(401, "AUTH_REQUIRED", "登录已过期，请重新登录", request=request)
        except InvalidPasswordError:
            return error_response(400, "INVALID_REQUEST", "新密码格式无效", request=request)
        except (sqlite3.Error, OSError):
            logger.exception("Auth store error during password change [%s]", _request_id(request))
            return error_response(
                503,
                "AUTH_STORE_UNAVAILABLE",
                "认证服务暂不可用，请稍后重试",
                request=request,
            )

        response = JSONResponse({"success": True})
        response.delete_cookie(
            SESSION_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="strict",
            secure=(request.url.scheme == "https"),
        )
        return response

    @application.get("/")
    def workspace_shell(request: Request) -> HTMLResponse:
        return render_page("index.html", request, include_workspace_context=True)

    application.mount(
        "/static",
        StaticFiles(directory=web_root / "static"),
        name="static",
    )
    return application
