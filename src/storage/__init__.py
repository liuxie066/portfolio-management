"""Backend-agnostic storage abstraction layer for portfolio-management."""
from .factory import (
    SUPPORTED_STORAGE_BACKENDS,
    create_storage,
    get_storage_backend,
    require_feishu_backend,
)
from .protocol import (
    AccountSourcesDiscovery,
    CacheWarmingStorageProtocol,
    FeishuBackendRequiredError,
    InitializableStorageProtocol,
    PortfolioStorageProtocol,
    StorageBackendName,
    StorageBackendNotImplementedError,
    StorageError,
    UnsupportedStorageOperationError,
    iter_account_values,
    validate_account_sources_discovery,
)

__all__ = [
    "AccountSourcesDiscovery",
    "CacheWarmingStorageProtocol",
    "FeishuBackendRequiredError",
    "InitializableStorageProtocol",
    "PortfolioStorageProtocol",
    "SUPPORTED_STORAGE_BACKENDS",
    "StorageBackendName",
    "StorageBackendNotImplementedError",
    "StorageError",
    "UnsupportedStorageOperationError",
    "create_storage",
    "get_storage_backend",
    "iter_account_values",
    "require_feishu_backend",
    "validate_account_sources_discovery",
]
