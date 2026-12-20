from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import re
from typing import Any, Iterator

from app.config import Settings
from app.persistence.object_storage import ObjectLocation, StorageRegistry
from app.v2_repository import RelayV2Repository


_FILE_CHUNK_SUFFIX_RE = re.compile(
    r"(?:\.projection-\d+\.txt|\.IMG\d+(?:\.context\.txt|\.[A-Za-z0-9]{2,5})?|\.chunk-\d+\.txt)$",
    re.IGNORECASE,
)


@dataclass
class MaterialPrefetchCache:
    """Request-scoped cache for object metadata, material rows, and verified Storage bytes."""

    materials_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    fallbacks_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    objects_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    bytes_by_object_id: dict[str, bytes] = field(default_factory=dict)
    verified_object_ids: set[str] = field(default_factory=set)
    remaining_reads_by_object_id: dict[str, int] | None = None
    sealed_for_dispatch: bool = False

    def arm_single_dispatch_budget(self, object_read_counts: dict[str, int]) -> None:
        """Enable post-seal per-object eviction once expected reads finish."""
        self.sealed_for_dispatch = True
        self.remaining_reads_by_object_id = {
            oid: count
            for oid, count in object_read_counts.items()
            if oid in self.bytes_by_object_id and count > 0
        }

    def clear_bytes(self) -> None:
        """Release prefetched raw object bytes while retaining row metadata."""
        self.bytes_by_object_id.clear()
        self.verified_object_ids.clear()
        self.remaining_reads_by_object_id = None
        self.sealed_for_dispatch = False

    def evict_prefixed_uncounted(self, prefix: str, keep_object_ids: set[str]) -> None:
        """Immediately release cached buffers matching ``prefix`` that will not be read again."""
        for oid in list(self.bytes_by_object_id.keys()):
            if oid.startswith(prefix) and oid not in keep_object_ids:
                self.bytes_by_object_id.pop(oid, None)
                self.verified_object_ids.discard(oid)


_ACTIVE_IO_CACHE: ContextVar[MaterialPrefetchCache | None] = ContextVar(
    "relay_material_io_cache", default=None
)


def current_material_io_cache() -> MaterialPrefetchCache | None:
    return _ACTIVE_IO_CACHE.get()


def read_prefetched_text_slice(
    object_id: str,
    text_slice: tuple[int, int] | list[int],
    expected_sha256: str,
) -> str:
    """Read and verify a sealed composite text slice purely from prefetched memory.

    Never touches object storage. Once ``arm_single_dispatch_budget`` has armed
    ``remaining_reads_by_object_id``, decrements the slot counter and evicts the
    buffer immediately when the final expected read completes.
    """
    from app.protocol_adapters.base import ProviderRequestError

    cache = _ACTIVE_IO_CACHE.get()
    if cache is None or object_id not in cache.bytes_by_object_id:
        raise ProviderRequestError(
            "POST_SEAL_STORAGE_READ_FORBIDDEN",
            f"Composite text buffer {object_id} missing from sealed prefetch cache",
        )
    buf = cache.bytes_by_object_id[object_id]
    try:
        start, end = int(text_slice[0]), int(text_slice[1])
    except (TypeError, ValueError, IndexError) as exc:
        raise ProviderRequestError(
            "MATERIAL_INTEGRITY_MISMATCH",
            f"Invalid composite text slice bounds for {object_id}",
        ) from exc
    if start < 0 or end < start or end > len(buf):
        raise ProviderRequestError(
            "MATERIAL_INTEGRITY_MISMATCH",
            f"Composite text slice out of bounds for {object_id}[{start}:{end}]",
        )
    chunk = buf[start:end]
    actual_sha = hashlib.sha256(chunk).hexdigest()
    if not expected_sha256 or actual_sha != str(expected_sha256):
        raise ProviderRequestError(
            "MATERIAL_INTEGRITY_MISMATCH",
            f"Sealed composite text slice sha256 mismatch for {object_id}[{start}:{end}]",
        )
    if cache.remaining_reads_by_object_id is not None and object_id in cache.remaining_reads_by_object_id:
        left = cache.remaining_reads_by_object_id[object_id] - 1
        if left <= 0:
            cache.remaining_reads_by_object_id.pop(object_id, None)
            cache.verified_object_ids.discard(object_id)
            cache.bytes_by_object_id.pop(object_id, None)
        else:
            cache.remaining_reads_by_object_id[object_id] = left
    return bytes(chunk).decode("utf-8")


