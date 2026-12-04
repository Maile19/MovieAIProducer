import hashlib
import os
from pathlib import Path
from backend.app.domain.common.storage_repository import AssetStorageRepository

class LocalFileSystemStorageAdapter(AssetStorageRepository):
    def __init__(self, base_path: str | Path):
        self.base_path = Path(base_path)
        self.base_path.mkdir(parents=True, exist_ok=True)

    def _get_path(self, key: str) -> Path:
        return self.base_path / key

    async def store(self, key: str, data: bytes) -> str:
        path = self._get_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)

    async def retrieve(self, key: str) -> bytes:
        return self._get_path(key).read_bytes()

    async def delete(self, key: str) -> None:
        path = self._get_path(key)
        if path.exists():
            path.unlink()

    async def exists(self, key: str) -> bool:
        return self._get_path(key).exists()

    async def get_checksum(self, key: str) -> str:
        data = await self.retrieve(key)
        return hashlib.sha256(data).hexdigest()
