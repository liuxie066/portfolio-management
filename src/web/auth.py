"""Disk-backed accounts, revocable sessions, and per-IP login rate limiting."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import math
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import threading
import time
from typing import Callable, Iterator

SESSION_COOKIE_NAME = "pm_web_session"
DEFAULT_SESSION_TTL_SECONDS = 43200

ALGORITHM = "scrypt-v1"
SCRYPT_N = 32768
SCRYPT_R = 8
SCRYPT_P = 3
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 128 * 1024 * 1024

DEFAULT_MAX_RATE_LIMIT_KEYS = 1024


class AuthError(ValueError):
    """Base authentication store error."""


class InvalidPasswordError(AuthError):
    """Raised when a password fails length or type validation."""


class InvalidCredentialsError(AuthError):
    """Raised when username/password verification fails."""


class SessionExpiredError(AuthError):
    """Raised when a session token is missing or expired."""


class AuthStoreAlreadyInitializedError(AuthError):
    """Raised when attempting to overwrite an already initialized auth database."""


def database_path(state_dir: str | Path) -> Path:
    """Return the canonical auth database path inside state_dir."""
    return Path(state_dir) / "auth" / "auth.sqlite3"


def password_hash(password: str, salt: bytes) -> bytes:
    """Derive a scrypt-v1 password digest."""
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
        maxmem=SCRYPT_MAXMEM,
    )


def valid_password(value: object) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 1024


def valid_username(value: object) -> bool:
    if not isinstance(value, str) or not (1 <= len(value) <= 100):
        return False
    if value.strip() != value:
        return False
    return all(ord(ch) >= 32 and ord(ch) != 127 for ch in value)


def _resolve_safe_auth_paths(path: str | Path, *, check_file: bool) -> tuple[Path, Path, Path]:
    """Validate state_dir, auth dir, and auth.sqlite3 against symlinks/hardlinks.

    Resolves the parent above state_dir so OS-level directory aliases such as
    macOS `/var -> /private/var` remain compatible, while strictly rejecting
    symlinks on state_dir, state_dir/auth, and auth.sqlite3 as well as hardlinks
    or non-regular files for auth.sqlite3.
    """
    raw = Path(path).expanduser()
    if not raw.is_absolute():
        raw = Path.cwd() / raw
    # Normalize '..' without following symlinks on the last three components.
    db_name = raw.name
    auth_dir_raw = raw.parent
    auth_dir_name = auth_dir_raw.name
    state_dir_raw = auth_dir_raw.parent
    state_dir_name = state_dir_raw.name
    if (
        not db_name
        or db_name in (".", "..")
        or not auth_dir_name
        or auth_dir_name in (".", "..")
        or not state_dir_name
        or state_dir_name in (".", "..")
    ):
        raise AuthError("认证数据库路径结构非法")

    parent_root = state_dir_raw.parent.resolve(strict=False)
    safe_state_dir = parent_root / state_dir_name
    safe_auth_dir = safe_state_dir / auth_dir_name
    safe_db_path = safe_auth_dir / db_name

    for directory in (safe_state_dir, safe_auth_dir):
        if os.path.lexists(directory):
            dir_info = directory.lstat()
            if stat.S_ISLNK(dir_info.st_mode) or not stat.S_ISDIR(dir_info.st_mode):
                raise AuthError("认证目录不能是符号链接或非目录")

    if check_file:
        if not os.path.lexists(safe_db_path):
            raise FileNotFoundError(f"认证数据库不存在: {safe_db_path}")
        info = safe_db_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise AuthError("认证数据库必须是专属目录中的单链普通文件")
    elif os.path.lexists(safe_db_path):
        info = safe_db_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise AuthError("认证数据库不能有符号链接或硬链接别名")

    return safe_state_dir, safe_auth_dir, safe_db_path


class AuthStore:
    """SQLite-backed authentication store with scrypt-v1 and revocable sessions."""

    def __init__(
        self,
        path: str | Path,
        *,
        session_ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
    ) -> None:
        _, _, safe_db_path = _resolve_safe_auth_paths(path, check_file=True)
        self.path: Path = safe_db_path
        self.session_ttl_seconds: int = int(session_ttl_seconds)
        with self.db() as db:
            row = db.execute("SELECT 1 FROM users LIMIT 1").fetchone()
            if row is None:
                raise AuthError("尚未初始化网站账号")

    @contextmanager
    def db(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            f"{self.path.as_uri()}?mode=rw",
            uri=True,
            timeout=10.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                if write and conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            else:
                if write and conn.in_transaction:
                    conn.execute("COMMIT")
        finally:
            conn.close()

    @classmethod
    def initialize(
        cls,
        path: str | Path,
        password: str,
        username: str = "user",
        *,
        session_ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
    ) -> AuthStore:
        """Initialize auth.sqlite3 with 0700 dirs and 0600 DB; refuses overwriting existing user."""
        if not valid_username(username) or not valid_password(password):
            raise InvalidPasswordError("请填写合法用户名及密码（密码长度 1..1024）")

        safe_state_dir, safe_auth_dir, safe_db_path = _resolve_safe_auth_paths(
            path,
            check_file=False,
        )
        safe_state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        safe_state_dir.chmod(0o700)
        safe_auth_dir.mkdir(mode=0o700, parents=False, exist_ok=True)
        safe_auth_dir.chmod(0o700)

        # Re-verify directory non-symlink invariant after creation.
        _resolve_safe_auth_paths(safe_db_path, check_file=False)

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(safe_db_path, flags, 0o600)
        except FileExistsError:
            info = safe_db_path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise AuthError("认证数据库不能有符号链接或硬链接别名") from None
        else:
            os.close(fd)

        salt = secrets.token_bytes(16)
        hashed = password_hash(password, salt)

        conn = sqlite3.connect(
            safe_db_path,
            timeout=10.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS users ("
                    "id INTEGER PRIMARY KEY, "
                    "username TEXT NOT NULL UNIQUE, "
                    "algorithm TEXT NOT NULL, "
                    "salt BLOB NOT NULL, "
                    "password_hash BLOB NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS sessions ("
                    "token_hash TEXT PRIMARY KEY, "
                    "user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
                    "csrf TEXT NOT NULL, "
                    "expires REAL NOT NULL)"
                )
                existing = conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
                if existing is not None:
                    raise AuthStoreAlreadyInitializedError("账号已初始化，不能覆盖现有凭据")
                conn.execute(
                    "INSERT INTO users(username, algorithm, salt, password_hash) VALUES (?, ?, ?, ?)",
                    (username, ALGORITHM, salt, hashed),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

        safe_db_path.chmod(0o600)
        return cls(safe_db_path, session_ttl_seconds=session_ttl_seconds)

    @staticmethod
    def verifies(row: sqlite3.Row | None, password: str) -> bool:
        """Constant-time password check; runs full scrypt even when user does not exist."""
        if not valid_password(password):
            return False
        salt = bytes(row["salt"]) if row is not None else bytes(16)
        computed = password_hash(password, salt)
        if row is None or row["algorithm"] != ALGORITHM:
            return False
        return hmac.compare_digest(computed, bytes(row["password_hash"]))

    @staticmethod
    def token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def login(self, username: str, password: str, *, now: float | None = None) -> str | None:
        """Authenticate and issue a session token inside BEGIN IMMEDIATE."""
        if not valid_username(username) or not valid_password(password):
            return None
        current_ts = time.time() if now is None else float(now)
        with self.db(write=True) as db:
            row = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            if not self.verifies(row, password):
                return None
            token = secrets.token_urlsafe(32)
            csrf = secrets.token_urlsafe(32)
            db.execute("DELETE FROM sessions WHERE expires <= ?", (current_ts,))
            db.execute(
                "INSERT INTO sessions(token_hash, user_id, csrf, expires) VALUES (?, ?, ?, ?)",
                (self.token_hash(token), row["id"], csrf, current_ts + self.session_ttl_seconds),
            )
            return token

    def session(self, token: str, *, now: float | None = None) -> dict[str, object] | None:
        """Look up an active non-expired session by raw cookie token."""
        if not isinstance(token, str) or not (1 <= len(token) <= 128):
            return None
        current_ts = time.time() if now is None else float(now)
        with self.db() as db:
            row = db.execute(
                "SELECT users.id, users.username, sessions.csrf "
                "FROM sessions JOIN users ON users.id = sessions.user_id "
                "WHERE sessions.token_hash = ? AND sessions.expires > ?",
                (self.token_hash(token), current_ts),
            ).fetchone()
            return dict(row) if row is not None else None

    def logout(self, token: str) -> None:
        """Revoke one session token."""
        if not isinstance(token, str) or not token:
            return
        with self.db(write=True) as db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (self.token_hash(token),))

    def change_password(
        self,
        token: str,
        current_password: str,
        new_password: str,
        *,
        now: float | None = None,
    ) -> None:
        """Change password inside BEGIN IMMEDIATE and revoke all sessions for that user."""
        if not valid_password(new_password):
            raise InvalidPasswordError("新密码不能为空且不能超过 1024 字符")
        current_ts = time.time() if now is None else float(now)
        with self.db(write=True) as db:
            row = db.execute(
                "SELECT users.* FROM sessions JOIN users ON users.id = sessions.user_id "
                "WHERE sessions.token_hash = ? AND sessions.expires > ?",
                (self.token_hash(token), current_ts),
            ).fetchone()
            if row is None:
                raise SessionExpiredError("登录已过期，请重新登录")
            if not self.verifies(row, current_password):
                raise InvalidCredentialsError("当前密码不正确")
            salt = secrets.token_bytes(16)
            hashed = password_hash(new_password, salt)
            db.execute(
                "UPDATE users SET algorithm = ?, salt = ?, password_hash = ? WHERE id = ?",
                (ALGORITHM, salt, hashed, row["id"]),
            )
            db.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))


class _RateEntry:
    __slots__ = ("failures", "blocked_until")

    def __init__(self) -> None:
        self.failures: list[float] = []
        self.blocked_until: float = 0.0

    def expiry(self, window_seconds: int) -> float:
        latest_failure_expiry = (self.failures[-1] + window_seconds) if self.failures else 0.0
        return max(self.blocked_until, latest_failure_expiry)


class LoginRateLimiter:
    """Thread-safe per-IP sliding-window login failure limiter with bounded capacity."""

    def __init__(
        self,
        *,
        window_seconds: int = 900,
        max_failures: int = 10,
        cooldown_seconds: int = 300,
        max_keys: int = DEFAULT_MAX_RATE_LIMIT_KEYS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if window_seconds < 1 or max_failures < 1 or cooldown_seconds < 1 or max_keys < 1:
            raise ValueError("限速参数必须为正整数")
        self.window_seconds = int(window_seconds)
        self.max_failures = int(max_failures)
        self.cooldown_seconds = int(cooldown_seconds)
        self.max_keys = int(max_keys)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, _RateEntry] = {}

    def _prune_entry(self, entry: _RateEntry, now: float) -> bool:
        cutoff = now - self.window_seconds
        if entry.failures:
            entry.failures = [ts for ts in entry.failures if ts > cutoff]
        if entry.blocked_until <= now:
            entry.blocked_until = 0.0
        return bool(entry.failures) or entry.blocked_until > now

    def _evict_if_full(self, now: float) -> None:
        if len(self._entries) < self.max_keys:
            return
        expired_keys = [
            key for key, entry in self._entries.items() if not self._prune_entry(entry, now)
        ]
        for key in expired_keys:
            self._entries.pop(key, None)
        if len(self._entries) < self.max_keys:
            return
        victim = min(
            self._entries.items(),
            key=lambda item: item[1].expiry(self.window_seconds),
        )[0]
        self._entries.pop(victim, None)

    def check(self, key: str) -> int:
        """Return remaining cooldown seconds (>0) if blocked, else 0."""
        with self._lock:
            now = self._clock()
            entry = self._entries.get(key)
            if entry is None:
                return 0
            if not self._prune_entry(entry, now):
                self._entries.pop(key, None)
                return 0
            if entry.blocked_until > now:
                return max(1, math.ceil(entry.blocked_until - now))
            return 0

    def record_failure(self, key: str) -> int:
        """Record a login failure; return cooldown seconds (>0) if threshold reached."""
        with self._lock:
            now = self._clock()
            entry = self._entries.get(key)
            if entry is None:
                self._evict_if_full(now)
                entry = _RateEntry()
                self._entries[key] = entry
            else:
                self._prune_entry(entry, now)

            if entry.blocked_until > now:
                return max(1, math.ceil(entry.blocked_until - now))

            entry.failures.append(now)
            if len(entry.failures) >= self.max_failures:
                entry.failures.clear()
                entry.blocked_until = now + self.cooldown_seconds
                return self.cooldown_seconds
            return 0

    def record_success(self, key: str) -> None:
        """Clear failure history after a successful login."""
        with self._lock:
            self._entries.pop(key, None)

    def tracked_key_count(self) -> int:
        with self._lock:
            return len(self._entries)
