from __future__ import annotations

from app.core.idempotency import stable_hash


def scoped_object_id(
    prefix: str,
    *,
    tenant_id: str,
    conversation_hash: str,
    owner_scope_id: str,
    content_sha256: str,
    variant: str = "",
) -> str:
    """Derive a tenant-, conversation-, and source/recipe-scoped deterministic object ID."""
    digest = stable_hash(
        (
            str(prefix),
            str(tenant_id),
            str(conversation_hash),
            str(owner_scope_id),
            str(variant),
            str(content_sha256),
        )
    )
    return f"obj_{prefix}_{digest[:32]}"


def split_source_ref(ref: str) -> tuple[str | None, str]:
    """Split ``filename#local_ref`` into ``(filename_or_None, local_ref)``."""
    raw = str(ref or "").strip()
    if "#" in raw:
        prefix, bare = raw.split("#", 1)
        return (prefix.strip() or None), bare.strip()
    return None, raw


def format_source_ref(filename: str, local_ref: str) -> str:
    """Ensure ``source_ref`` carries a ``filename#`` prefix without double-prefixing."""
    raw_local = str(local_ref or "").strip()
    if not raw_local:
        return ""
    if "#" in raw_local:
        return raw_local
    clean_name = str(filename or "").strip()
    return f"{clean_name}#{raw_local}" if clean_name else raw_local


def match_source_ref(unit_ref: str, source_filename: str, requested_refs: set[str]) -> bool:
    """Match a unit's ``source_ref`` against caller selectors with cross-document safety.

    - Selector with ``prefix#local`` matches only when both ``local`` and effective filename prefix match.
    - Bare selector without ``#`` matches ``local`` regardless of whether the unit ref is prefixed.
    """
    if not requested_refs or not unit_ref:
        return False
    u_prefix, u_bare = split_source_ref(unit_ref)
    if not u_bare:
        return False
    effective_prefix = u_prefix or str(source_filename or "").strip()
    for req in requested_refs:
        r_prefix, r_bare = split_source_ref(req)
        if not r_bare or r_bare != u_bare:
            continue
        if r_prefix is None or r_prefix == effective_prefix:
            return True
    return False
