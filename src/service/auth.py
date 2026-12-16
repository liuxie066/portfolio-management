"""Lynx API Bearer authentication, CIDR/origin isolation, and backup quiesce coordination."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hmac
import threading
import time
from typing import Any, Iterable, Literal, Optional, Sequence
from uuid import uuid4

from fastapi import Depends, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from src import config
from src.configuration.feishu_credentials import FeishuCredentialConfigError
from src.service.bind import (
    IPNetwork,
    is_ip_in_cidrs,
    is_loopback_client,
    is_non_loopback_socket,
    parse_allowed_cidrs,
)


PM_LYNX_API_VERSION = "portfolio.lynx.v1"
LYNX_API_PREFIX = "/api/lynx/v1"
INTERNAL_QUIESCE_PREFIX = "/internal/backup-quiesce"

LynxScope = Literal["read", "write"]

_READ_ONLY_POST_PATHS = frozenset({
    "/api/lynx/v1/groups/adhoc/overview",
    "/api/v1/analysis/valuation-evidence",
    "/analysis/valuation-evidence",
})

_BEARER_SCHEME = HTTPBearer(
    auto_error=False,
    scheme_name="LynxBearerAuth",
    description=(
        "Bearer token for /api/lynx/v1/* routes. Supplied via systemd encrypted "
        "credential pm-lynx-api-token (write+read) or optional pm-lynx-api-read-token "
        "(read-only), or macOS Keychain."
    ),
)


def is_lynx_api_path(path: str) -> bool:
    return path == LYNX_API_PREFIX or path.startswith(f"{LYNX_API_PREFIX}/")


def lynx_response_headers(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    headers = {
        "Cache-Control": "no-store",
        "X-PM-Lynx-API-Version": PM_LYNX_API_VERSION,
    }
    if extra:
        headers.update(extra)
    return headers


def build_lynx_error_response(
    *,
    status_code: int,
    error_code: str,
    message: str,
    details: Optional[dict[str, Any]] = None,
    extra_headers: Optional[dict[str, str]] = None,
    include_detail: Optional[str] = None,
) -> JSONResponse:
    content: dict[str, Any] = {
        "success": False,
        "error_code": str(error_code),
        "message": str(message),
        "request_id": f"req-{uuid4().hex}",
        "details": dict(details or {}),
    }
    if include_detail is not None:
        content["detail"] = include_detail
    return JSONResponse(
        status_code=int(status_code),
        content=content,
        headers=lynx_response_headers(extra_headers),
    )


class LynxAuthError(Exception):
    """Structured fail-closed auth / CIDR / scope error for Lynx API routes."""

    def __init__(
        self,
        *,
        status_code: int,
        error_code: str,
        message: str,
        details: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        self.status_code = int(status_code)
        self.error_code = str(error_code)
        self.message = str(message)
        self.details = dict(details or {})
        self.headers = dict(headers or {})
        super().__init__(f"{error_code}: {message}")

    def to_response(self) -> JSONResponse:
        return build_lynx_error_response(
            status_code=self.status_code,
            error_code=self.error_code,
            message=self.message,
            details=self.details,
            extra_headers=self.headers,
        )


@dataclass(frozen=True)
class LynxPrincipal:
    """Authenticated caller identity (never stores the raw token)."""

    scope: LynxScope
    token_slot: str
    actor: str
    client_ip: str


@dataclass(frozen=True)
class LynxAuthConfig:
    """Optional injectable auth configuration (primarily for isolated tests)."""

    write_tokens: tuple[str, ...] = ()
    read_tokens: tuple[str, ...] = ()
    allowed_cidrs: Optional[tuple[str, ...]] = None


def _normalize_token_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        stripped = raw.strip()
        return [stripped] if stripped else []
    if isinstance(raw, (list, tuple)):
        items: list[str] = []
        for entry in raw:
            if isinstance(entry, str) and entry.strip():
                items.append(entry.strip())
        return items
    return []


def resolve_lynx_tokens(
    override: Optional[LynxAuthConfig] = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Resolve active (write_tokens, read_tokens) supporting primary/secondary rotation."""
    if override is not None:
        write_tokens = tuple(t for t in override.write_tokens if isinstance(t, str) and t.strip())
        read_tokens = tuple(t for t in override.read_tokens if isinstance(t, str) and t.strip())
        return write_tokens, read_tokens

    write_candidates: list[str] = []
    read_candidates: list[str] = []
    for key in ("service.lynx_api.token", "service.lynx_api.secondary_token"):
        val = config.get(key)
        write_candidates.extend(_normalize_token_list(val))
    write_candidates.extend(_normalize_token_list(config.get("service.lynx_api.tokens")))

    for key in ("service.lynx_api.read_token", "service.lynx_api.read_secondary_token"):
        val = config.get(key)
        read_candidates.extend(_normalize_token_list(val))
    read_candidates.extend(_normalize_token_list(config.get("service.lynx_api.read_tokens")))

    dedup_write = tuple(dict.fromkeys(write_candidates))
    dedup_read = tuple(dict.fromkeys(read_candidates))
    return dedup_write, dedup_read


