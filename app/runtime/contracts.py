from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, Literal
from app.core.idempotency import V3_FENCED_REQUEST_VERSIONS, stable_hash
from app.immutable import freeze_json, thaw_json

from app.shared_connection_contract import frozen_connection_fields


def dispatch_input_digest(*, snapshot, session, history, material_ids, material_bindings,
                          tenant_id, conversation_hash, request_id, session_id, context_plan,
                          cache_execution_binding, execution_fence, provider_physical_plan, affinity_headers,
                          connection_spec_hash=None,account_scope_id=None, material_occurrences=None, historical_bindings=None,
                          continuation_execution_binding=None, sealed_ordered_parts=None):
    spec,scope=frozen_connection_fields(snapshot,(session.get('metadata') or {}).get('_relay_route'))
    if connection_spec_hash is not None and connection_spec_hash!=spec or account_scope_id is not None and account_scope_id!=scope:
        raise ValueError('Dispatch identity differs from frozen snapshot')
    return stable_hash({**({'connection_spec_hash':spec,'account_scope_id':scope} if spec else {}),"schema_version": "relay-prepared-execution/2",
        **({"material_occurrences": material_occurrences, "historical_bindings": historical_bindings}
           if snapshot.get("placement_contract_version") is not None else {}),
        **({"sealed_ordered_parts": sealed_ordered_parts} if sealed_ordered_parts is not None else {}),
        "snapshot": {k: v for k, v in snapshot.items() if k not in ("_relay_cache_execution", "_relay_continuation_execution")},
        "session": session, "history": history, "material_ids": material_ids,
        "material_bindings": material_bindings, "tenant_id": tenant_id,
        "conversation_hash": conversation_hash, "request_id": request_id, "session_id": session_id,
        "context_plan": context_plan, "cache_binding": cache_execution_binding,
        "continuation_execution_binding": continuation_execution_binding,
        "execution_fence": execution_fence, "provider_physical_plan": provider_physical_plan,
        "affinity_headers": affinity_headers})

@dataclass(frozen=True)
class SealedDispatchBundle:
    snapshot: dict[str, Any]
    session: dict[str, Any]
    history: list[dict[str, Any]]
    material_ids: list[str]
    material_bindings: list[dict[str, Any]]
    tenant_id: str
    conversation_hash: str
    request_id: str | None = None
    session_id: str | None = None
    context_plan: dict[str, Any] | None = None
    cache_execution_binding: dict[str, Any] | None = None
    continuation_execution_binding: dict[str, Any] | None = None
    execution_fence: dict[str, Any] | None = None
    provider_physical_plan: dict[str, Any] | None = None
    seal_id: str = ""
    seal_hash: str = ""
    affinity_headers: dict[str, str] = field(default_factory=dict)
    material_occurrences: list = field(default_factory=list, kw_only=True)
    historical_bindings: list = field(default_factory=list, kw_only=True)
    sealed_ordered_parts: list[dict[str, Any]] | None = field(default=None, kw_only=True)
    connection_spec_hash: str = field(default='',kw_only=True)
    account_scope_id: str = field(default='',kw_only=True)

    def __post_init__(self):
        spec,scope=frozen_connection_fields(self.snapshot,(self.session.get('metadata') or {}).get('_relay_route'))
        if not isinstance(self.connection_spec_hash,str) or not isinstance(self.account_scope_id,str):raise TypeError('Connection identity fields must be strings')
        if self.connection_spec_hash and self.connection_spec_hash!=spec or self.account_scope_id and self.account_scope_id!=scope:
            raise ValueError('Sealed bundle connection identity mismatch')
        object.__setattr__(self,'connection_spec_hash',spec)
        object.__setattr__(self,'account_scope_id',scope)
        for name in ("snapshot", "session", "history", "material_ids", "material_bindings", "context_plan", "cache_execution_binding", "continuation_execution_binding", "execution_fence", "provider_physical_plan", "affinity_headers", "material_occurrences", "historical_bindings", "sealed_ordered_parts"):
            object.__setattr__(self, name, freeze_json(getattr(self, name)))

    @property
    def route_binding(self): return (self.session.get("metadata") or {}).get("_relay_route") or {}
    @property
    def effective_semantics(self):
        return freeze_json({k: self.snapshot.get(k) for k in ("think_level", "thinking", "effective_options", "structured_output", "requested_cache_mode")})
    @property
    def material_binding(self): return self.material_bindings
    @property
    def cache_binding(self): return self.cache_execution_binding
    @property
    def continuation_binding(self): return self.continuation_execution_binding

    def verify_integrity(self):
        from app.core.idempotency import stable_hash
        from app.shared_contracts import ExecutionConflictError
        if not self.seal_id or not self.seal_hash or self.seal_id != self.request_id:
            raise ExecutionConflictError("Adapter dispatch requires an identified execution seal")
        if ("_relay_cache_execution" in self.snapshot
                and self.snapshot["_relay_cache_execution"] != self.cache_execution_binding):
            raise ExecutionConflictError("Snapshot cache projection differs from the sealed cache binding")
        if ("_relay_continuation_execution" in self.snapshot
                and self.snapshot["_relay_continuation_execution"] != self.continuation_execution_binding):
            raise ExecutionConflictError("Snapshot continuation projection differs from the sealed continuation binding")
        physical = self.provider_physical_plan
        if physical is not None and physical.get("physical_plan_hash") != stable_hash(
                {k: v for k, v in physical.items() if k != "physical_plan_hash"}):
            raise ExecutionConflictError("Physical plan content differs from its digest")
        actual = dispatch_input_digest(**{name: getattr(self, name) for name in (
            "snapshot", "session", "history", "material_ids", "material_bindings", "tenant_id",
            "conversation_hash", "request_id", "session_id", "context_plan", "cache_execution_binding",
            "continuation_execution_binding",
            "execution_fence", "provider_physical_plan", "affinity_headers","connection_spec_hash","account_scope_id", "material_occurrences", "historical_bindings", "sealed_ordered_parts")})
        if actual != self.seal_hash:
            raise ExecutionConflictError("Sealed adapter inputs do not match the atomic dispatch digest")
        return True

