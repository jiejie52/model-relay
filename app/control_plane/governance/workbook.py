"""Excel-only deployment compiler. No network I/O or channel-specific branches."""
from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
import math
import re
from urllib.parse import urlsplit

from app.control_plane.continuation_contracts import (
    GEMINI_INTERACTIONS_COMPLETION_EVIDENCE,
    GEMINI_INTERACTIONS_SINGLE_TURN,
)
from app.control_plane.definitions import ModelControlPlane
from app.control_plane.governance.snapshot_compiler import _MODALITIES, _PROVIDER_NAMES
from app.control_plane.governance.thinking_mappings import (
    CONTRACT_OPTIONAL,
    FIELDS as THINKING_FIELDS,
    compile_thinking_mappings,
)
from app.control_plane.governance.v2_import import DeclarationError, parse_v2_declarations
from app.core.idempotency import stable_hash
from app.protocol_adapters.profiles.claude_messages import default_claude_max_output_tokens
from app.protocol_adapters.wire_projection.history_capabilities import (
    composite_sequence_capability,
    history_material_capability,
)

COMPILER_VERSION = "relay-excel/11.0.1"
PROTOCOL_OPTIONAL = ("续接指令布局", "托管工具", "要求原生约束证据")

_AUTH_PROTOCOLS = {
    "x_goog_api_key_header": {"gemini_native", "gemini_interactions"},
    "x_api_key_header": {"claude_messages"},
    "bearer_header": {"responses", "chat_completions", "moonshot_chat"},
}
_DEFAULT_PROTOCOL = {
    "x_goog_api_key_header": "gemini_interactions",
    "x_api_key_header": "claude_messages",
    "bearer_header": "responses",
}
_HOSTED_TOOLS_BY_PROTOCOL = {
    "responses": {"web_search"},
    "gemini_interactions": {"google_search"},
}

SCHEMAS = {
    "思考映射清单": THINKING_FIELDS,
    "思考合同配置": ("合同ID", "源合同ID", "思考投影", *CONTRACT_OPTIONAL),
    "供应思考绑定": ("供应ID", "模型匹配", "合同ID", "优先级"),
    "连接配置": ("渠道名称", "渠道ID", "账号ID", "项目ID", "区域", "REST端点", "上传端点", "SDK端点", "API版本", "鉴权方式", "凭据引用", "上游续接留存"),
    "协议配置": ("协议ID", "协议族"),
    "能力合同": ("合同ID", "输入类型", "思考投影", "最大输出Token", "材料传输", "外链阈值MiB", "显式缓存材料模式", "最低温度", "最高温度", "最低TopP", "最高TopP"),
}


def extension_rows(wb):
    result = {}
    for name, fields in SCHEMAS.items():
        if name not in wb.sheetnames:
            continue
        ws = wb[name]
        if tuple(ws.cell(5, i).value for i in range(1, len(fields) + 1)) != fields:
            raise DeclarationError(name + "!第5行: 表头与配置格式不符")
        if name == "连接配置":
            extra = tuple(ws.cell(5, i).value for i in range(len(fields) + 1, ws.max_column + 1))
            if any(h is not None and str(h).strip() != "" for h in extra):
                raise DeclarationError("连接配置: 10.12.0 表头必须严格为 12 列（移除 连接ID/协议族 等冗余列）")
        if name == "能力合同":
            extras = tuple(ws.cell(5, i).value for i in range(len(fields) + 1, len(fields) + len(CONTRACT_OPTIONAL) + 1))
            while extras and extras[-1] is None:
                extras = extras[:-1]
            if extras != CONTRACT_OPTIONAL[: len(extras)]:
                raise DeclarationError("能力合同: 可选思考约束表头顺序错误")
            fields = fields + extras
        if name == "协议配置":
            extras = tuple(ws.cell(5, i).value for i in range(len(fields) + 1, max(ws.max_column, len(fields) + len(PROTOCOL_OPTIONAL)) + 1))
            while extras and (extras[-1] is None or str(extras[-1]).strip() == ""):
                extras = extras[:-1]
            if not set(extras) <= set(PROTOCOL_OPTIONAL) or len(extras) != len(set(extras)):
                raise DeclarationError("协议配置: 无效表头（允许主机、亲和与网关响应头映射列在 10.12.0 中已移除）")
            fields = fields + extras
        ws.reset_dimensions()
        rows = []
        for row, values in enumerate(ws.iter_rows(min_row=6, max_col=len(fields), values_only=True), 6):
            if all(v is None or str(v).strip() == "" for v in values):
                continue
            if any(isinstance(v, str) and v.lstrip().startswith("=") for v in values):
                raise DeclarationError(f"{name}!第{row}行: 配置字段不能使用公式")
            rows.append({**dict(zip(fields, values)), "_sheet": name, "_row": row})
        result[name] = rows
    return result