def resolve_lynx_allowed_networks(
    override: Optional[LynxAuthConfig] = None,
    explicit_cidrs: Optional[Iterable[str]] = None,
) -> tuple[IPNetwork, ...]:
    """Resolve and parse the effective CIDR allowlist for Lynx routes."""
    if explicit_cidrs is not None:
        return parse_allowed_cidrs(explicit_cidrs)
    if override is not None and override.allowed_cidrs is not None:
        return parse_allowed_cidrs(override.allowed_cidrs)
    return parse_allowed_cidrs(config.get_lynx_api_allowed_cidrs())


def authenticate_lynx_bearer(
    authorization: str,
    *,
    write_tokens: Sequence[str],
    read_tokens: Sequence[str],
    client_ip: str = "",
) -> LynxPrincipal:
    """Validate Bearer token in constant time using hmac.compare_digest."""
    if not write_tokens and not read_tokens:
        raise LynxAuthError(
            status_code=503,
            error_code="LYNX_AUTH_NOT_CONFIGURED",
            message="Lynx API bearer token is not configured",
        )

    header_value = str(authorization or "")
    if not header_value.startswith("Bearer "):
        raise LynxAuthError(
            status_code=401,
            error_code="LYNX_AUTH_REQUIRED",
            message="Authorization header with Bearer token is required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    supplied = header_value[7:]
    if not supplied or any(ch.isspace() for ch in supplied):
        raise LynxAuthError(
            status_code=401,
            error_code="LYNX_AUTH_REQUIRED",
            message="Bearer token must be non-empty without whitespace",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Compare against every configured token slot without short-circuiting so timing
    # does not distinguish primary vs secondary or write vs read slots.
    matched_write_slot: Optional[str] = None
    for idx, expected in enumerate(write_tokens):
        if hmac.compare_digest(expected, supplied) and matched_write_slot is None:
            matched_write_slot = f"write:{idx}"

    matched_read_slot: Optional[str] = None
    for idx, expected in enumerate(read_tokens):
        if hmac.compare_digest(expected, supplied) and matched_read_slot is None:
            matched_read_slot = f"read:{idx}"

    if matched_write_slot is not None:
        return LynxPrincipal(
            scope="write",
            token_slot=matched_write_slot,
            actor="lynx_api",
            client_ip=client_ip,
        )
    if matched_read_slot is not None:
        return LynxPrincipal(
            scope="read",
            token_slot=matched_read_slot,
            actor="lynx_api_readonly",
            client_ip=client_ip,
        )

    raise LynxAuthError(
        status_code=401,
        error_code="LYNX_AUTH_INVALID",
        message="Invalid Lynx API bearer token",
        headers={"WWW-Authenticate": "Bearer"},
    )


def enforce_origin_and_cidr(
    request: Request,
    *,
    auth_config: Optional[LynxAuthConfig] = None,
    explicit_cidrs: Optional[Iterable[str]] = None,
) -> Optional[JSONResponse]:
    """Enforce non-bypassable loopback isolation and CIDR allowlisting.

    Never consults X-Forwarded-For, X-Real-IP, Forwarded, Host, or legacy
    PORTFOLIO_SERVICE_ALLOW_REMOTE / --allow-remote overrides.
    """
    path = request.url.path
    client_host = request.client.host if request.client is not None else ""
    server_non_loopback = is_non_loopback_socket(request.scope.get("server"))
    client_is_loopback = is_loopback_client(client_host)
    is_remote_boundary = server_non_loopback or (not client_is_loopback)

    if is_lynx_api_path(path):
        try:
            networks = resolve_lynx_allowed_networks(
                override=auth_config,
                explicit_cidrs=explicit_cidrs,
            )
        except ValueError as exc:
            return build_lynx_error_response(
                status_code=503,
                error_code="LYNX_CONFIG_INVALID",
                message=f"Lynx API CIDR configuration is invalid: {exc}",
            )
        if not is_ip_in_cidrs(client_host, networks):
            return build_lynx_error_response(
                status_code=403,
                error_code="REMOTE_CIDR_DENIED",
                message="client IP is outside service.lynx_api.allowed_cidrs",
                details={"path": path},
            )
        return None

    # Every non-Lynx route (/api/v1/*, /api/v1/agent/*, legacy aliases, /health,
    # /quality/status, /nav/record, /daily-nav-job, /report/*, /internal/*) is
    # unconditionally loopback-only regardless of allow_remote settings.
    if is_remote_boundary:
        headers: dict[str, str] = {"Cache-Control": "no-store"}
        if path.startswith("/api/v1/"):
            headers["X-PM-API-Version"] = "portfolio.api.v1"
        return JSONResponse(
            status_code=403,
            content={
                "success": False,
                "error_code": "LOOPBACK_ONLY_ROUTE",
                "message": "route is restricted to loopback clients only",
                "detail": "portfolio service accepts loopback clients only",
                "request_id": f"req-{uuid4().hex}",
                "details": {"path": path},
            },
            headers=headers,
        )
    return None


def require_lynx_scope(required_scope: LynxScope):
    """Route-level FastAPI dependency binding exact scope ('read' or 'write')."""

    def _dependency(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = Depends(_BEARER_SCHEME),
    ) -> LynxPrincipal:
        auth_config: Optional[LynxAuthConfig] = getattr(
            request.app.state,
            "lynx_auth_config",
            None,
        )
        explicit_cidrs: Optional[Iterable[str]] = getattr(
            request.app.state,
            "lynx_allowed_cidrs",
            None,
        )
        client_host = request.client.host if request.client is not None else ""

        # Defense-in-depth CIDR re-check even if dependency is invoked directly.
        try:
            networks = resolve_lynx_allowed_networks(
                override=auth_config,
                explicit_cidrs=explicit_cidrs,
            )
        except ValueError as exc:
            raise LynxAuthError(
                status_code=503,
                error_code="LYNX_CONFIG_INVALID",
                message=f"Lynx API CIDR configuration is invalid: {exc}",
            ) from None
        if not is_ip_in_cidrs(client_host, networks):
            raise LynxAuthError(
                status_code=403,
                error_code="REMOTE_CIDR_DENIED",
                message="client IP is outside service.lynx_api.allowed_cidrs",
                details={"path": request.url.path},
            )

        try:
            write_tokens, read_tokens = resolve_lynx_tokens(override=auth_config)
        except FeishuCredentialConfigError as exc:
            raise LynxAuthError(
                status_code=503,
                error_code="LYNX_AUTH_UNAVAILABLE",
                message="Lynx API credential backend is unavailable",
                details={"credential_error": exc.code},
            ) from None

        raw_header = request.headers.get("authorization", "")
        if not raw_header and credentials is not None:
            raw_header = f"{credentials.scheme} {credentials.credentials}"

        principal = authenticate_lynx_bearer(
            raw_header,
            write_tokens=write_tokens,
            read_tokens=read_tokens,
            client_ip=client_host,
        )
        if required_scope == "write" and principal.scope != "write":
            raise LynxAuthError(
                status_code=403,
                error_code="LYNX_SCOPE_FORBIDDEN",
                message="write scope token is required for this endpoint",
                details={
                    "required_scope": required_scope,
                    "granted_scope": principal.scope,
                },
            )
        request.state.lynx_principal = principal
        return principal

    return _dependency


def is_quiesce_blocked_request(method: str, path: str) -> bool:
    """Return True when a request must return 503 SERVICE_BACKUP_QUIESCING during backup quiesce."""
    if path == INTERNAL_QUIESCE_PREFIX or path.startswith(f"{INTERNAL_QUIESCE_PREFIX}/"):
        return False
    normalized_method = str(method or "").upper()
    if normalized_method in {"GET", "HEAD", "OPTIONS"}:
        return False
    if normalized_method == "POST" and path in _READ_ONLY_POST_PATHS:
        return False
    return True


class BackupQuiesceCoordinator:
    """In-process bounded-TTL backup quiesce barrier for online consistent-recovery backups."""

    DEFAULT_TTL_SECONDS = 60.0
    MAX_TTL_SECONDS = 300.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = False
        self._lease_id: Optional[str] = None
        self._reason: Optional[str] = None
        self._acquired_at_utc: Optional[str] = None
        self._expires_at_utc: Optional[str] = None
        self._expires_at_monotonic: float = 0.0

    def _expire_if_needed_locked(self, now_mono: float) -> None:
        if self._active and now_mono >= self._expires_at_monotonic:
            self._active = False
            self._lease_id = None
            self._reason = None
            self._acquired_at_utc = None
            self._expires_at_utc = None
            self._expires_at_monotonic = 0.0

    def is_quiescing(self) -> bool:
        with self._lock:
            self._expire_if_needed_locked(time.monotonic())
            return self._active

    def status(self) -> dict[str, Any]:
        with self._lock:
            now_mono = time.monotonic()
            self._expire_if_needed_locked(now_mono)
            remaining = max(0.0, self._expires_at_monotonic - now_mono) if self._active else 0.0
            return {
                "success": True,
                "quiescing": self._active,
                "lease_id": self._lease_id,
                "reason": self._reason,
                "acquired_at_utc": self._acquired_at_utc,
                "expires_at_utc": self._expires_at_utc,
                "remaining_seconds": round(remaining, 3),
            }

    def acquire(
        self,
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        reason: str = "consistent-recovery-backup",
    ) -> dict[str, Any]:
        ttl = float(ttl_seconds)
        if ttl <= 0 or ttl > self.MAX_TTL_SECONDS:
            raise ValueError(f"ttl_seconds must be in (0, {self.MAX_TTL_SECONDS}]")
        with self._lock:
            now_mono = time.monotonic()
            self._expire_if_needed_locked(now_mono)
            if self._active:
                raise RuntimeError("BACKUP_QUIESCE_ALREADY_ACTIVE")
            now_utc = datetime.now(UTC)
            exp_utc = now_utc + timedelta(seconds=ttl)
            self._active = True
            self._lease_id = f"quiesce_{uuid4().hex[:16]}"
            self._reason = str(reason or "consistent-recovery-backup").strip()
            self._acquired_at_utc = now_utc.isoformat().replace("+00:00", "Z")
            self._expires_at_utc = exp_utc.isoformat().replace("+00:00", "Z")
            self._expires_at_monotonic = now_mono + ttl
            return {
                "success": True,
                "quiescing": True,
                "lease_id": self._lease_id,
                "reason": self._reason,
                "ttl_seconds": ttl,
                "acquired_at_utc": self._acquired_at_utc,
                "expires_at_utc": self._expires_at_utc,
            }

    def release(self, *, lease_id: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            now_mono = time.monotonic()
            self._expire_if_needed_locked(now_mono)
            if not self._active:
                return {
                    "success": True,
                    "quiescing": False,
                    "released": False,
                    "reason": "not_active",
                }
            if lease_id is not None and str(lease_id).strip() and str(lease_id).strip() != self._lease_id:
                raise KeyError("BACKUP_QUIESCE_LEASE_MISMATCH")
            released_id = self._lease_id
            self._active = False
            self._lease_id = None
            self._reason = None
            self._acquired_at_utc = None
            self._expires_at_utc = None
            self._expires_at_monotonic = 0.0
            return {
                "success": True,
                "quiescing": False,
                "released": True,
                "lease_id": released_id,
            }
