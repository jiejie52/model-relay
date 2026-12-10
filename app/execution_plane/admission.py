"""Read-only candidate qualification; side effects belong to atomic acceptance."""
from app.core.idempotency import stable_hash
from app.execution_plane.route_resolver import RouteResolutionError,_PROVIDER_ALIASES
from app.execution_plane.services import ExecutionRequestError
from app.execution_plane.acceptance_support import (
    _validate_materials_for_route,
    prefetch_materials_for_validation,
)

def reservation_scope(snapshot, connection_id):
    c=snapshot.connection(connection_id)
    return stable_hash([c.channel_id,c.account_id,c.project_id,c.region])

async def qualify_candidates_with_details(services, body, *, material_snapshot=None):
    resolver=services.route_resolver
    failures={}
    details={}
    provider_raw=body.provider.strip().lower() if body.provider is not None else None
    provider=_PROVIDER_ALIASES.get(provider_raw,provider_raw) if provider_raw is not None else None
    if provider_raw is not None and not provider:
        return failures,details
    candidates=resolver.catalog.candidates(provider=provider,model=body.model,deployment_id=services.settings.deployment_id)
    if provider is None and len({entry.provider.lower() for entry in candidates}) > 1:
        return failures,details
    if body.material_ids and material_snapshot is None:
        material_snapshot = await prefetch_materials_for_validation(
            services,
            material_ids=body.material_ids,
            tenant_id=body.tenant_id,
            conversation_hash=body.conversation_hash,
        )
    for entry in candidates:
        policy=entry.quota
        c=resolver.config_snapshot.connection(entry.connection_id)
        if policy.get('allowed_tenants') and body.tenant_id not in policy['allowed_tenants']:
            failures[entry.offering_id]='tenant_not_authorized';continue
        if policy.get('allowed_regions') and (c is None or c.region not in policy['allowed_regions']):
            failures[entry.offering_id]='region_not_authorized';continue
        try:
            route=resolver.resolve(provider=entry.provider,model=body.model,purpose='session',
                requirements=body.capability_requirements.model_dump(mode='json'),offering_id=entry.offering_id)
            await _validate_materials_for_route(services,material_ids=body.material_ids,
                tenant_id=body.tenant_id,conversation_hash=body.conversation_hash,route=route,
                snapshot=material_snapshot)
        except (RouteResolutionError,ExecutionRequestError) as exc:
            detail=getattr(exc,'detail',{})
            code=getattr(exc,'code',None) or (detail.get('code') if isinstance(detail,dict) else None) or 'material_unreachable_for_scope'
            failures[entry.offering_id]=code
            if isinstance(detail, dict):
                safe_keys = ("code", "message", "model", "material_id", "filename", "content_type",
                             "modality", "modality_label", "allowed_modalities", "allowed_modality_labels")
                details[entry.offering_id] = {k: detail[k] for k in safe_keys if k in detail}
    return failures,details


async def qualify_candidates(services, body):
    failures, _ = await qualify_candidates_with_details(services, body)
    return failures