def fail(row, field, message):
    raise DeclarationError(f'{row["_sheet"]}!第{row["_row"]}行 {field}: {message}')


def value(row, field, optional=False):
    item = row.get(field)
    if item is None or str(item).strip() == "":
        if optional:
            return None
        fail(row, field, "不能为空")
    return str(item).strip()


def number(row, field, optional=False, minimum=0):
    item = row.get(field)
    if optional and item in (None, ""):
        return None
    if isinstance(item, bool) or not isinstance(item, (int, float)) or item < minimum or int(item) != item:
        fail(row, field, "必须是有效范围内的整数")
    return int(item)


def parts(text):
    return [x.strip() for x in re.split("[,、;；]", str(text or "")) if x.strip()]


def unique(rows, key):
    out = {}
    for row in rows:
        identity = value(row, key)
        if identity in out:
            fail(row, key, "标识重复")
        out[identity] = row
    return out


def _retention_metadata(retention_mode, protocol):
    if retention_mode is None:
        return {"allow_upstream_store": True, "zero_data_retention": False} if protocol in ("gemini_interactions", "responses") else {}
    return {
        "allow_upstream_store": retention_mode == "允许",
        "zero_data_retention": retention_mode == "ZDR",
    }


def _derive_channel_runtime_policy(channel_id, protocol, allowed_hosts):
    """Derive transport/evidence/affinity policy from channel and protocol identity."""
    if channel_id == "aihubmix":
        affinity_policy = {
            "enabled": True,
            "header": "X-Aihubmix-Session-Id",
            "value_template": "{token}",
            "allowed_hosts": list(allowed_hosts),
        }
    else:
        affinity_policy = {"enabled": False}

    is_official_direct = (
        (channel_id in ("google_official", "xai_official") or channel_id.endswith("_official"))
        and protocol in ("gemini_native", "gemini_interactions", "responses")
        and not affinity_policy["enabled"]
    )
    if is_official_direct:
        return {
            "allowed_hosts": list(allowed_hosts),
            "affinity_policy": affinity_policy,
            "evidence_source_mode": "first_party_native_payload",
            "expected_billing_tier": "official_direct",
            "on_unknown_billing": "reject",
            "response_evidence_headers": {},
        }
    return {
        "allowed_hosts": list(allowed_hosts),
        "affinity_policy": affinity_policy,
        "evidence_source_mode": "gateway_headers",
        "expected_billing_tier": None,
        "on_unknown_billing": "audit",
        "response_evidence_headers": None,
    }


def _parse_connections(rows):
    conn_rows = unique(rows, "渠道名称")
    id_counts = defaultdict(int)
    parsed = {}
    for channel_name, row in conn_rows.items():
        channel_id = value(row, "渠道ID")
        id_counts[channel_id] += 1
        auth = value(row, "鉴权方式")
        if auth not in _AUTH_PROTOCOLS:
            fail(row, "鉴权方式", "没有匹配的已注册实现")
        credential = value(row, "凭据引用")
        if not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", credential):
            fail(row, "凭据引用", "必须是环境变量名称")
        fields = {
            key: value(row, field, optional=True)
            for key, field in (
                ("base_url", "REST端点"),
                ("rest_base_url", "REST端点"),
                ("upload_base_url", "上传端点"),
                ("account_id", "账号ID"),
                ("project_id", "项目ID"),
                ("region", "区域"),
                ("api_version", "API版本"),
            )
        }
        if not fields["base_url"] or not fields["account_id"] or not fields["region"]:
            fail(row, "连接边界", "端点、账号和区域不能为空")
        sdk_base = value(row, "SDK端点", True)
        endpoints = [ep for ep in (fields["base_url"], fields["upload_base_url"], sdk_base) if ep]
        hosts = []
        for endpoint in endpoints:
            url = urlsplit(endpoint)
            if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
                fail(row, "端点", "必须使用不含凭据和查询参数的 HTTPS 地址")
            if url.hostname not in hosts:
                hosts.append(url.hostname)
        retention_mode = value(row, "上游续接留存", True)
        if retention_mode not in (None, "允许", "禁止", "ZDR"):
            fail(row, "上游续接留存", "仅支持 允许 / 禁止 / ZDR")
        parsed[channel_name] = {
            "row": row,
            "channel_name": channel_name,
            "channel_id": channel_id,
            "auth": auth,
            "credential": credential,
            "fields": fields,
            "sdk_base": sdk_base or fields["base_url"],
            "allowed_hosts": tuple(hosts),
            "retention_mode": retention_mode,
        }
    return parsed, id_counts


