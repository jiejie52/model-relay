from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from app.immutable import freeze_json
from app.control_plane.execution_authorization import execution_authorization
from fnmatch import fnmatchcase
import hashlib
import json
from typing import Any

from app.config import Settings
from app.control_plane.definitions import CapabilityContract, ModelControlPlane


@dataclass(frozen=True)
class RouteEntry:
    provider: str
    model_pattern: str
    connection_id: str
    priority: int = 100
    deployment_id: str | None = None
    requires_file_adapter: bool = False
    offering_id: str | None = None
    supply_group_id: str | None = None
    channel_id: str | None = None
    protocol: str | None = None
    capability_contract_id: str | None = None
    capability_contract: dict[str, Any] | None = None
    protocol_profile_id: str | None = None
    protocol_profile: dict[str, Any] | None = None
    cache_policy_id: str | None = None
    cache_policy: dict[str, Any] | None = None
    continuation_policy_id: str | None = None
    continuation_policy: dict[str, Any] | None = None
    observed_model_policy: str = "audit"
    quota: dict[str, Any] = field(default_factory=dict)
    source: str = "legacy"
    unavailable_action: str = "try_next"  # try_next | reject_new_session
    execution_authorization: dict[str, Any] = field(default_factory=dict)

    def matches(self, *, provider: str | None = None, model: str, deployment_id: str) -> bool:
        if provider is not None and self.provider.lower() != provider.lower():
            return False
        if self.deployment_id not in (None, "*", deployment_id):
            return False
        return fnmatchcase(model.lower(), self.model_pattern.lower())

    def supports_requirements(self, requirements: dict[str, Any] | None) -> tuple[bool, str | None]:
        if not self.capability_contract:
            return True, None
        contract = CapabilityContract(
            contract_id=str(self.capability_contract.get("contract_id") or self.capability_contract_id or "legacy"),
            revision=str(self.capability_contract.get("revision") or "legacy"),
            supported_options=dict(self.capability_contract.get("supported_options") or {}),
            thinking=dict(self.capability_contract.get("thinking") or {}),
            structured_output=dict(self.capability_contract.get("structured_output") or {}),
            input_modalities=tuple(str(x) for x in (self.capability_contract.get("input_modalities") or ["text"])),
            features=tuple(str(x) for x in (self.capability_contract.get("features") or [])),
            provider_defaults=dict(self.capability_contract.get("provider_defaults") or {}),
            cache=dict(self.capability_contract.get("cache") or {}),
            continuation=dict(self.capability_contract.get("continuation") or {}),
            metadata=dict(self.capability_contract.get("metadata") or {}),
        )
        return contract.supports_requirements(requirements)


