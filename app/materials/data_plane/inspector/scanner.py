from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

from app.config import Settings
from app.materials.data_plane.parsing.integrity import ParseValidationError
from app.persistence.object_storage import ObjectIntegrityError, ObjectLocation, StorageRegistry
from app.v2_repository import RelayV2Repository

_DANGEROUS_QUANTIFIER_RE = re.compile(r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)\s*(?:[+*]|\{\d+,)")
_DANGEROUS_ALT_QUANTIFIER_RE = re.compile(r"\((?:[^()\\]|\\.)*\|(?:[^()\\]|\\.)*\)\s*(?:[+*]|\{\d+,)")
_DANGEROUS_BACKREF_QUANTIFIER_RE = re.compile(r"\\[1-9]\s*(?:[+*]|\{\d+,)")


def _compile_rule(
    rule: dict[str, Any],
    *,
    max_pat_len: int,
    re_mod: Any,
) -> dict[str, Any]:
    rule_id = str(rule.get("rule_id") or "").strip()
    if not rule_id:
        raise ParseValidationError("INVALID_SCAN_RULE", "Each scan rule requires a non-empty rule_id", status_code=400)
    pattern = str(rule.get("pattern") or "")
    if not pattern or len(pattern) > max_pat_len:
        raise ParseValidationError("INVALID_SCAN_PATTERN", f"Pattern length must be 1..{max_pat_len}", status_code=400)
    mode = str(rule.get("mode") or "regex").strip().lower()
    if mode not in {"regex", "literal"}:
        raise ParseValidationError("INVALID_SCAN_RULE", f"Unsupported scan rule mode: {mode}", status_code=400)
    raw_flags = [str(f).strip().upper() for f in (rule.get("flags") or ()) if str(f).strip()]
    target_types = (
        {str(t).strip().lower() for t in rule["target_object_types"] if str(t).strip()}
        if rule.get("target_object_types")
        else None
    )
    max_hits = max(1, min(int(rule.get("max_hits_per_rule") or 20), 200))

    if mode == "literal":
        ic = "IGNORECASE" in raw_flags
        return {
            "rule_id": rule_id,
            "mode": "literal",
            "needle": pattern.lower() if ic else pattern,
            "needle_len": len(pattern),
            "ignore_case": ic,
            "target_object_types": target_types,
            "max_hits": max_hits,
            "hits": 0,
        }

    if (
        _DANGEROUS_QUANTIFIER_RE.search(pattern)
        or _DANGEROUS_ALT_QUANTIFIER_RE.search(pattern)
        or _DANGEROUS_BACKREF_QUANTIFIER_RE.search(pattern)
    ):
        raise ParseValidationError(
            "SCAN_PATTERN_UNSAFE",
            f"Rule {rule_id!r} contains a nested/alternation/backreference quantifier pattern rejected to prevent ReDoS",
            status_code=400,
        )
    flags = 0
    for fl in raw_flags:
        if fl == "IGNORECASE":
            flags |= re_mod.IGNORECASE
        elif fl == "MULTILINE":
            flags |= re_mod.MULTILINE
        else:
            raise ParseValidationError("INVALID_SCAN_RULE", f"Unsupported regex flag: {fl}", status_code=400)
    try:
        compiled = re_mod.compile(pattern, flags=flags)
    except Exception as exc:
        raise ParseValidationError("INVALID_SCAN_PATTERN", f"Invalid regular expression in rule {rule_id!r}", status_code=400) from exc

    return {
        "rule_id": rule_id,
        "mode": "regex",
        "compiled": compiled,
        "target_object_types": target_types,
        "max_hits": max_hits,
        "hits": 0,
    }


def _iter_literal_spans(text: str, needle: str, *, needle_len: int, ignore_case: bool) -> list[tuple[int, int]]:
    haystack = text.lower() if ignore_case else text
    spans: list[tuple[int, int]] = []
    start = 0
    while True:
        idx = haystack.find(needle, start)
        if idx == -1:
            break
        spans.append((idx, idx + needle_len))
        start = idx + max(1, needle_len)
    return spans


def _scan_units_sync(
    *,
    mid: str,
    units: list[dict[str, Any]],
    compiled_rules: list[dict[str, Any]],
    deadline: float,
    total_timeout: float,
    unit_timeout: float,
    ctx_win: int,
    max_m: int,
    current_match_count: int,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Run CPU-bound regex/literal matching in a worker thread with hard deadline checks."""
    local_matches: list[dict[str, Any]] = []
    scanned_units = 0
    truncated = False
    for unit in units:
        if time.monotonic() >= deadline:
            raise ParseValidationError("SCAN_TIMEOUT", f"Scan exceeded total budget ({total_timeout:.1f}s)", status_code=408)
        scanned_units += 1
        text = str(unit.get("text") or "")
        if not text:
            continue
        obj_type = str(unit.get("kind") or "text").lower()
        for rule_idx, rule in enumerate(compiled_rules):
            if rule["hits"] >= rule["max_hits"]:
                continue
            allowed_types = rule["target_object_types"]
            if allowed_types is not None and obj_type not in allowed_types:
                continue
            spans: list[tuple[int, int]] = []
            if rule["mode"] == "literal":
                spans = _iter_literal_spans(
                    text,
                    rule["needle"],
                    needle_len=rule["needle_len"],
                    ignore_case=rule["ignore_case"],
                )
            else:
                remaining_s = deadline - time.monotonic()
                if remaining_s <= 0:
                    raise ParseValidationError("SCAN_TIMEOUT", f"Scan exceeded total budget ({total_timeout:.1f}s)", status_code=408)
                try:
                    for m in rule["compiled"].finditer(text, timeout=min(unit_timeout, max(0.001, remaining_s))):
                        spans.append((m.start(), m.end()))
                        if (rule["hits"] + len(spans)) >= rule["max_hits"] or (current_match_count + len(local_matches) + len(spans)) >= max_m:
                            break
                except TimeoutError as exc:
                    raise ParseValidationError(
                        "SCAN_REGEX_TIMEOUT",
                        f"Rule {rule['rule_id']!r} exceeded per-unit CPU budget",
                        status_code=408,
                    ) from exc
            for s_idx, e_idx in spans:
                if rule["hits"] >= rule["max_hits"]:
                    break
                w_start = max(0, s_idx - ctx_win)
                w_end = min(len(text), e_idx + ctx_win)
                excerpt = text[w_start:w_end][:240]
                local_matches.append(
                    {
                        "material_id": mid,
                        "rule_id": rule["rule_id"],
                        "unit_id": unit.get("unit_id"),
                        "unit_index": unit.get("unit_index"),
                        "source_ref": unit.get("source_ref"),
                        "object_type": obj_type,
                        "section_id": unit.get("section_id"),
                        "pattern_index": rule_idx,
                        "char_span": [s_idx, e_idx],
                        "excerpt": excerpt,
                        "snippet": excerpt,
                    }
                )
                rule["hits"] += 1
                if (current_match_count + len(local_matches)) >= max_m:
                    truncated = True
                    break
            if truncated:
                break
        if truncated:
            break
    return local_matches, scanned_units, truncated


class MaterialScanner:
    """Stateless regex/literal search over parsed IR, materialized text, or composite sequences."""

    def __init__(self, repo: RelayV2Repository, storage: StorageRegistry, settings: Settings) -> None:
        self.repo = repo
        self.storage = storage
        self.settings = settings

    async def _load_scannable_units(
        self,
        row: dict[str, Any],
        *,
        tenant_id: str,
        conversation_hash: str,
    ) -> list[dict[str, Any]]:
        mid = str(row["id"])
        mat_kind = str(row.get("material_kind") or "atomic")

        async def _read_obj(oid: str) -> bytes:
            obj = await self.repo.get_object(oid, tenant_id=tenant_id, conversation_hash=conversation_hash)
            if not obj:
                raise ParseValidationError("IR_SEQUENCE_OBJECT_MISSING", f"Object {oid} not found for material {mid}", status_code=404)
            loc = ObjectLocation(storage_id=obj["storage_id"], bucket=obj["bucket"], key=obj["object_key"])
            try:
                return await self.storage.get(loc.storage_id).read_verified_bytes(loc, str(obj.get("sha256") or ""))
            except ObjectIntegrityError as exc:
                raise ParseValidationError("MATERIAL_INTEGRITY_MISMATCH", str(exc), status_code=500) from exc

        if row.get("parse_status") == "ready" and row.get("ir_sequence_object_id"):
            raw = await _read_obj(str(row["ir_sequence_object_id"]))
            units: list[dict[str, Any]] = []
            for line in raw.decode("utf-8").splitlines():
                if line.strip():
                    units.append(json.loads(line))
            return units

        if mat_kind == "materialized_text" and row.get("object_id"):
            raw = await _read_obj(str(row["object_id"]))
            text = raw.decode("utf-8", errors="replace")
            return [
                {
                    "unit_id": f"TXT{idx + 1:05d}",
                    "unit_index": idx,
                    "kind": "text",
                    "source_ref": f"{row.get('filename') or mid}#L{idx + 1}",
                    "section_id": None,
                    "text": line,
                }
                for idx, line in enumerate(text.splitlines())
                if line
            ]

        if mat_kind == "multimodal_sequence" and (row.get("composite_object_id") or row.get("object_id")):
            oid = str(row.get("composite_object_id") or row.get("object_id"))
            raw = await _read_obj(oid)
            payload = json.loads(raw.decode("utf-8"))
            units = []
            for idx, item in enumerate(payload.get("items") or ()):
                if isinstance(item, dict) and item.get("kind") == "text" and item.get("text"):
                    uids = item.get("unit_ids") or []
                    units.append(
                        {
                            "unit_id": str(uids[0]) if uids else f"PART{idx + 1:05d}",
                            "unit_index": idx,
                            "kind": "text",
                            "source_ref": str(item.get("source_material_id") or mid),
                            "section_id": None,
                            "text": str(item["text"]),
                        }
                    )
            return units

        raise ParseValidationError("SCAN_MATERIAL_NOT_PARSED", f"Material {mid} is not ready for IR scan", status_code=409)

    async def scan(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        material_ids: list[str],
        rules: list[dict[str, Any]] | None = None,
        patterns: list[str] | None = None,
        case_sensitive: bool = False,
        max_matches: int = 100,
        context_chars: int = 80,
        excerpt_radius: int | None = None,
    ) -> dict[str, Any]:
        started_mono = time.monotonic()
        try:
            import regex as re_mod
        except ImportError as exc:
            raise ParseValidationError("REGEX_ENGINE_UNAVAILABLE", "regex library is required for safe scanning", status_code=500) from exc

        if not material_ids or len(material_ids) > self.settings.material_max_recipe_sources:
            raise ParseValidationError("SCAN_INVALID_MATERIAL_LIST", "material_ids count out of allowed range", status_code=422)

        raw_rules: list[dict[str, Any]]
        if rules is not None:
            if not rules or len(rules) > 50:
                raise ParseValidationError("SCAN_INVALID_RULES", "rules must contain 1 to 50 entries", status_code=422)
            raw_rules = [dict(r) for r in rules]
        elif patterns is not None:
            if not patterns or len(patterns) > 16:
                raise ParseValidationError("SCAN_INVALID_PATTERNS", "patterns must contain 1 to 16 entries", status_code=422)
            legacy_flags = [] if case_sensitive else ["IGNORECASE"]
            raw_rules = [
                {
                    "rule_id": f"pat_{idx}",
                    "pattern": pat,
                    "mode": "regex",
                    "flags": legacy_flags,
                    "max_hits_per_rule": max_matches,
                }
                for idx, pat in enumerate(patterns)
            ]
        else:
            raise ParseValidationError("SCAN_INVALID_RULES", "Either rules or patterns is required", status_code=422)

        max_pat_len = int(self.settings.material_scan_max_pattern_chars)
        compiled_rules = [_compile_rule(r, max_pat_len=max_pat_len, re_mod=re_mod) for r in raw_rules]

        server_hit_cap = int(getattr(self.settings, "material_scan_max_hits", 500) or 500)
        max_m = max(1, min(int(max_matches or 100), server_hit_cap))
        ctx_win = (
            max(16, min(int(excerpt_radius), 120))
            if excerpt_radius is not None
            else max(16, min(int(context_chars or 80), 120))
        )
        unit_timeout = float(self.settings.material_scan_regex_timeout_seconds)
        total_timeout = float(getattr(self.settings, "material_scan_timeout_seconds", 10.0) or 10.0)
        deadline = started_mono + total_timeout

        mat_map = await self.repo.get_materials_map(
            material_ids,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        matches: list[dict[str, Any]] = []
        truncated = False
        scanned_units = 0

        from app.materials.status import UNUSABLE_TERMINAL_OR_RETIRING, is_material_retiring

        for mid in material_ids:
            if time.monotonic() >= deadline:
                raise ParseValidationError("SCAN_TIMEOUT", f"Scan exceeded total budget ({total_timeout:.1f}s)", status_code=408)
            row = mat_map.get(mid)
            if not row:
                raise ParseValidationError("SCAN_MATERIAL_NOT_FOUND", f"Material {mid} not found", status_code=404)
            if is_material_retiring(row):
                raise ParseValidationError("MATERIAL_RETIRING", f"Material {mid} is retiring and cannot be scanned", status_code=409)
            if row.get("status") in UNUSABLE_TERMINAL_OR_RETIRING:
                raise ParseValidationError("MATERIAL_NOT_USABLE", f"Material {mid} is not usable (status={row.get('status')})", status_code=409)

            units = await self._load_scannable_units(row, tenant_id=tenant_id, conversation_hash=conversation_hash)
            local_matches, local_scanned, local_truncated = await asyncio.to_thread(
                _scan_units_sync,
                mid=mid,
                units=units,
                compiled_rules=compiled_rules,
                deadline=deadline,
                total_timeout=total_timeout,
                unit_timeout=unit_timeout,
                ctx_win=ctx_win,
                max_m=max_m,
                current_match_count=len(matches),
            )
            matches.extend(local_matches)
            scanned_units += local_scanned
            if local_truncated:
                truncated = True
            del units
            if truncated:
                break

        duration_ms = int((time.monotonic() - started_mono) * 1000)
        return {
            "schema_version": "relay-scan-result/1",
            "scanned_units": scanned_units,
            "match_count": len(matches),
            "truncated": truncated,
            "truncated_by_hit_limit": truncated,
            "duration_ms": duration_ms,
            "results": matches,
            "matches": matches,
        }