def _parse_protocols(rows):
    base_profiles = {}
    for pid, row in unique(rows, "协议ID").items():
        protocol = value(row, "协议族")
        if protocol not in {
            "gemini_native",
            "gemini_interactions",
            "claude_messages",
            "responses",
            "chat_completions",
            "moonshot_chat",
        }:
            fail(row, "协议族", "未知协议实现")
        instruction_layout = value(row, "续接指令布局", True)
        if instruction_layout not in (None, "per_request", "root_system_message"):
            fail(row, "续接指令布局", "无效的固定指令布局")
        hosted_tools = parts(value(row, "托管工具", True))
        if set(hosted_tools) - _HOSTED_TOOLS_BY_PROTOCOL.get(protocol, set()):
            fail(row, "托管工具", "协议不支持所声明的托管工具")
        required_native = value(row, "要求原生约束证据", True) or "否"
        if required_native not in ("是", "否"):
            fail(row, "要求原生约束证据", "只能填写是或否")
        base_profiles[pid] = ModelControlPlane._profile_from_mapping(
            {
                "profile_id": pid,
                "revision": COMPILER_VERSION,
                "protocol": protocol,
                **history_material_capability(protocol),
                **composite_sequence_capability(protocol),
                "cache": {},
                "continuation": (
                    {
                        "anchor_class": "immutable_tree_anchor",
                        "request_anchor_field": "previous_interaction_id",
                        "response_anchor_field": "id",
                        "wire_endpoint": "/v1beta/interactions",
                    }
                    if protocol == "gemini_interactions"
                    else {}
                ),
                "metadata": {
                    "hosted_tools": hosted_tools,
                    "instructions_layout": instruction_layout,
                    "require_native_constraint_evidence": required_native == "是",
                },
            }
        )
    return base_profiles


def _make_connection_id(conn_info, id_counts, protocol=None, multi_proto=False):
    cid_slug = re.sub(r"[^a-z0-9_]+", "_", conn_info["channel_id"].lower()).strip("_") or "conn"
    base_cid = (
        f"excel-{cid_slug}"
        if id_counts[conn_info["channel_id"]] == 1
        else f"excel-{cid_slug}-{stable_hash([conn_info['channel_name']])[:8]}"
    )
    return f"{base_cid}:{protocol}" if multi_proto and protocol else base_cid


def _build_connection_spec(cid, conn_info, protocol):
    runtime_policy = _derive_channel_runtime_policy(
        conn_info["channel_id"],
        protocol,
        conn_info["allowed_hosts"],
    )
    metadata = {
        **_retention_metadata(conn_info["retention_mode"], protocol),
        "allowed_hosts": runtime_policy["allowed_hosts"],
        "affinity_policy": runtime_policy["affinity_policy"],
        "evidence_source_mode": runtime_policy["evidence_source_mode"],
        "expected_billing_tier": runtime_policy["expected_billing_tier"],
    }
    if runtime_policy["response_evidence_headers"] is not None:
        metadata["response_evidence_headers"] = runtime_policy["response_evidence_headers"]
    spec = ModelControlPlane._connection_from_mapping(
        {
            **conn_info["fields"],
            "connection_id": cid,
            "channel_id": conn_info["channel_id"],
            "protocol": protocol,
            "auth_type": conn_info["auth"],
            "credential_ref": conn_info["credential"],
            "metadata": metadata,
            "sdk_endpoint_options": {"base_url": conn_info["sdk_base"]},
        }
    )
    return spec, runtime_policy