def resolve_sealed_text_slot(slot: dict[str, Any]) -> str:
    """Resolve a ``kind='text'`` slot from ``sealed_ordered_parts`` without storage I/O."""
    text_oid = slot.get("text_object_id")
    if text_oid:
        return read_prefetched_text_slice(
            str(text_oid),
            slot.get("text_slice") or (0, 0),
            str(slot.get("text_sha256") or ""),
        )
    return str(slot.get("text") or "")


def arm_current_prefetched_read_budget(object_read_counts: dict[str, int]) -> None:
    """Arm single-dispatch byte eviction on the active task's material cache."""
    cache = _ACTIVE_IO_CACHE.get()
    if cache is not None:
        cache.arm_single_dispatch_budget(object_read_counts)


def clear_current_prefetched_bytes() -> None:
    """Release cached raw bytes in the active material IO scope."""
    cache = _ACTIVE_IO_CACHE.get()
    if cache is not None:
        cache.clear_bytes()


@contextmanager
def material_io_scope() -> Iterator[MaterialPrefetchCache]:
    """Bind a request-local material prefetch cache across all resolvers in this task."""
    cache = MaterialPrefetchCache()
    token = _ACTIVE_IO_CACHE.set(cache)
    try:
        yield cache
    finally:
        _ACTIVE_IO_CACHE.reset(token)


def derive_file_ownership_key(material_or_binding: dict[str, Any]) -> str:
    """Group slices belonging to the same logical document by parent identity or filename stem."""
    parent_id = material_or_binding.get("parent_material_id")
    if parent_id:
        return f"parent:{parent_id}"
    meta = material_or_binding.get("metadata")
    if isinstance(meta, dict):
        for key in ("parent_material_id", "source_material_id", "document_id"):
            if meta.get(key):
                return f"doc:{meta[key]}"
    filename = str(material_or_binding.get("filename") or "").strip()
    if filename:
        stem = _FILE_CHUNK_SUFFIX_RE.sub("", filename)
        return f"file:{stem}"
    return f"self:{material_or_binding.get('material_id') or material_or_binding.get('id') or 'unknown'}"