@dataclass(frozen=True)
class ActualExecutionFact:
    request_id: str
    provider_dispatch_state: Literal["result_stored", "dispatch_started", "not_sent"]
    material_binding: list[dict[str, Any]] = field(default_factory=list)
    cache_binding: dict[str, Any] | None = None
    seal_record: dict[str, Any] = field(default_factory=dict)
    standardized_result: Any = None
    provisional_raw_object_id: str | None = None
    provisional_output_object_id: str | None = None
    raw_error_envelope: dict[str, Any] | None = None
    failure_stage: str | None = None
    execution_observation: dict[str, Any] = field(default_factory=dict)
    projected_material_occurrences: list = field(default_factory=list, kw_only=True)
    continuation_binding: dict[str, Any] | None = field(default=None, kw_only=True)

    def __post_init__(self):
        for name in ("material_binding", "cache_binding", "seal_record", "raw_error_envelope", "execution_observation", "projected_material_occurrences", "continuation_binding"):
            object.__setattr__(self, name, freeze_json(getattr(self, name)))

@dataclass
class RuntimeState:
    """Private working state; never passed across a layer boundary."""
    plan: Any
    request_row: dict
    session: dict
    snapshot: dict
    history: list
    request_id: str
    session_id: str
    material_ids: list
    native_gemini: bool
    is_v3: bool
    fence: Any
    upgrade: dict
    execution_started_ms: float
    wire: dict = field(default_factory=dict)
    rotated_affinity: bool = False
    material_bindings: list = field(default_factory=list)
    context_plan: Any = None
    provider_physical_plan: Any = None
    cache_material_projection: Any = None
    material_reuse_observation: Any = None
    cache_binding: Any = None
    cache_binding_obj: Any = None
    execution_snapshot: dict = field(default_factory=dict)
    sealed_bundle: Any = None
    failure_stage: str = "pre_dispatch_check"
    historical_pinned_bindings: list = field(default_factory=list)
    projected_material_occurrences: list = field(default_factory=list)
    continuation_intent_plan: Any = None
    composite_expansion: dict[str, Any] | None = None
    expanded_bind_material_ids: list | None = None
    sealed_ordered_parts: list[dict[str, Any]] | None = None
    continuation_binding: Any = None
    continuation_anchor: Any = None
    pinned_anchor_id: Any = None

    @classmethod
    def from_plan(cls, plan, started):
        row, session, snapshot = map(thaw_json, (plan.request_record, plan.session_record, plan.snapshot))
        ids = list(snapshot.get("material_ids") or [])
        if snapshot.get("placement_contract_version") is not None:
            from app.core.material_placement import verify_placement
            placement = verify_placement(snapshot.get("material_placement_plan"), session=session, history=thaw_json(plan.history))
            ids = list(placement["current_effective_material_ids"])
        elif snapshot.get("context_policy", session.get("context_policy")) in {"conversation", "session_materials_only"}:
            # Preserve old Request wire while honoring new per-Request views.
            ids = list(session.get("material_manifest") or []) + ids
        visible = snapshot.get("model_history_visible")
        if visible is None:
            visible = (session.get("context_policy") == "conversation"
                and snapshot.get("history_mode", session.get("history_mode", "cumulative")) != "ephemeral_turn")
        model_history = thaw_json(plan.history) if visible else []
        context_mode = snapshot.get("context_policy", session.get("context_policy"))
        model_session = {**session, "context_policy": (
            "explicit" if context_mode == "explicit" else "conversation")}
        state = cls(plan, row, model_session, snapshot, model_history, str(row["id"]), str(row["session_id"]),
                   list(dict.fromkeys(ids)), snapshot.get("provider")=="gemini" and snapshot.get("protocol", "gemini_native")=="gemini_native",
                   snapshot.get("schema_version") in V3_FENCED_REQUEST_VERSIONS, plan.execution_fence, snapshot.get("cache_upgrade") or {}, started)
        if getattr(plan, "continuation_intent_plan", None) is not None:
            state.continuation_intent_plan = plan.continuation_intent_plan
        return state
