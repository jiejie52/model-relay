from __future__ import annotations

import hashlib
from typing import Any, AsyncIterator

from app.persistence.object_storage import ObjectIntegrityError, ObjectLocation
from app.config import Settings
from app.supabase import SupabaseBackend


class SupabaseObjectStorage:
    storage_id = "supabase_shared"

    def __init__(self, backend: SupabaseBackend, settings: Settings) -> None:
        self.backend = backend
        self.settings = settings
        self.storage_id = settings.default_storage_id

    async def put_bytes(self, key: str, data: bytes, *, content_type: str) -> ObjectLocation:
        await self.backend.storage_put(key, data, content_type=content_type)
        return ObjectLocation(self.storage_id, self.settings.supabase_bucket, key)

    async def put_stream(
        self, key: str, chunks: AsyncIterator[bytes], *, content_type: str
    ) -> ObjectLocation:
        # Supabase REST upload is currently buffered by this backend.  The
        # interface is streaming-shaped so R2/OSS implementations can use native
        # multipart streaming without changing Relay core call sites.
        data = bytearray()
        async for chunk in chunks:
            data.extend(chunk)
        return await self.put_bytes(key, bytes(data), content_type=content_type)

    async def get_bytes(self, location: ObjectLocation) -> bytes:
        self._check(location)
        return await self.backend.storage_get(location.key)

    async def read_verified_bytes(self, location: ObjectLocation, expected_sha256: str) -> bytes:
        data = await self.get_bytes(location)
        actual = hashlib.sha256(data).hexdigest()
        expected = str(expected_sha256 or "").strip().lower()
        if not expected or actual != expected:
            raise ObjectIntegrityError(
                f"MATERIAL_INTEGRITY_MISMATCH: key={location.key} expected={expected[:16]} actual={actual[:16]}"
            )
        return data

    async def get_stream(self, location: ObjectLocation) -> AsyncIterator[bytes]:
        yield await self.get_bytes(location)

    async def head(self, location: ObjectLocation) -> dict[str, Any]:
        self._check(location)
        return await self.backend.storage_head(location.key)

    async def sign_read_url(self, location: ObjectLocation, *, expires_in: int) -> str:
        self._check(location)
        return await self.backend.storage_sign_read_url(location.key, expires_in=expires_in)

    async def delete(self, location: ObjectLocation) -> None:
        self._check(location)
        await self.backend.storage_delete(location.key)

    def _check(self, location: ObjectLocation) -> None:
        if location.storage_id != self.storage_id:
            raise ValueError(
                f"Storage mismatch: object={location.storage_id}, backend={self.storage_id}"
            )
