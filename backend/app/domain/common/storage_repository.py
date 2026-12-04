from typing import Protocol, runtime_checkable
from pathlib import Path

@runtime_checkable
class AssetStorageRepository(Protocol):
    """Domain port for asset storage operations."""

    async def store(self, key: str, data: bytes) -> str:
        """Store data and return its path/identifier."""
        ...

    async def retrieve(self, key: str) -> bytes:
        """Retrieve binary data by key."""
        ...

    async def delete(self, key: str) -> None:
        """Remove asset by key."""
        ...

    async def exists(self, key: str) -> bool:
        """Check existence."""
        ...

    async def get_checksum(self, key: str) -> str:
        """Retrieve SHA-256 checksum."""
        ...