def compile_workbook(content, settings):
    declarations = parse_v2_declarations(content)
    ext = declarations.get("extensions", {})
    if set(ext) != set(SCHEMAS):
        raise DeclarationError("10.12.0 工作簿需要连接配置、协议配置、能力合同和思考映射相关工作表")

    base = ModelControlPlane._builtin(settings)
    connections = dict(base.connections)
    profiles = dict(base.protocol_profiles)
    contracts = dict(base.capability_contracts)
    policies = dict(base.cache_policies)
    continuation_policies = dict(getattr(base, "continuation_policies", {}))

    parsed_conns, conn_id_counts = _parse_connections(ext["连接配置"])
    base_profiles = _parse_protocols(ext["协议配置"])

    cap_rows = unique(ext["能力合同"], "合同ID")
    extra_thinking = unique(ext["思考合同配置"], "合同ID")
    if set(extra_thinking) & set(cap_rows):
        raise DeclarationError("思考合同配置与能力合同重复登记")
    thinking_specs = compile_thinking_mappings(ext["思考映射清单"], {**cap_rows, **extra_thinking})
    for cid in extra_thinking:
        if cid.startswith("template:"):
            continue
        source = value(extra_thinking[cid], "源合同ID")
        if source not in contracts:
            raise DeclarationError("未知兼容合同 " + source)
        contracts[cid] = replace(contracts[source], contract_id=cid, thinking=thinking_specs[cid])

    for cid, row in cap_rows.items():
        modalities = parts(value(row, "输入类型"))
        if any(x not in _MODALITIES for x in modalities):
            fail(row, "输入类型", "包含未知选项")
        transport = parts(value(row, "材料传输"))
        if not set(transport) <= {"provider_files_api", "external_signed_url", "inline_data"}:
            fail(row, "材料传输", "尚无实现")
        thinking = thinking_specs[cid]
        maximum = number(row, "最大输出Token", minimum=1)
        options = {"max_output_tokens": {"type": "integer", "min": 1, "max": maximum}}
        for option, low, high in [("temperature", "最低温度", "最高温度"), ("top_p", "最低TopP", "最高TopP")]:
            a, b = row.get(low), row.get(high)
            if a in (None, "") and b in (None, ""):
                continue
            if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in (a, b)) or a > b:
                fail(row, low + "/" + high, "必须是有效且有序的数值范围")
            options[option] = {"type": "number", "min": a, "max": b}
        contracts[cid] = ModelControlPlane._contract_from_mapping(
            {
                "contract_id": cid,
                "revision": COMPILER_VERSION,
                "supported_options": options,
                "thinking": thinking,
                "structured_output": {"mode": "relay_post_validate"},
                "input_modalities": [_MODALITIES[x] for x in modalities],
                "cache": {},
                "metadata": {
                    "material_transport": {
                        "supported_material_transports": transport,
                        "external_url_max_total_bytes": number(row, "外链阈值MiB") * 1024 * 1024,
                    }
                },
            }
        )

    # Option A (active-provider auto takeover): any provider with >=1 model in
    # 申请发布 or 暂停 takes over ALL its models on the active deployment, disabling
    # all _builtin offerings for that provider.
    model_rows = {r["对外模型名"]: r for r in declarations["models"]}
    active_providers = {
        _PROVIDER_NAMES.get(m["提供方"], m["提供方"].lower())
        for m in declarations["models"]
        if m["发布意向"] in ("申请发布", "暂停")
    }
    supplies = {k: replace(v, enabled=False) if v.provider in active_providers else v for k, v in base.offerings.items()}
    cache_rows = {(r["对外模型名"], r["渠道名称"]): r for r in declarations["caches"]}
    groups = {}
    for m in declarations["models"]:
        provider = _PROVIDER_NAMES.get(m["提供方"], m["提供方"].lower())
        if provider in active_providers and m["发布意向"] in ("申请发布", "暂停"):
            groups[(provider, m["对外模型名"], settings.deployment_id)] = {
                "provider": provider,
                "model": m["对外模型名"],
                "deployment_id": settings.deployment_id,
            }

    seen_dep_routes = set()
    seen_dep_ranks = set()
    candidate_rows = []
    protocols_per_channel = defaultdict(set)

    for index, route in enumerate(declarations["routes"], 6):
        row = {"_sheet": "渠道优先级", "_row": route.get("_row", index), **route}
        dep = row["部署ID"]
        if dep not in ("*", settings.deployment_id):
            continue
        model = row["对外模型名"]
        channel = row["渠道名称"]
        dep_route_key = (model.lower(), channel.lower())
        dep_rank_key = (model.lower(), row["顺位"])
        if dep_route_key in seen_dep_routes or dep_rank_key in seen_dep_ranks:
            fail(row, "部署ID/顺位", "当前部署下存在重复渠道或冲突顺位")
        seen_dep_routes.add(dep_route_key)
        seen_dep_ranks.add(dep_rank_key)

        m = model_rows[model]
        provider = _PROVIDER_NAMES.get(m["提供方"], m["提供方"].lower())
        if provider not in active_providers:
            continue

        deployment = settings.deployment_id
        groups[(provider, model, deployment)] = {"provider": provider, "model": model, "deployment_id": deployment}
        enabled = m["发布意向"] == "申请发布" and row["启用意向"] == "启用"
        protocol_id = row.get("协议ID")
        contract_id = row.get("合同ID")
        if not protocol_id or not contract_id:
            if enabled:
                fail(row, "协议ID/合同ID", "启用供应必须填写协议ID和合同ID")
            if protocol_id or contract_id:
                fail(row, "协议ID/合同ID", "协议ID和合同ID必须成对填写")
            continue

        conn_info = parsed_conns.get(channel)
        if conn_info is None:
            fail(row, "渠道名称", "连接配置中未登记该渠道")
        profile = base_profiles.get(protocol_id)
        contract = contracts.get(contract_id)
        if not profile or not contract:
            fail(row, "协议ID/合同ID", "引用不存在")
        if profile.protocol not in _AUTH_PROTOCOLS[conn_info["auth"]]:
            fail(row, "协议ID", f"协议 {profile.protocol} 与连接鉴权方式 {conn_info['auth']} 不兼容")

        protocols_per_channel[channel].add(profile.protocol)
        candidate_rows.append((row, m, provider, deployment, enabled, conn_info, profile, contract, protocol_id, contract_id))

    channel_proto_conn = {}
    for channel, conn_info in parsed_conns.items():
        protos = sorted(protocols_per_channel.get(channel, ()))
        if not protos:
            default_proto = _DEFAULT_PROTOCOL[conn_info["auth"]]
            cid = _make_connection_id(conn_info, conn_id_counts)
            spec, runtime_policy = _build_connection_spec(cid, conn_info, default_proto)
            connections[cid] = spec
            channel_proto_conn[(channel, default_proto)] = (spec, runtime_policy)
        else:
            multi = len(protos) > 1
            for proto in protos:
                cid = _make_connection_id(conn_info, conn_id_counts, proto, multi_proto=multi)
                spec, runtime_policy = _build_connection_spec(cid, conn_info, proto)
                connections[cid] = spec
                channel_proto_conn[(channel, proto)] = (spec, runtime_policy)

    from app.control_plane.continuation_contracts import validate_continuation_cross_contract
    from app.control_plane.upstream_retention import resolve_upstream_retention
    from app.protocol_adapters.factory import RESOURCE_MECHANISMS
    from app.protocol_adapters.thinking_projection import validate_projection

    targets = {}
    for row, m, provider, deployment, enabled, conn_info, profile, contract, protocol_id, contract_id in candidate_rows:
        model = row["对外模型名"]
        channel = row["渠道名称"]
        connection, runtime_policy = channel_proto_conn[(channel, profile.protocol)]

        if connection.protocol in {"gemini_native", "gemini_interactions"} and not (
            set(contract.metadata["material_transport"]["supported_material_transports"])
            & {"provider_files_api", "external_signed_url"}
        ):
            fail(row, "合同ID", "当前原生材料绑定器需要 Files 或外链传输授权")

        try:
            validate_projection(contract.thinking, connection.protocol)
        except ValueError as exc:
            fail(row, "合同ID/思考投影", f"contract_id={contract_id}: {exc}")

        requirement = {"input_modalities": [_MODALITIES[x] for x in parts(m["输入类型"])]}
        if not contract.supports_requirements(requirement)[0]:
            fail(row, "合同ID", "不能满足模型清单中的输入和思考要求")

        cache = cache_rows.get((model, channel))
        if not cache:
            fail(row, "缓存设置", "缺少缓存行")
        mechanisms = []
        if cache["启用意向"] == "启用" and cache["缓存机制"] != "不使用":
            mechanisms = [{"显式资源": "stateful_resource", "隐式前缀": "implicit_prefix", "断点": "breakpoint"}[cache["缓存机制"]]]
        if not set(mechanisms) <= RESOURCE_MECHANISMS[connection.protocol]:
            fail(row, "缓存机制", "协议实现不支持")

        cap_id = "excel-cap:" + stable_hash([model, deployment, channel])[:20]
        policy_id = "excel-policy:" + stable_hash([model, deployment, channel])[:20]
        source_cap = cap_rows.get(contract_id)
        file_mode = value(source_cap, "显式缓存材料模式") if source_cap is not None else "inline_bytes_only"
        if file_mode not in ("inline_bytes_only", "file_uri_allowed"):
            fail(source_cap or row, "显式缓存材料模式", "未知模式")
        if mechanisms in (["implicit_prefix"], ["breakpoint"]):
            file_mode = "inline_bytes_only"
        if mechanisms and file_mode == "file_uri_allowed" and (
            "provider_files_api" not in contract.metadata["material_transport"]["supported_material_transports"]
            or "stateful_resource" not in mechanisms
        ):
            fail(row, "缓存设置", "file_uri_allowed 必须同时具备 Files 和显式资源能力")

        cache_contract = {
            "version": "relay-cache-contract/1",
            "supported_mechanisms": mechanisms,
            "verification_status": ("verified" if mechanisms else "disabled"),
            "explicit_cache_material_mode": file_mode,
            "composite_mode": "mutually_exclusive",
            "mechanism_profiles": {
                mech: {
                    "verification_status": "verified",
                    "minimum_cacheable_tokens": cache["计划门槛 Token"] or 1024,
                    "threshold_mode": "count_tokens" if mech == "stateful_resource" else "provider_enforced",
                    "final_threshold_guard": True,
                    "ttl_seconds": (cache["资源有效期 分钟"] or 60) * 60,
                }
                for mech in mechanisms
            },
        }

        raw_cont_mode = value(row, "续接模式", True)
        cont_mode_map = {
            "关闭": "off",
            "off": "off",
            "优先锚点": "prefer_stateful_anchor",
            "prefer_stateful_anchor": "prefer_stateful_anchor",
            "强制锚点": "require_stateful_anchor",
            "require_stateful_anchor": "require_stateful_anchor",
        }
        if raw_cont_mode is not None:
            if raw_cont_mode not in cont_mode_map:
                fail(row, "续接模式", "仅支持 关闭 / 优先锚点 / 强制锚点")
            cont_mode = cont_mode_map[raw_cont_mode]
        elif conn_info["retention_mode"] in ("禁止", "ZDR"):
            cont_mode = "off"
        else:
            cont_mode = "prefer_stateful_anchor" if connection.protocol in ("gemini_interactions", "responses") else "off"

        if cont_mode == "require_stateful_anchor" and conn_info["retention_mode"] in ("禁止", "ZDR"):
            fail(row, "续接模式", "连接配置上游续接留存为禁止或 ZDR 时不可强制启用状态锚点")

        probe_delta = value(row, "验证多轮补发", True)
        if probe_delta not in (None, "是", "否"):
            fail(row, "验证多轮补发", "只能填写是或否")
        cont_ttl_seconds = number(row, "锚点保留时长秒数", optional=True, minimum=60)
        if cont_ttl_seconds is None:
            cont_ttl_seconds = 86400

        continuation_contract = {}
        cont_policy_id = None
        if connection.protocol == "gemini_interactions" or cont_mode != "off":
            retention = resolve_upstream_retention(
                connection.metadata,
                contract.canonical(),
                {"default_mode": cont_mode},
            )
            cont_verified = (
                "verified"
                if (connection.protocol in ("gemini_interactions", "responses") and cont_mode != "off" and retention["allow_store"])
                else "unverified"
            )
            continuation_contract = {
                "version": "relay-continuation-contract/1",
                "anchor_class": "immutable_tree_anchor",
                "verification_status": cont_verified,
                "supports_branching": True,
                "supports_multiturn_delta": True,
                "requires_upstream_store": True,
                "forbid_when_zero_retention": True,
                "mutually_exclusive_cache_mechanisms": ["stateful_resource"],
                "retention_ttl_seconds": cont_ttl_seconds,
                "anchor_safety_margin_seconds": 300,
                "head_invariants": ["instructions", "tools", "account_scope_id", "model"],
                "re_specify_head_on_delta": True,
                "requires_thought_signature_on_replay": connection.protocol == "gemini_interactions",
                "max_delta_turns": 64,
            }
            cont_policy_id = "excel-cont-policy:" + stable_hash([model, deployment, channel])[:20]
            continuation_policies[cont_policy_id] = ModelControlPlane._continuation_policy_from_mapping(
                {
                    "policy_id": cont_policy_id,
                    "revision": COMPILER_VERSION,
                    "default_mode": cont_mode,
                    "allow_request_override": False,
                    "allow_stateless_fallback_pre_dispatch": True,
                    "allow_head_mismatch_reopen": True,
                    "invalidate_on_affinity_rotation": False,
                    "max_active_anchors_per_session": 128,
                    "metadata": {"verify_multiturn_delta": probe_delta == "是"},
                }
            )

        provider_defaults = dict(contract.provider_defaults)
        if (
            connection.protocol == "claude_messages"
            and "max_output_tokens" not in provider_defaults
        ):
            provider_defaults["max_output_tokens"] = default_claude_max_output_tokens(
                contract.supported_options
            )

        contracts[cap_id] = replace(
            contract,
            contract_id=cap_id,
            cache=cache_contract,
            continuation=continuation_contract,
            provider_defaults=provider_defaults,
        )

        profile_identity = [profile.profile_id, connection.connection_id]
        if connection.protocol == "responses" and cont_mode != "off":
            profile_identity.append("stateful")
        profile_id = "excel-profile:" + stable_hash(profile_identity)[:20]
        if connection.protocol == "gemini_interactions":
            profile_continuation = {
                **profile.continuation,
                "input_layout": GEMINI_INTERACTIONS_SINGLE_TURN,
                "completion_evidence_version": GEMINI_INTERACTIONS_COMPLETION_EVIDENCE,
            }
        elif connection.protocol == "responses":
            head_layout = profile.metadata.get("instructions_layout") or "per_request"
            profile_continuation = {"instructions_layout": head_layout}
            if cont_mode != "off":
                profile_continuation.update(
                    anchor_class="immutable_tree_anchor",
                    request_anchor_field="previous_response_id",
                    response_anchor_field="id",
                    wire_endpoint="/responses",
                )
        else:
            profile_continuation = {}

        profile_metadata = {
            **profile.metadata,
            "allowed_hosts": runtime_policy["allowed_hosts"],
            "affinity_policy": runtime_policy["affinity_policy"],
            "evidence_source_mode": runtime_policy["evidence_source_mode"],
            "expected_billing_tier": runtime_policy["expected_billing_tier"],
        }
        if runtime_policy["response_evidence_headers"] is not None:
            profile_metadata["response_evidence_headers"] = runtime_policy["response_evidence_headers"]

        profiles[profile_id] = replace(
            profile,
            profile_id=profile_id,
            cache={
                "supported_mechanisms": sorted(RESOURCE_MECHANISMS[connection.protocol]),
                **({"token_count_connection_id": connection.connection_id} if connection.protocol == "gemini_native" else {}),
                "composite_mode": "mutually_exclusive",
            },
            continuation=profile_continuation,
            metadata=profile_metadata,
        )

        try:
            validate_continuation_cross_contract(
                connection=connection,
                capability=contracts[cap_id],
                profile=profiles[profile_id],
                policy=continuation_policies.get(cont_policy_id),
            )
        except ValueError as exc:
            fail(row, "续接配置", str(exc))

        policies[policy_id] = ModelControlPlane._cache_policy_from_mapping(
            {
                "policy_id": policy_id,
                "revision": COMPILER_VERSION,
                "scope": "session",
                "mechanism_preference": mechanisms,
                "auto_prepare_failure": "uncached_same_context" if cache["自动准备失败时"] == "原文无缓存继续" else "fail",
                "metadata": {
                    "default_mode": ("on" if cache["默认策略"] == "强制" and mechanisms else "auto"),
                    "allow_force": cache["可选强制"] == "是",
                },
            }
        )

        sid = "excel:" + stable_hash([model, deployment, channel])[:24]
        quota = {}
        for field, key in [
            ("最大活跃会话", "max_active_sessions"),
            ("预留预算上限", "budget_limit_units"),
            ("每会话预留预算", "reserve_units"),
        ]:
            n = number(row, field, optional=True, minimum=1)
            if n is not None:
                quota[key] = n
        if bool(quota.get("budget_limit_units")) != bool(quota.get("reserve_units")):
            fail(row, "预算", "上限和每会话预留必须同时填写")
        quota.update({key: parts(row.get(field)) for field, key in [("允许租户", "allowed_tenants"), ("允许区域", "allowed_regions")] if row.get(field)})

        supplies[sid] = ModelControlPlane._offering_from_mapping(
            {
                "offering_id": sid,
                "provider": provider,
                "model_pattern": model,
                "supply_group_id": value(row, "供应组ID", True),
                "quota": quota,
                "connection_id": connection.connection_id,
                "capability_contract_id": cap_id,
                "protocol_profile_id": profile_id,
                "cache_policy_id": policy_id,
                **({"continuation_policy_id": cont_policy_id} if cont_policy_id else {}),
                "deployment_id": deployment,
                "priority": 10000 - row["顺位"],
                "enabled": enabled,
                "requires_file_adapter": "provider_files_api"
                in contract.metadata["material_transport"]["supported_material_transports"],
                "observed_model_policy": "strict",
                "metadata": {
                    "managed_v2": True,
                    "upstream_model": row["渠道侧模型名"],
                    "unavailable_action": "reject_new_session" if row["不可用时"] == "拒绝新会话" else "try_next",
                    "execution_authorization": {
                        "allow_provider_fallback": False,
                        "allow_paid_fallback": False,
                        "evidence_source_mode": runtime_policy["evidence_source_mode"],
                        "expected_billing_tier": runtime_policy["expected_billing_tier"],
                        "on_unknown_billing": runtime_policy["on_unknown_billing"],
                        "require_native_constraint_evidence": profile.metadata.get("require_native_constraint_evidence", False),
                    },
                },
            },
            deployment,
        )
        targets[sid] = {
            "sheet": "渠道优先级",
            "row": row["_row"],
            "model": model,
            "channel": channel,
            "connection_id": connection.connection_id,
            "channel_id": connection.channel_id,
            "protocol": connection.protocol,
            "endpoint": connection.rest_base_url or connection.base_url,
        }

    group_scopes = {}
    seen_thinking_bindings = set()
    for row in ext["供应思考绑定"]:
        sid = value(row, "供应ID")
        model = value(row, "模型匹配")
        cid = value(row, "合同ID")
        if (sid, model) in seen_thinking_bindings:
            fail(row, "供应ID", "重复供应绑定")
        seen_thinking_bindings.add((sid, model))
        source = supplies.get(sid)
        if source is None or cid not in contracts or cid not in extra_thinking:
            fail(row, "合同ID", "未知供应或映射合同")
        from fnmatch import fnmatchcase

        if not fnmatchcase(model, source.model_pattern):
            fail(row, "模型匹配", "不能扩大原供应模型范围")
        target = sid if model == source.model_pattern else sid + ":thinking:" + stable_hash([model, cid])[:12]
        supplies[target] = replace(
            source,
            offering_id=target,
            model_pattern=model,
            capability_contract_id=cid,
            priority=number(row, "优先级", minimum=-2147483648),
        )

    for sid, supply in list(supplies.items()):
        if not supply.enabled:
            continue
        contract = contracts[supply.capability_contract_id]
        if contract.thinking.get("version") != "relay-thinking/2":
            raise DeclarationError("启用供应缺少新版思考映射: " + sid)
        validate_projection(contract.thinking, connections[supply.connection_id].protocol)
        if sid not in targets:
            connection = connections[supply.connection_id]
            targets[sid] = {
                "sheet": "思考合同配置",
                "row": extra_thinking[supply.capability_contract_id]["_row"],
                "model": supply.model_pattern,
                "channel": connection.channel_id,
                "connection_id": connection.connection_id,
                "channel_id": connection.channel_id,
                "protocol": connection.protocol,
                "endpoint": connection.rest_base_url or connection.base_url,
            }

    for s in supplies.values():
        if not s.supply_group_id:
            continue
        c = connections[s.connection_id]
        scope = (
            s.provider,
            s.model_pattern,
            s.deployment_id,
            c.channel_id,
            c.account_id,
            c.project_id,
            c.region,
            stable_hash(dict(s.quota)),
        )
        old = group_scopes.setdefault(s.supply_group_id, scope)
        if old != scope:
            raise DeclarationError("供应组不能跨模型、部署、渠道、账号、项目、区域或准入预算作用域")

    metadata = {
        "source": "excel-auto",
        "compiler_version": COMPILER_VERSION,
        "workbook_sha256": sha256(content).hexdigest(),
        "configuration_hash": stable_hash([sha256(content).hexdigest(), COMPILER_VERSION, settings.deployment_id]),
        "managed_model_groups": list(groups.values()),
    }
    plane = ModelControlPlane(
        revision="excel-" + metadata["configuration_hash"][:20],
        connections=connections.values(),
        capability_contracts=contracts.values(),
        protocol_profiles=profiles.values(),
        cache_policies=policies.values(),
        continuation_policies=continuation_policies.values(),
        offerings=supplies.values(),
        release_metadata=metadata,
    )
    return plane, targets