def pack_object_fetch_bins(
    items: list[tuple[str, dict[str, Any]]],
    *,
    target_bytes: int = 4 * 1024 * 1024,
    max_items: int = 24,
) -> list[list[dict[str, Any]]]:
    """Pack Storage object reads into bins keeping same-file slices together and coalescing small files."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for owner_key, obj_row in items:
        grouped.setdefault(owner_key, []).append(obj_row)

    bins: list[list[dict[str, Any]]] = []
    current_bin: list[dict[str, Any]] = []
    current_bytes = 0

    for group_rows in grouped.values():
        group_bytes = sum(max(0, int(r.get("size_bytes") or 0)) for r in group_rows)
        if group_bytes <= target_bytes and len(group_rows) <= max_items:
            if current_bin and (
                current_bytes + group_bytes > target_bytes
                or len(current_bin) + len(group_rows) > max_items
            ):
                bins.append(current_bin)
                current_bin, current_bytes = [], 0
            current_bin.extend(group_rows)
            current_bytes += group_bytes
            continue

        if current_bin:
            bins.append(current_bin)
            current_bin, current_bytes = [], 0
        for row in group_rows:
            row_size = max(0, int(row.get("size_bytes") or 0))
            if current_bin and (
                current_bytes + row_size > target_bytes or len(current_bin) >= max_items
            ):
                bins.append(current_bin)
                current_bin, current_bytes = [], 0
            current_bin.append(row)
            current_bytes += row_size

    if current_bin:
        bins.append(current_bin)
    return bins


@dataclass
class ResolvedMaterial:
    material: dict[str, Any]
    object: dict[str, Any] | None
    data: bytes | None = None


class MaterialResolver:
    def __init__(
        self,
        repo: RelayV2Repository,
        storage: StorageRegistry,
        settings: Settings,
    ) -> None:
        self.repo = repo
        self.storage = storage
        self.settings = settings

    async def get_object_cached(
        self,
        object_id: str,
        *,
        tenant_id: str | None = None,
        conversation_hash: str | None = None,
    ) -> dict[str, Any] | None:
        cache = _ACTIVE_IO_CACHE.get()
        oid = str(object_id)
        if cache is not None and oid in cache.objects_by_id:
            obj = cache.objects_by_id[oid]
            if tenant_id and obj.get("tenant_id") and str(obj["tenant_id"]) != tenant_id:
                return None
            if conversation_hash and obj.get("conversation_hash") and str(obj["conversation_hash"]) != conversation_hash:
                return None
            return obj
        if cache is not None and cache.sealed_for_dispatch:
            return None
        obj = await self.repo.get_object(
            oid,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if cache is not None and obj is not None:
            cache.objects_by_id[oid] = obj
        return obj

    async def prefetch_for_dispatch(self, state: Any) -> None:
        """Prefetch object metadata and bin-packed Storage bytes before AtomicDispatchSeal."""
        cache = _ACTIVE_IO_CACHE.get()
        expanded = getattr(state, "expanded_bind_material_ids", None)
        raw_ids = expanded if expanded is not None else getattr(state, "material_ids", None)
        material_ids = [str(mid) for mid in (raw_ids or ()) if str(mid)]
        if cache is None or not material_ids:
            return
        from app.protocol_adapters.base import ProviderRequestError

        tenant_id = str(state.request_row["tenant_id"])
        conversation_hash = str(state.request_row["conversation_hash"])
        snapshot = getattr(state, "snapshot", None) or {}
        schema_version = str(snapshot.get("schema_version") or "")
        is_frozen_v24 = schema_version in {"relay-request/2.4", "relay-request/2.5"}
        legacy_responses_non_wire = (
            str(snapshot.get("protocol") or "").strip().lower() == "responses"
            and snapshot.get("placement_contract_version") is None
        )
        bindings = getattr(state, "material_bindings", None) or ()
        by_id = {str(b.get("material_id")): b for b in bindings if b.get("material_id")}

        # Ensure metadata exists for any materials skipped by MaterialBinder (e.g. legacy retry snapshots)
        missing_mat_ids = [
            mid for mid in dict.fromkeys(material_ids)
            if (not is_frozen_v24 or not by_id.get(mid)) and mid not in cache.materials_by_id
        ]
        if missing_mat_ids:
            mat_coro = (
                self.repo.get_materials_map(
                    missing_mat_ids, tenant_id=tenant_id, conversation_hash=conversation_hash
                )
                if hasattr(self.repo, "get_materials_map")
                else asyncio.gather(
                    *(
                        self.repo.get_material(mid, tenant_id=tenant_id, conversation_hash=conversation_hash)
                        for mid in missing_mat_ids
                    )
                )
            )
            fb_coro = (
                self.repo.get_material_fallbacks_map(missing_mat_ids)
                if hasattr(self.repo, "get_material_fallbacks_map")
                else asyncio.gather(*(self.repo.get_material_fallback(mid) for mid in missing_mat_ids))
            )
            raw_mats, raw_fbs = await asyncio.gather(mat_coro, fb_coro)
            mats = raw_mats if isinstance(raw_mats, dict) else {m: r for m, r in zip(missing_mat_ids, raw_mats) if r}
            fbs = raw_fbs if isinstance(raw_fbs, dict) else {m: r for m, r in zip(missing_mat_ids, raw_fbs) if r}
            cache.materials_by_id.update(mats)
            cache.fallbacks_by_id.update(fbs)

        meta_object_ids: list[str] = []
        byte_targets: list[tuple[str, str, str | None]] = []
        inline_binding_bytes = 0

        for mid in material_ids:
            binding = by_id.get(mid) or {}
            mat_row = cache.materials_by_id.get(mid)
            owner_source = {**binding, **(mat_row or {})}
            owner_key = derive_file_ownership_key(owner_source)
            rep = str(binding.get("representation") or binding.get("binding_kind") or "")
            purpose = str(binding.get("purpose") or "")

            if rep == "gemini_inline_data" or binding.get("inline_data") is not None:
                b64_payload = binding.get("inline_data")
                meta = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
                if isinstance(b64_payload, str) and b64_payload:
                    inline_binding_bytes += (len(b64_payload) * 3) // 4
                elif meta.get("size_bytes") is not None:
                    inline_binding_bytes += max(0, int(meta["size_bytes"]))
                continue
            if rep in {"gemini_files", "gemini_external_url", "gemini_file_uri"}:
                continue
            if rep == "responses_external_url" and str(binding.get("external_uri") or "").startswith(("http://", "https://")):
                if binding.get("object_id"):
                    meta_object_ids.append(str(binding["object_id"]))
                continue
            if str(binding.get("external_uri") or "").startswith("ms://"):
                continue
            if binding.get("projection_object_id"):
                proj_oid = str(binding["projection_object_id"])
                meta_object_ids.append(proj_oid)
                if binding.get("object_id"):
                    meta_object_ids.append(str(binding["object_id"]))
                byte_targets.append((owner_key, proj_oid, binding.get("projection_sha256")))
                continue
            if purpose == "file-extract":
                meta = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
                ext_oid = meta.get("extraction_object_id")
                if ext_oid:
                    soid = str(ext_oid)
                    meta_object_ids.append(soid)
                    byte_targets.append((owner_key, soid, meta.get("extraction_sha256")))
                continue

            oid = (
                binding.get("object_id")
                or (mat_row or {}).get("object_id")
                or (cache.fallbacks_by_id.get(mid) or {}).get("object_id")
            )
            if oid:
                soid = str(oid)
                meta_object_ids.append(soid)
                mime = str((mat_row or binding).get("content_type") or "").split(";", 1)[0].strip().lower()
                if legacy_responses_non_wire and not (
                    mime.startswith("text/") or mime in {"application/json", "application/xml", "text/markdown"}
                ):
                    continue
                expected_sha = binding.get("content_sha256") or (mat_row or {}).get("sha256")
                byte_targets.append((owner_key, soid, expected_sha))

        missing_meta_oids = [
            oid for oid in dict.fromkeys(meta_object_ids) if oid and oid not in cache.objects_by_id
        ]
        if missing_meta_oids:
            if hasattr(self.repo, "get_objects_map"):
                fetched_objs = await self.repo.get_objects_map(
                    missing_meta_oids, tenant_id=tenant_id, conversation_hash=conversation_hash
                )
            else:
                rows = await asyncio.gather(
                    *(
                        self.repo.get_object(oid, tenant_id=tenant_id, conversation_hash=conversation_hash)
                        for oid in missing_meta_oids
                    )
                )
                fetched_objs = {oid: obj for oid, obj in zip(missing_meta_oids, rows) if obj}
            cache.objects_by_id.update(fetched_objs)

        dedup_byte_items: list[tuple[str, dict[str, Any], str | None]] = []
        seen_oids: set[str] = set()
        for owner_key, oid, expected_sha in byte_targets:
            if oid in seen_oids or oid in cache.bytes_by_object_id:
                continue
            obj = cache.objects_by_id.get(oid)
            if obj is None:
                raise ProviderRequestError(
                    "MATERIAL_OBJECT_MISSING",
                    f"Required material object metadata missing during pre-dispatch prefetch: {oid}",
                )
            seen_oids.add(oid)
            dedup_byte_items.append((owner_key, obj, expected_sha))

        is_composite = (
            getattr(state, "sealed_ordered_parts", None) is not None
            or getattr(state, "composite_expansion", None) is not None
        )
        composite_text_bytes = 0
        seen_text_oids: set[str] = set()
        for slot in (getattr(state, "sealed_ordered_parts", None) or ()):
            if isinstance(slot, dict) and slot.get("kind") == "text":
                toid = str(slot.get("text_object_id") or "")
                if toid and toid not in seen_text_oids:
                    seen_text_oids.add(toid)
                    buf = cache.bytes_by_object_id.get(toid)
                    composite_text_bytes += len(buf) if buf is not None else max(0, int(slot.get("text_byte_len") or 0))
                elif not toid and slot.get("text"):
                    composite_text_bytes += len(str(slot["text"]).encode("utf-8"))
        if composite_text_bytes == 0 and isinstance(getattr(state, "composite_expansion", None), dict):
            composite_text_bytes = max(0, int(state.composite_expansion.get("composite_text_bytes") or 0))

        max_total = int(
            getattr(self.settings, "material_prefetch_max_total_bytes", 64 * 1024 * 1024)
            or 64 * 1024 * 1024
        )
        inline_budget = int(
            getattr(self.settings, "material_inline_prefetch_budget_bytes", 64 * 1024 * 1024)
            or 64 * 1024 * 1024
        )
        total_bytes = sum(max(0, int(obj.get("size_bytes") or 0)) for _, obj, _ in dedup_byte_items)
        effective_composite_bytes = total_bytes + inline_binding_bytes + composite_text_bytes
        if is_composite and effective_composite_bytes > inline_budget:
            raise ProviderRequestError(
                "MATERIAL_INLINE_PREFETCH_BUDGET_EXCEEDED",
                (
                    f"Composite inline prefetch bytes ({effective_composite_bytes}: "
                    f"text={composite_text_bytes}, inline_bindings={inline_binding_bytes}, fetch={total_bytes}) "
                    f"exceed safety budget ({inline_budget})"
                ),
            )
        if not dedup_byte_items:
            return

        for _, obj, expected_sha in dedup_byte_items:
            if expected_sha and obj.get("sha256") != expected_sha:
                raise ProviderRequestError(
                    "MATERIAL_INTEGRITY_MISMATCH",
                    f"Frozen object identity mismatch during pre-dispatch check: {obj.get('id')}",
                )

        if total_bytes > max_total:
            return

        bin_target_bytes = int(
            getattr(self.settings, "material_prefetch_bin_target_bytes", 4 * 1024 * 1024)
            or 4 * 1024 * 1024
        )
        bin_max_items = int(getattr(self.settings, "material_prefetch_bin_max_items", 24) or 24)
        concurrency = max(1, int(getattr(self.settings, "material_prefetch_concurrency", 8) or 8))

        bins = pack_object_fetch_bins(
            [(owner_key, obj) for owner_key, obj, _ in dedup_byte_items],
            target_bytes=bin_target_bytes,
            max_items=bin_max_items,
        )
        expected_sha_by_oid = {str(obj["id"]): exp for _, obj, exp in dedup_byte_items}
        sem = asyncio.Semaphore(concurrency)

        async def _fetch_one(obj_row: dict[str, Any]) -> None:
            async with sem:
                oid = str(obj_row["id"])
                location = ObjectLocation(
                    storage_id=obj_row["storage_id"],
                    bucket=obj_row["bucket"],
                    key=obj_row["object_key"],
                )
                data = await self.storage.get(location.storage_id).get_bytes(location)
                actual_sha = hashlib.sha256(data).hexdigest()
                obj_sha = obj_row.get("sha256")
                exp_sha = expected_sha_by_oid.get(oid)
                if (obj_sha and actual_sha != obj_sha) or (exp_sha and actual_sha != exp_sha):
                    raise ProviderRequestError(
                        "MATERIAL_INTEGRITY_MISMATCH",
                        f"Material object bytes failed integrity verification: {oid}",
                    )
                cache.bytes_by_object_id[oid] = data
                cache.verified_object_ids.add(oid)

        for bin_rows in bins:
            await asyncio.gather(*(_fetch_one(obj_row) for obj_row in bin_rows))

    async def resolve(
        self,
        material_id: str,
        *,
        tenant_id: str,
        conversation_hash: str,
        with_bytes: bool = False,
    ) -> ResolvedMaterial:
        cache = _ACTIVE_IO_CACHE.get()
        mid = str(material_id)
        material = cache.materials_by_id.get(mid) if cache is not None else None
        if material is None:
            material = await self.repo.get_material(
                mid,
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
            )
            if cache is not None and material is not None:
                cache.materials_by_id[mid] = material
        if not material or material.get("status") in {"failed", "deleted", "reupload_required"}:
            raise LookupError(f"material is not usable: {material_id}")
        obj = None
        object_id = material.get("object_id")
        if object_id:
            obj = await self.get_object_cached(
                str(object_id),
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
            )
        if obj is None:
            fallback = cache.fallbacks_by_id.get(mid) if cache is not None else None
            if fallback is None:
                fallback = await self.repo.get_material_fallback(mid)
                if cache is not None and fallback is not None:
                    cache.fallbacks_by_id[mid] = fallback
            if fallback and fallback.get("object_id"):
                obj = await self.get_object_cached(
                    str(fallback["object_id"]),
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                )
        data = None
        if with_bytes:
            if obj is None:
                raise LookupError(f"material has no Relay fallback bytes: {material_id}")
            data = await self.read_object(obj)
        return ResolvedMaterial(material, obj, data)

    async def resolve_frozen(self, binding, *, tenant_id, conversation_hash, with_bytes=False):
        from app.protocol_adapters.base import ProviderRequestError
        if not binding.get("object_id") or not binding.get("content_sha256"):
            raise ProviderRequestError("MATERIAL_BINDING_INVALID", "Frozen fallback object identity is missing")
        obj = await self.get_object_cached(
            str(binding["object_id"]),
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if not obj or obj.get("sha256") != binding["content_sha256"]:
            raise ProviderRequestError("MATERIAL_INTEGRITY_MISMATCH", "Frozen fallback object identity changed")
        cache = _ACTIVE_IO_CACHE.get()
        oid = str(obj.get("id") or "")
        already_verified = (
            cache is not None
            and bool(oid)
            and oid in cache.verified_object_ids
            and oid in cache.bytes_by_object_id
        )
        data = await self.read_object(obj) if with_bytes else None
        if data is not None and not already_verified and hashlib.sha256(data).hexdigest() != binding["content_sha256"]:
            raise ProviderRequestError("MATERIAL_INTEGRITY_MISMATCH", "Frozen fallback bytes changed")
        return ResolvedMaterial({"id": binding.get("material_id"), "content_type": binding.get("content_type"),
            "filename": binding.get("filename"), "sha256": binding["content_sha256"]}, obj, data)

    async def read_object(self, obj: dict[str, Any]) -> bytes:
        cache = _ACTIVE_IO_CACHE.get()
        oid = str(obj.get("id") or "")
        if cache is not None and oid and oid in cache.bytes_by_object_id:
            if cache.remaining_reads_by_object_id is not None and oid in cache.remaining_reads_by_object_id:
                remaining = cache.remaining_reads_by_object_id[oid] - 1
                if remaining <= 0:
                    cache.remaining_reads_by_object_id.pop(oid, None)
                    cache.verified_object_ids.discard(oid)
                    return cache.bytes_by_object_id.pop(oid)
                cache.remaining_reads_by_object_id[oid] = remaining
            return cache.bytes_by_object_id[oid]
        if cache is not None and cache.sealed_for_dispatch:
            from app.protocol_adapters.base import ProviderRequestError

            raise ProviderRequestError(
                "POST_SEAL_STORAGE_READ_FORBIDDEN",
                f"Post-seal object storage read forbidden for uncached object {oid}",
            )
        location = ObjectLocation(
            storage_id=obj["storage_id"],
            bucket=obj["bucket"],
            key=obj["object_key"],
        )
        return await self.storage.get(location.storage_id).get_bytes(location)

    async def read_object_id(self, object_id: str) -> bytes:
        obj = await self.get_object_cached(object_id)
        if not obj:
            raise LookupError(f"Object not found: {object_id}")
        return await self.read_object(obj)

    async def read_bound_text(self, binding: dict[str, Any], *, tenant_id: str,
                              conversation_hash: str) -> bytes | None:
        object_id = binding.get("projection_object_id")
        if not object_id:
            return None
        from app.protocol_adapters.base import ProviderRequestError
        obj = await self.get_object_cached(
            str(object_id),
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if not obj or obj.get("sha256") != binding.get("projection_sha256"):
            raise ProviderRequestError("MATERIAL_INTEGRITY_MISMATCH", "Frozen document projection identity changed")
        cache = _ACTIVE_IO_CACHE.get()
        oid = str(obj.get("id") or object_id)
        already_verified = (
            cache is not None
            and oid in cache.verified_object_ids
            and oid in cache.bytes_by_object_id
        )
        data = await self.read_object(obj)
        if not already_verified and hashlib.sha256(data).hexdigest() != binding["projection_sha256"]:
            raise ProviderRequestError("MATERIAL_INTEGRITY_MISMATCH", "Frozen document projection bytes changed")
        return data

    async def sign_object(self, obj: dict[str, Any], *, expires_in: int = 3600) -> str:
        location = ObjectLocation(
            storage_id=obj["storage_id"],
            bucket=obj["bucket"],
            key=obj["object_key"],
        )
        return await self.storage.get(location.storage_id).sign_read_url(
            location, expires_in=expires_in
        )
