"""Evidence from a declared first-party connection and the exact emitted request.

This is protocol evidence, not an independent billing receipt or a provider-signed
attestation. Invalid/truncated/repaired output never confirms native constraints.
"""
import json
from urllib.parse import urlsplit
from jsonschema import validate

def native_response_facts(data,payload,context,connection,observed):
    conn_meta=(getattr(getattr(connection,'spec',None),'metadata',None) or {})
    prof_meta=(context.snapshot.get('protocol_profile') or {}).get('metadata') or {}
    evidence_mode=conn_meta.get('evidence_source_mode') or prof_meta.get('evidence_source_mode','gateway_headers')
    if evidence_mode!='first_party_native_payload': return observed
    auth=context.snapshot.get('execution_authorization') or {}
    if auth.get('evidence_source_mode')!='first_party_native_payload': return observed
    host=urlsplit(connection.rest_base).hostname
    allowed_hosts=conn_meta.get('allowed_hosts') or prof_meta.get('allowed_hosts') or list(connection.allowed_hosts())
    affinity=conn_meta.get('affinity_policy') if 'affinity_policy' in conn_meta else prof_meta.get('affinity_policy',{})
    if host not in allowed_hosts or (affinity or {}).get('enabled'):
        return observed
    result={**observed,'evidence_source_mode':'first_party_native_payload','native_constraint_enforced':None}
    if observed.get('protocol') == 'gemini_interactions':
        if observed.get("native_constraint_enforced") is False:
            result["native_constraint_enforced"] = False
        return _interaction_facts(data, payload, context, result)
    if observed.get('protocol') == 'responses':
        if observed.get("native_constraint_enforced") is False:
            result["native_constraint_enforced"] = False
        return _responses_facts(data, payload, context, result)
    model=data.get('modelVersion')
    if not isinstance(model,str) or not model.strip(): return result
    result['actual_model']=model
    # official_direct records connection provenance; it makes no price/free claim.
    if isinstance(data.get('usageMetadata'),dict): result['billing_tier']='official_direct'
    candidates=data.get('candidates')
    if not isinstance(candidates,list) or not candidates or not isinstance(candidates[0],dict):return result
    first=candidates[0]
    if observed.get('native_constraint_enforced') is False or observed.get('protocol_downgraded') is True:
        result['native_constraint_enforced']=False
        return result
    generation=payload.get('generationConfig') or {}
    schema=generation.get('responseSchema') or generation.get('responseJsonSchema')
    if first.get('finishReason')!='STOP' or generation.get('responseMimeType')!='application/json' or not isinstance(schema,dict) or not schema or observed.get('json_repaired') is True:
        return result
    text=''.join(p.get('text','') for p in (first.get('content') or {}).get('parts',[]) if not p.get('thought'))
    try:
        parsed=json.loads(text)
        validate(parsed,schema)
        original=(context.snapshot.get('structured_output') or {}).get('schema')
        if original:validate(parsed,original)
    except Exception:return result
    result.update(native_constraint_enforced=True,json_repaired=False,
        native_evidence_basis='sealed_schema_request+normal_finish+valid_raw_json')
    return result


def _interaction_facts(data, payload, context, result):
    model = data.get("model")
    if isinstance(model, str) and model.strip():
        result["actual_model"] = model
        if isinstance(data.get("usage"), dict):
            result["billing_tier"] = "official_direct"
    if result.get("native_constraint_enforced") is False or result.get("protocol_downgraded") is True or result.get("json_repaired") is True:
        return result
    response_format = payload.get("response_format")
    if (data.get("status") != "completed" or not isinstance(response_format, dict)
            or response_format.get("type") != "text"
            or response_format.get("mime_type") != "application/json"):
        return result
    schema = response_format.get("schema")
    if not isinstance(schema, dict) or not schema.get("type"):
        return result
    from app.protocol_adapters.profiles.gemini_interactions import extract_interactions_text
    text = extract_interactions_text(data)
    try:
        parsed = json.loads(text)
        validate(parsed, schema)
        original = (context.snapshot.get("structured_output") or {}).get("schema")
        if original:
            validate(parsed, original)
    except Exception:
        return result
    result.update(native_constraint_enforced=True, json_repaired=False,
                  native_evidence_basis="sealed_schema_request+completed_interaction+valid_raw_json")
    return result


def _responses_facts(data, payload, context, result):
    model = data.get("model")
    if isinstance(model, str) and model.strip():
        result["actual_model"] = model
        if isinstance(data.get("usage"), dict):
            result["billing_tier"] = "official_direct"
    if result.get("native_constraint_enforced") is False or result.get("protocol_downgraded") is True or result.get("json_repaired") is True:
        return result
    from app.protocol_adapters.wire_projection.responses_wire import (
        extract_responses_request_tools,
        observe_responses_outcome,
    )
    request_tools = extract_responses_request_tools(context.snapshot, payload=payload)
    outcome = observe_responses_outcome(data, request_tools=request_tools)
    if outcome.get("completion") != "completed" or outcome.get("pending_client_tool"):
        return result
    text_cfg = payload.get("text")
    fmt = text_cfg.get("format") if isinstance(text_cfg, dict) else None
    if not isinstance(fmt, dict) or fmt.get("type") != "json_schema":
        return result
    schema = fmt.get("schema")
    if not isinstance(schema, dict) or not schema:
        return result
    from app.protocol_adapters.profiles.openai_compatible import OpenAICompatibleResponsesProvider
    text = OpenAICompatibleResponsesProvider.extract_visible_text(data)
    try:
        parsed = json.loads(text)
        validate(parsed, schema)
        original = (context.snapshot.get("structured_output") or {}).get("schema")
        if original:
            validate(parsed, original)
    except Exception:
        return result
    result.update(native_constraint_enforced=True, json_repaired=False,
                  native_evidence_basis="sealed_schema_request+completed_response+valid_raw_json")
    return result