class RouteCatalog:
    """Published provider/model -> executable offering catalog.

    Existing ROUTE_CATALOG_JSON remains supported as the legacy override. New
    deployments normally use ModelControlPlane, whose offerings carry channel,
    protocol and capability-contract identity while preserving the same public
    provider/model Session contract.
    """

    def __setattr__(self, name, value):
        if getattr(self, "_frozen", False):
            raise TypeError("Published RouteCatalog cannot be mutated")
        object.__setattr__(self, name, value)

    def __init__(
        self, *, revision: str, entries: list[RouteEntry],
        control_plane_hash: str | None = None,
        managed_groups: list[dict[str, str]] | None = None,
    ) -> None:
        self.revision = revision
        self.entries = tuple(sorted(
            [replace(item, **{f.name: freeze_json(getattr(item, f.name))
                for f in fields(item) if isinstance(getattr(item, f.name), (dict, list))}) for item in entries],
            key=lambda item: (-item.priority, item.offering_id or "", item.connection_id),
        ))
        self.control_plane_hash = control_plane_hash
        self.managed_groups = tuple(
            (item["provider"].lower(), item["model"].lower(), item["deployment_id"])
            for item in (managed_groups or [])
        )
        canonical = {
            "revision": self.revision,
            "control_plane_hash": self.control_plane_hash,
            "managed_groups": sorted(self.managed_groups),
            "entries": [
                {
                    "provider": x.provider,
                    "model_pattern": x.model_pattern,
                    "connection_id": x.connection_id,
                    "priority": x.priority,
                    "deployment_id": x.deployment_id,
                    "requires_file_adapter": x.requires_file_adapter,
                    "offering_id": x.offering_id,
                    **({"supply_group_id": x.supply_group_id} if x.supply_group_id else {}),
                    "channel_id": x.channel_id,
                    "protocol": x.protocol,
                    "capability_contract_id": x.capability_contract_id,
                    "capability_contract": x.capability_contract,
                    "protocol_profile_id": x.protocol_profile_id,
                    "protocol_profile": x.protocol_profile,
                    "cache_policy_id": x.cache_policy_id,
                    "cache_policy": x.cache_policy,
                    **({"continuation_policy_id": x.continuation_policy_id} if x.continuation_policy_id else {}),
                    **({"continuation_policy": x.continuation_policy} if x.continuation_policy else {}),
                    "observed_model_policy": x.observed_model_policy,
                    "quota": x.quota,
                    "source": x.source,
                    "unavailable_action": x.unavailable_action,
                    **({"execution_authorization": x.execution_authorization} if x.execution_authorization else {}),
                }
                for x in self.entries
            ],
        }
        self.catalog_hash = hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        self._frozen = True

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        control_plane: ModelControlPlane | None = None,
    ) -> "RouteCatalog":
        # A published V2-managed model cannot be overridden by the old
        # ROUTE_CATALOG_JSON wildcard/whole-catalog escape hatch.
        cp = control_plane or ModelControlPlane.from_settings(settings)
        groups = list(cp.release_metadata.get("managed_model_groups") or [])
        raw = (settings.route_catalog_json or "").strip()
        if raw and groups:
            raise ValueError("ROUTE_CATALOG_JSON conflicts with a published V2 managed model group")
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                revision = settings.route_revision
                rows = parsed
            elif isinstance(parsed, dict):
                revision = str(parsed.get("revision") or settings.route_revision)
                rows = parsed.get("routes")
            else:
                raise ValueError("ROUTE_CATALOG_JSON must be a JSON array or object")
            if not isinstance(rows, list):
                raise ValueError("ROUTE_CATALOG_JSON routes must be a JSON array")
            entries = [cls._entry_from_mapping(item, settings.deployment_id) for item in rows]
            return cls(revision=revision, entries=entries)

        entries: list[RouteEntry] = []
        for offering in cp.offerings.values():
            # Disabled supplies are declarations, never executable routes.
            if not offering.enabled:
                continue
            connection = cp.connection(offering.connection_id)
            contract = cp.contract(offering.capability_contract_id)
            profile = cp.protocol_profile(offering.protocol_profile_id)
            cache_policy = cp.cache_policy(offering.cache_policy_id)
            cont_policy = cp.continuation_policy(getattr(offering, "continuation_policy_id", None))
            if connection is None or contract is None:
                # ControlPlane validation normally makes this unreachable.
                continue
            entries.append(
                RouteEntry(
                    provider=offering.provider,
                    model_pattern=offering.model_pattern,
                    connection_id=offering.connection_id,
                    priority=offering.priority,
                    deployment_id=offering.deployment_id,
                    requires_file_adapter=offering.requires_file_adapter,
                    offering_id=offering.offering_id,
                    supply_group_id=offering.supply_group_id,
                    channel_id=connection.channel_id,
                    protocol=connection.protocol,
                    capability_contract_id=contract.contract_id,
                    capability_contract=contract.canonical(),
                    protocol_profile_id=(profile.profile_id if profile else None),
                    protocol_profile=(profile.canonical() if profile else None),
                    cache_policy_id=(cache_policy.policy_id if cache_policy else None),
                    cache_policy=(cache_policy.canonical() if cache_policy else None),
                    continuation_policy_id=(cont_policy.policy_id if cont_policy else None),
                    continuation_policy=(cont_policy.canonical() if cont_policy else None),
                    observed_model_policy=offering.observed_model_policy,
                    quota=dict(offering.quota),
                    execution_authorization=(dict(execution_authorization(offering.metadata["execution_authorization"])) if "execution_authorization" in offering.metadata else {}),
                    source=("managed_v2" if offering.metadata.get("managed_v2") is True else "control_plane"),
                    unavailable_action=str(offering.metadata.get("unavailable_action", "try_next")),
                )
            )
        return cls(
            revision=cp.revision,
            entries=entries,
            control_plane_hash=cp.control_plane_hash,
            managed_groups=groups,
        )

    @staticmethod
    def _entry_from_mapping(value: Any, default_deployment: str) -> RouteEntry:
        if not isinstance(value, dict):
            raise ValueError("Each route catalog entry must be an object")
        provider = str(value.get("provider") or "").strip().lower()
        model_pattern = str(value.get("model_pattern") or "").strip()
        connection_id = str(value.get("connection_id") or "").strip()
        if not provider or not model_pattern or not connection_id:
            raise ValueError("Route entries require provider, model_pattern and connection_id")
        return RouteEntry(
            provider=provider,
            model_pattern=model_pattern,
            connection_id=connection_id,
            priority=int(value.get("priority") or 100),
            execution_authorization=(dict(execution_authorization(value["execution_authorization"])) if "execution_authorization" in value else {}),
            deployment_id=str(value.get("deployment_id") or default_deployment),
            requires_file_adapter=bool(value.get("requires_file_adapter", False)),
            offering_id=(str(value.get("offering_id")) if value.get("offering_id") else None),
            supply_group_id=(str(value["supply_group_id"]) if value.get("supply_group_id") else None),
            channel_id=(str(value.get("channel_id")) if value.get("channel_id") else None),
            protocol=(str(value.get("protocol")) if value.get("protocol") else None),
            capability_contract_id=(
                str(value.get("capability_contract_id")) if value.get("capability_contract_id") else None
            ),
            capability_contract=(dict(value.get("capability_contract")) if isinstance(value.get("capability_contract"), dict) else None),
            protocol_profile_id=(str(value.get("protocol_profile_id")) if value.get("protocol_profile_id") else None),
            protocol_profile=(dict(value.get("protocol_profile")) if isinstance(value.get("protocol_profile"), dict) else None),
            cache_policy_id=(str(value.get("cache_policy_id")) if value.get("cache_policy_id") else None),
            cache_policy=(dict(value.get("cache_policy")) if isinstance(value.get("cache_policy"), dict) else None),
            continuation_policy_id=(str(value.get("continuation_policy_id")) if value.get("continuation_policy_id") else None),
            continuation_policy=(dict(value.get("continuation_policy")) if isinstance(value.get("continuation_policy"), dict) else None),
            observed_model_policy=str(value.get("observed_model_policy") or "audit").lower(),
            quota=dict(value.get("quota") or {}),
            source="legacy",
            unavailable_action=str(value.get("unavailable_action") or "try_next"),
        )

    def _is_managed(self, provider: str, model: str, deployment_id: str) -> bool:
        return (provider.lower(), model.lower(), deployment_id) in self.managed_groups

    def managed_providers_for_model(self, *, model: str, deployment_id: str) -> list[str]:
        model_l = model.lower()
        return sorted({
            p for p, m, d in self.managed_groups
            if m == model_l and d == deployment_id
        })

    def candidates(self, *, provider: str | None = None, model: str, deployment_id: str) -> list[RouteEntry]:
        if provider is not None:
            is_managed = self._is_managed(provider, model, deployment_id)
            return [
                entry for entry in self.entries
                if entry.matches(provider=provider, model=model, deployment_id=deployment_id)
                and (not is_managed or entry.source == "managed_v2")
            ]

        managed_providers = set(self.managed_providers_for_model(model=model, deployment_id=deployment_id))
        matched = [
            entry for entry in self.entries
            if entry.matches(provider=None, model=model, deployment_id=deployment_id)
            and (not self._is_managed(entry.provider, model, deployment_id) or entry.source == "managed_v2")
            and (not managed_providers or entry.provider.lower() in managed_providers)
        ]
        matched_providers = {entry.provider.lower() for entry in matched}
        if len(matched_providers) > 1:
            exact_providers = {
                entry.provider.lower()
                for entry in matched
                if "*" not in entry.model_pattern and "?" not in entry.model_pattern
            }
            if exact_providers:
                matched = [
                    entry for entry in matched
                    if entry.provider.lower() in exact_providers
                ]
        return matched

    def match(self, *, provider: str | None = None, model: str, deployment_id: str) -> RouteEntry | None:
        matches = self.candidates(provider=provider, model=model, deployment_id=deployment_id)
        if not matches:
            return None
        matched_providers = {entry.provider.lower() for entry in matches}
        if provider is None and len(matched_providers) > 1:
            raise ValueError(
                f"Ambiguous route catalog for model={model}: "
                + ",".join(sorted(matched_providers))
            )
        top_priority = matches[0].priority
        top = [entry for entry in matches if entry.priority == top_priority]
        # Preserve the old fail-closed behavior for legacy route catalogs. New
        # ModelOffering entries have stable offering_id ordering at equal weight.
        legacy_top = [entry for entry in top if not entry.offering_id]
        if len(legacy_top) > 1:
            connections = {entry.connection_id for entry in legacy_top}
            if len(connections) > 1:
                raise ValueError(
                    f"Ambiguous route catalog for provider={provider} model={model}: "
                    + ",".join(sorted(connections))
                )
        return top[0]

    def providers(self) -> list[str]:
        return sorted({entry.provider for entry in self.entries} | {p for p, _, _ in self.managed_groups})

    def patterns_for_provider(self, provider: str, *, deployment_id: str) -> list[str]:
        provider_n = str(provider or "").lower()
        return sorted({
            entry.model_pattern
            for entry in self.entries
            if entry.provider.lower() == provider_n
            and entry.deployment_id in (None, "*", deployment_id)
        } | {model for p, model, d in self.managed_groups if p == provider_n and d == deployment_id})

    def has_provider(self, provider: str, *, deployment_id: str) -> bool:
        provider_n = str(provider or "").lower()
        return any(
            entry.provider.lower() == provider_n
            and entry.deployment_id in (None, "*", deployment_id)
            for entry in self.entries
        ) or any(p == provider_n and d == deployment_id for p, _, d in self.managed_groups)
