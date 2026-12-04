"""Infrastructure adapters for the asset storage port."""

from backend.app.infrastructure.storage.local_storage import LocalFileSystemStorageAdapter

__all__ = ["LocalFileSystemStorageAdapter"]