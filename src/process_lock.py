"""Small same-host process locks and host-wide quiesce barrier."""
from __future__ import annotations

import fcntl
import hashlib
import math
import threading
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Iterator

from src import config


_QUIESCE_THREAD_STATE = threading.local()
_PROCESS_LOCK_THREAD_STATE = threading.local()
_WORKER_OWNERSHIP_LOCK_KEY = "futu-refresh-worker"


class HostQuiesceTimeoutError(TimeoutError):
    """Raised when acquiring host-quiesce.lock exceeds its bounded timeout."""

    def __init__(self, mode: str, lock_path: Path, timeout: float) -> None:
        self.code = "HOST_QUIESCE_TIMEOUT"
        self.mode = mode
        self.lock_path = lock_path
        self.timeout = timeout
        super().__init__(
            f"HOST_QUIESCE_TIMEOUT: failed to acquire host-quiesce.lock ({mode}) "
            f"at {lock_path} within {timeout:.2f}s"
        )


def host_quiesce_lock_path(data_dir: Path | None = None) -> Path:
    """Return the canonical host-wide quiesce barrier file path."""
    lock_dir = (data_dir or config.get_data_dir()) / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / "host-quiesce.lock"


def resolve_quiesce_data_dir(
    store_root: Path | None = None,
    *,
    data_dir: Path | None = None,
) -> Path:
    """Resolve the canonical host quiesce lock root (explicit data_dir or PM_DATA_DIR).

    Never derives a separate lock root from an external database path, so all
    writers for the same instance share one host-quiesce.lock barrier.
    """
    _ = store_root
    if data_dir is not None:
        return Path(data_dir).expanduser()
    return config.get_data_dir()


def validate_quiesce_timeout(timeout: float | None) -> float | None:
    """Validate an optional lock timeout: None (unbounded) or finite non-negative seconds."""
    if timeout is None:
        return None
    if isinstance(timeout, bool):
        raise ValueError(f"timeout must be a finite non-negative number, got {timeout!r}")
    value = float(timeout)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"timeout must be a finite non-negative number, got {timeout!r}")
    return value


def _thread_quiesce_counts() -> dict[str, list[int]]:
    counts = getattr(_QUIESCE_THREAD_STATE, "counts", None)
    if counts is None:
        counts = {}
        _QUIESCE_THREAD_STATE.counts = counts
    return counts


def _thread_process_lock_counts() -> dict[str, int]:
    counts = getattr(_PROCESS_LOCK_THREAD_STATE, "counts", None)
    if counts is None:
        counts = {}
        _PROCESS_LOCK_THREAD_STATE.counts = counts
    return counts


