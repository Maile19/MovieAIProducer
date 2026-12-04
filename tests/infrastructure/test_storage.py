import pytest
import os
import shutil
from pathlib import Path
from backend.app.infrastructure.storage.local_storage import LocalFileSystemStorageAdapter

@pytest.mark.asyncio
async def test_local_storage_adapter():
    test_dir = Path("/tmp/storage_test")
    if test_dir.exists():
        shutil.rmtree(test_dir)
    
    adapter = LocalFileSystemStorageAdapter(test_dir)
    key = "test_asset.bin"
    content = b"hello world"
    
    # Test Store
    path = await adapter.store(key, content)
    assert os.path.exists(path)
    
    # Test Exists
    assert await adapter.exists(key)
    
    # Test Retrieve
    data = await adapter.retrieve(key)
    assert data == content
    
    # Test Checksum
    checksum = await adapter.get_checksum(key)
    assert len(checksum) == 64
    
    # Test Delete
    await adapter.delete(key)
    assert not await adapter.exists(key)
    
    if test_dir.exists():
        shutil.rmtree(test_dir)
