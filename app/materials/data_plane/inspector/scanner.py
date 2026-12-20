from __future__ import annotations

import json
from typing import Any

from app.config import Settings
from app.materials.data_plane.parsing.integrity import ParseValidationError
from app.persistence.object_storage import ObjectIntegrityError, ObjectLocation, StorageRegistry
from app.v2_repository import RelayV2Repository


class MaterialScanner:
    """Stateless regex search over parsed source IR sequences with ReDoS timeout protection."""

    def __init__(self, repo: RelayV2Repository, storage: StorageRegistry, settings: Settings) -> None:
        self.repo = repo
        self.storage = storage
        self.settings = settings

    async def scan(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        material_ids: list[str],
        patterns: list[str],
        case_sensitive: bool = False,
        max_matches: int = 100,
        context_chars: int = 80,
    ) -> dict[str, Any]:
        try:
            import regex as re_mod
        except ImportError as exc:
            raise ParseValidationError("REGEX_ENGINE_UNAVAILABLE", "regex library is required for safe scanning", status_code=500) from exc

        if not material_ids or len(material_ids) > self.settings.material_max_recipe_sources:
            raise ParseValidationError("SCAN_INVALID_MATERIAL_LIST", "material_ids count out of allowed range", status_code=422)
        if not patterns or len(patterns) > 16:
            raise ParseValidationError("SCAN_INVALID_PATTERNS", "patterns must contain 1 to 16 entries", status_code=422)

        max_pat_len = int(self.settings.material_scan_max_pattern_chars)
        flags = 0 if case_sensitive else re_mod.IGNORECASE
        compiled: list[tuple[str, Any]] = []
        for pat in patterns:
            s_pat = str(pat or "")
            if not s_pat or len(s_pat) > max_pat_len:
                raise ParseValidationError("INVALID_SCAN_PATTERN", f"Pattern length must be 1..{max_pat_len}", status_code=422)
            try:
                compiled.append((s_pat, re_mod.compile(s_pat, flags=flags)))
            except Exception as exc:
                raise ParseValidationError("INVALID_SCAN_PATTERN", "Invalid regular expression pattern", status_code=422) from exc

        max_m = max(1, min(int(max_matches or 100), 200))
        ctx_win = max(16, min(int(context_chars or 80), 240))
        unit_timeout = float(self.settings.material_scan_regex_timeout_seconds)

        mat_map = await self.repo.get_materials_map(
            material_ids,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        matches: list[dict[str, Any]] = []
        truncated = False
        scanned_units = 0

        for mid in material_ids:
            row = mat_map.get(mid)
            if not row:
                raise ParseValidationError("SCAN_MATERIAL_NOT_FOUND", f"Material {mid} not found", status_code=404)
            if row.get("parse_status") != "ready" or not row.get("ir_sequence_object_id"):
                raise ParseValidationError("SCAN_MATERIAL_NOT_PARSED", f"Material {mid} is not ready for IR scan", status_code=409)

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

            for line in raw.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                unit = json.loads(line)
                scanned_units += 1
                text = str(unit.get("text") or "")
                if not text:
                    continue
                for pat_idx, (pat_str, cregex) in enumerate(compiled):
                    try:
                        found_iter = cregex.finditer(text, timeout=unit_timeout)
                        for m in found_iter:
                            start = max(0, m.start() - ctx_win)
                            end = min(len(text), m.end() + ctx_win)
                            matches.append(
                                {
                                    "material_id": mid,
                                    "unit_id": unit.get("unit_id"),
                                    "unit_index": unit.get("unit_index"),
                                    "source_ref": unit.get("source_ref"),
                                    "section_id": unit.get("section_id"),
                                    "pattern_index": pat_idx,
                                    "snippet": text[start:end],
                                }
                            )
                            if len(matches) >= max_m:
                                truncated = True
                                break
                    except TimeoutError as exc:
                        raise ParseValidationError("SCAN_REGEX_TIMEOUT", "Scan regular expression exceeded per-unit CPU budget", status_code=408) from exc
                    if truncated:
                        break
                if truncated:
                    break
            if truncated:
                break

        return {
            "schema_version": "relay-scan-result/1",
            "scanned_units": scanned_units,
            "match_count": len(matches),
            "truncated": truncated,
            "matches": matches,
        }