def _acquire_flock(
    fd: int,
    *,
    lock_flag: int,
    blocking: bool,
    timeout: float | None,
    mode_label: str,
    lock_path: Path,
) -> None:
    validated_timeout = validate_quiesce_timeout(timeout)
    if not blocking:
        fcntl.flock(fd, lock_flag | fcntl.LOCK_NB)
        return
    if validated_timeout is None:
        fcntl.flock(fd, lock_flag)
        return
    deadline = time.monotonic() + validated_timeout
    while True:
        try:
            fcntl.flock(fd, lock_flag | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HostQuiesceTimeoutError(mode_label, lock_path, validated_timeout) from None
            time.sleep(min(0.02, remaining))


@contextmanager
def host_quiesce_shared(
    *,
    data_dir: Path | None = None,
    blocking: bool = True,
    timeout: float | None = None,
) -> Iterator[None]:
    """Acquire shared writer participation on ``host-quiesce.lock`` (LOCK_SH).

    Reentrant within the same thread (both LOCK_SH inside LOCK_SH and LOCK_SH
    inside LOCK_EX) so nested storage/service writers never self-deadlock when
    another process is queued for LOCK_EX.
    """
    validated_timeout = validate_quiesce_timeout(timeout)
    lock_path = host_quiesce_lock_path(data_dir)
    resolved_key = str(lock_path.resolve())
    counts = _thread_quiesce_counts()
    state = counts.get(resolved_key)
    if state is not None and (state[0] > 0 or state[1] > 0):
        state[0] += 1
        try:
            yield
        finally:
            state[0] -= 1
            if state[0] == 0 and state[1] == 0:
                counts.pop(resolved_key, None)
        return

    with lock_path.open("a+") as handle:
        _acquire_flock(
            handle.fileno(),
            lock_flag=fcntl.LOCK_SH,
            blocking=blocking,
            timeout=validated_timeout,
            mode_label="LOCK_SH",
            lock_path=lock_path,
        )
        counts[resolved_key] = [1, 0]
        try:
            yield
        finally:
            state = counts.get(resolved_key)
            if state is not None:
                state[0] = max(0, state[0] - 1)
                if state[0] == 0 and state[1] == 0:
                    counts.pop(resolved_key, None)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def host_quiesce_exclusive(
    *,
    data_dir: Path | None = None,
    blocking: bool = True,
    timeout: float | None = 30.0,
) -> Iterator[None]:
    """Acquire exclusive quiesce barrier on ``host-quiesce.lock`` (LOCK_EX).

    Used by consistent-recovery backup and initialization to wait for all
    in-flight writers and block new writers until capture completes.
    """
    validated_timeout = validate_quiesce_timeout(timeout)
    lock_path = host_quiesce_lock_path(data_dir)
    resolved_key = str(lock_path.resolve())
    counts = _thread_quiesce_counts()
    state = counts.get(resolved_key)
    if state is not None:
        if state[0] > 0 and state[1] == 0:
            raise RuntimeError(
                "lock order violation: cannot upgrade host_quiesce_shared to "
                f"host_quiesce_exclusive in the same thread ({lock_path})"
            )
        if state[1] > 0:
            state[1] += 1
            try:
                yield
            finally:
                state[1] -= 1
                if state[0] == 0 and state[1] == 0:
                    counts.pop(resolved_key, None)
            return

    with lock_path.open("a+") as handle:
        _acquire_flock(
            handle.fileno(),
            lock_flag=fcntl.LOCK_EX,
            blocking=blocking,
            timeout=validated_timeout,
            mode_label="LOCK_EX",
            lock_path=lock_path,
        )
        counts[resolved_key] = [0, 1]
        try:
            yield
        finally:
            state = counts.get(resolved_key)
            if state is not None:
                state[1] = max(0, state[1] - 1)
                if state[0] == 0 and state[1] == 0:
                    counts.pop(resolved_key, None)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def account_lock_key(account: str) -> str:
    return f"account-write:{account}"


def futu_full_sync_lock_key(account: str) -> str:
    return f"futu-full-sync:{account}"


def nav_history_lock_key() -> str:
    """Return the repository-wide same-host NAV mutation lock key."""
    return "nav-history-write"


def holdings_observation_lock_key(file_token: str, table_id: str) -> str:
    """Coordinate every duplicate observation of the same configured table."""
    target = (str(file_token or "").strip(), str(table_id or "").strip())
    if not all(target):
        raise ValueError("holdings observation lock requires file_token and table_id")
    return f"holdings-observation:{target[0]}:{target[1]}"


def sqlite_holdings_observation_lock_key(db_path: Path | str) -> str:
    """Coordinate every holdings observation targeting the same SQLite database."""
    raw = str(db_path or "").strip()
    if not raw:
        raise ValueError("sqlite holdings observation lock requires db_path")
    resolved = str(Path(raw).expanduser().resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()
    return f"holdings-observation:sqlite:{digest}"


@contextmanager
def holdings_observation_lock(
    *, data_dir: Path | None = None, lock_factory=None,
) -> Iterator[None]:
    """Resolve the active backend target and lock before reading holdings."""
    if config.get_storage_backend() == "sqlite":
        key = sqlite_holdings_observation_lock_key(config.get_sqlite_db_path())
    else:
        try:
            file_token, table_id = config.get_feishu_table_ref("holdings")
            key = holdings_observation_lock_key(file_token, table_id)
        except ValueError:
            if config.get("feishu.tables.holdings"):
                raise
            # Offline/fake-storage callers have no remote target to coordinate.
            key = "holdings-observation:local-unconfigured"
    factory = lock_factory or process_lock
    with factory(key, **({"data_dir": data_dir} if data_dir is not None else {})):
        yield


def holding_record_lock_key(record_id: str) -> str:
    normalized = str(record_id or "").strip()
    if not normalized:
        raise ValueError("holding record lock requires record_id")
    return f"holding-record-write:{normalized}"


def cash_flow_record_lock_key(record_id: str) -> str:
    normalized = str(record_id or "").strip()
    if not normalized:
        raise ValueError("cash flow record lock requires record_id")
    return f"cash-flow-record-write:{normalized}"


@contextmanager
def process_lock(
    key: str,
    *,
    data_dir: Path | None = None,
    blocking: bool = True,
    quiesce: bool | None = None,
) -> Iterator[None]:
    """Hold an exclusive same-host lock; nonblocking contention raises BlockingIOError."""
    key_str = str(key)
    use_quiesce = (key_str != _WORKER_OWNERSHIP_LOCK_KEY) if quiesce is None else bool(quiesce)
    digest = hashlib.sha256(key_str.encode("utf-8")).hexdigest()
    lock_dir = (data_dir or config.get_data_dir()) / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = lock_dir / f"{digest}.lock"
    resolved_lock_key = str(lock_file.resolve())
    held_counts = _thread_process_lock_counts()

    # Allow same-thread reuse of the already-held top-level NAV write lock when
    # outer maintenance/service layers acquire nav-history-write before account
    # locks and inner repository methods re-enter nav-history-write.
    if blocking and key_str == nav_history_lock_key() and held_counts.get(resolved_lock_key, 0) > 0:
        held_counts[resolved_lock_key] += 1
        try:
            yield
        finally:
            remaining = held_counts.get(resolved_lock_key, 1) - 1
            if remaining <= 0:
                held_counts.pop(resolved_lock_key, None)
            else:
                held_counts[resolved_lock_key] = remaining
        return

    quiesce_cm = (
        host_quiesce_shared(data_dir=data_dir, blocking=blocking)
        if use_quiesce
        else nullcontext()
    )
    with quiesce_cm:
        with lock_file.open("a+") as handle:
            flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            fcntl.flock(handle.fileno(), flags)
            held_counts[resolved_lock_key] = held_counts.get(resolved_lock_key, 0) + 1
            try:
                yield
            finally:
                remaining = held_counts.get(resolved_lock_key, 1) - 1
                if remaining <= 0:
                    held_counts.pop(resolved_lock_key, None)
                else:
                    held_counts[resolved_lock_key] = remaining
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
