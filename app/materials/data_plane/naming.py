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
