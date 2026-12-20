from __future__ import annotations

import json
from typing import Any

from app.config import Settings
from app.materials.data_plane.parsing.integrity import ParseValidationError
from app.persistence.object_storage import ObjectIntegrityError, ObjectLocation, StorageRegistry
from app.v2_repository import RelayV2Repository


class MaterialSlicer:
    """Stateless slice reader enforcing fail-closed byte ceilings unless truncate=True."""

    def __init__(self, repo: RelayV2Repository, storage: StorageRegistry, settings: Settings) -> None:
        self.repo = repo
        self.storage = storage
        self.settings = settings

    async def slice(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        material_id: str,
        unit_ids: list[str] | None = None,
        section_ids: list[str] | None = None,
        source_refs: list[str] | None = None,
        start_unit_index: int | None = None,
        end_unit_index: int | None = None,
        max_bytes: int | None = None,
        truncate: bool = False,
    ) -> dict[str, Any]:
        row = await self.repo.get_material(
            material_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if not row:
            raise ParseValidationError("SLICE_MATERIAL_NOT_FOUND", f"Material {material_id} not found", status_code=404)
        if row.get("parse_status") != "ready" or not row.get("ir_sequence_object_id"):
            raise ParseValidationError("SLICE_MATERIAL_NOT_PARSED", f"Material {material_id} is not ready for slicing", status_code=409)

        hard_cap = int(self.settings.material_slice_hard_max_bytes)
        default_cap = int(self.settings.material_slice_default_max_bytes)
        budget = hard_cap if max_bytes and max_bytes > hard_cap else int(max_bytes or default_cap)
        if max_bytes is not None and max_bytes > hard_cap and not truncate:
            raise ParseValidationError(
                "SLICE_PAYLOAD_TOO_LARGE",
                f"Requested max_bytes ({max_bytes}) exceeds hard slice limit ({hard_cap})",
                status_code=413,
            )

        obj = await self.repo.get_object(
            str(row["ir_sequence_object_id"]),
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if not obj:
            raise ParseValidationError("IR_SEQUENCE_OBJECT_MISSING", "IR sequence object not found", status_code=404)
        loc = ObjectLocation(storage_id=obj["storage_id"], bucket=obj["bucket"], key=obj["object_key"])
        try:
            raw = await self.storage.get(loc.storage_id).read_verified_bytes(
                loc,
                expected_sha256=str(obj.get("sha256") or ""),
            )
        except ObjectIntegrityError as exc:
            raise ParseValidationError(
                "MATERIAL_INTEGRITY_MISMATCH",
                str(exc),
                status_code=500,
            ) from exc

        uid_set = set(unit_ids or ())
        sec_set = set(section_ids or ())
        ref_set = set(source_refs or ())
        has_selector = bool(uid_set or sec_set or ref_set or start_unit_index is not None or end_unit_index is not None)

        selected: list[dict[str, Any]] = []
        used_bytes = 0
        was_truncated = False

        for line in raw.decode("utf-8").splitlines():
            if not line.strip():
                continue
            unit = json.loads(line)
            if has_selector:
                matched = False
                if uid_set and unit.get("unit_id") in uid_set:
                    matched = True
                if sec_set and unit.get("section_id") in sec_set:
                    matched = True
                if ref_set and unit.get("source_ref") in ref_set:
                    matched = True
                if start_unit_index is not None or end_unit_index is not None:
                    idx = int(unit.get("unit_index") or 0)
                    s_ok = start_unit_index is None or idx >= int(start_unit_index)
                    e_ok = end_unit_index is None or idx <= int(end_unit_index)
                    if s_ok and e_ok:
                        matched = True
                if not matched:
                    continue

            unit_bytes = len(line.encode("utf-8"))
            if used_bytes + unit_bytes > budget:
                if not truncate:
                    raise ParseValidationError(
                        "SLICE_PAYLOAD_TOO_LARGE",
                        f"Requested slice exceeds budget ({budget} bytes); narrow selector or set truncate=true",
                        status_code=413,
                    )
                was_truncated = True
                break
            selected.append(unit)
            used_bytes += unit_bytes

        return {
            "schema_version": "relay-slice-result/1",
            "material_id": material_id,
            "unit_count": len(selected),
            "total_bytes": used_bytes,
            "truncated": was_truncated,
            "units": selected,
        }
