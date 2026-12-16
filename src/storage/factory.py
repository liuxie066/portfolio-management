"""Storage backend factory and backend-requirement guards."""
from __future__ import annotations

from typing import Any, Optional

from src import config

from .protocol import (
    FeishuBackendRequiredError,
    PortfolioStorageProtocol,
    StorageBackendNotImplementedError,
)

SUPPORTED_STORAGE_BACKENDS = frozenset({"feishu", "sqlite"})


def get_storage_backend() -> str:
    """Return the validated active storage backend name ('feishu' or 'sqlite')."""
    return config.get_storage_backend()


def require_feishu_backend(feature: str) -> None:
    """Fail closed when a Feishu Bitable-only entrypoint runs on a non-Feishu backend."""
    backend = get_storage_backend()
    if backend != "feishu":
        raise FeishuBackendRequiredError(feature)


def create_storage(
    *,
    backend: Optional[str] = None,
    feishu_client: Any = None,
    **kwargs: Any,
) -> PortfolioStorageProtocol:
    """Construct the configured storage backend without hardcoding FeishuStorage.

    In PR-1, ``storage.backend == 'feishu'`` is the default and only implemented
    backend; ``storage.backend == 'sqlite'`` fails closed with
    :class:`StorageBackendNotImplementedError` until PR-2 lands ``SqliteStorage``.
    """
    if backend is None:
        selected = get_storage_backend()
    else:
        selected = config.normalize_storage_backend(backend)

    if selected == "feishu":
        from src import feishu_storage

        if feishu_client is None and not kwargs:
            return feishu_storage.FeishuStorage()
        if feishu_client is not None:
            return feishu_storage.FeishuStorage(client=feishu_client, **kwargs)
        return feishu_storage.FeishuStorage(**kwargs)

    if selected == "sqlite":
        raise StorageBackendNotImplementedError("sqlite")

    raise ValueError(f"unsupported storage.backend: {selected!r}")
