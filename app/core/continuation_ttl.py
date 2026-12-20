from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import chain
from typing import Any, Iterable


@dataclass(frozen=True)
class TtlEnvelope:
    """Resolved expiration ceiling and the winning constraint for audit logging."""

    expires_at: datetime
    limited_by: dict[str, Any]


def _parse_utc(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(float(raw), tz=timezone.utc)
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return None


def compute_envelope(
    *,
    created_at: datetime,
    retention_seconds: int,
    occurrences: Iterable[dict[str, Any]] = (),
    bindings: Iterable[dict[str, Any]] = (),
) -> TtlEnvelope:
    """Compute the tightest valid expiration across policy retention and all material bindings.

    Inline and relay-backed entries without ``expires_at`` do not constrain anchor lifetime.
    Composite multimodal children appear as individual occurrences/bindings so the shortest
    child binding TTL naturally governs the anchor envelope.
    """
    base = created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=timezone.utc)
    best = TtlEnvelope(
        expires_at=base + timedelta(seconds=max(0, int(retention_seconds))),
        limited_by={"kind": "retention"},
    )
    items = chain(occurrences, ({"binding": b} for b in bindings if isinstance(b, dict)))
    for occ in items:
        if not isinstance(occ, dict):
            continue
        binding = occ.get("binding")
        if not isinstance(binding, dict):
            continue
        exp = _parse_utc(binding.get("expires_at"))
        if exp is None:
            continue
        if exp < best.expires_at:
            best = TtlEnvelope(
                expires_at=exp,
                limited_by={
                    "kind": "binding",
                    "material_id": binding.get("material_id"),
                    "logical_parent_material_id": occ.get("logical_parent_material_id"),
                    "binding_generation": binding.get("binding_generation") or binding.get("generation"),
                    "representation": binding.get("representation"),
                },
            )
    return best


def admits(
    env: TtlEnvelope,
    *,
    now: datetime,
    safety_seconds: int,
    min_useful_seconds: int,
) -> bool:
    """Return True when the resolved anchor lifetime clears safety + min useful margins."""
    ref = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    margin = max(0, int(safety_seconds or 0)) + max(0, int(min_useful_seconds or 0))
    return env.expires_at > ref + timedelta(seconds=margin)
