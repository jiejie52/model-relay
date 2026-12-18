-- Model Relay 11.0.0. Apply after 022_material_data_plane.sql.
-- Additive material-placement/3 RPCs supporting composite multimodal sequences.
-- All v89/v91 RPCs for material-placement/2 remain strictly untouched.
begin;

create or replace function public.accept_relay_request_v110(p_args jsonb)
returns setof public.relay_requests
language plpgsql security definer set search_path = public as $$
declare
  r public.relay_requests%rowtype;
  s public.relay_sessions%rowtype;
  p jsonb;
begin
  p := p_args->'p_metadata'->'_relay_material_placement';
  if p->>'contract_version' is distinct from 'material-placement/3' then
    raise exception 'MATERIAL_PLACEMENT_CONTRACT_INVALID';
  end if;

  if p_args ? 'p_route_pin' then
    select * into r from public.accept_relay_request_v66(
      p_session_id => (p_args->>'p_session_id')::uuid,
      p_request_id => (p_args->>'p_request_id')::uuid,
      p_tenant_id => (p_args->>'p_tenant_id')::text,
      p_conversation_hash => (p_args->>'p_conversation_hash')::text,
      p_idempotency_key => (p_args->>'p_idempotency_key')::text,
      p_request_hash => (p_args->>'p_request_hash')::text,
      p_caller_intent_hash => (p_args->>'p_caller_intent_hash')::text,
      p_request_identity_version => (p_args->>'p_request_identity_version')::text,
      p_execution_mode => (p_args->>'p_execution_mode')::text,
      p_request_object_id => (p_args->>'p_request_object_id')::text,
      p_context_plan_object_id => (p_args->>'p_context_plan_object_id')::text,
      p_context_plan_hash => (p_args->>'p_context_plan_hash')::text,
      p_cache_plan_object_id => (p_args->>'p_cache_plan_object_id')::text,
      p_cache_plan_hash => (p_args->>'p_cache_plan_hash')::text,
      p_cache_resolution_status => (p_args->>'p_cache_resolution_status')::text,
      p_provider => (p_args->>'p_provider')::text,
      p_connection_id => (p_args->>'p_connection_id')::text,
      p_model => (p_args->>'p_model')::text,
      p_execution_pool => (p_args->>'p_execution_pool')::text,
      p_expected_history_version => (p_args->>'p_expected_history_version')::bigint,
      p_metadata => p_args->'p_metadata',
      p_job_id => (p_args->>'p_job_id')::uuid,
      p_job_expires_at => (p_args->>'p_job_expires_at')::timestamptz,
      p_route_pin => p_args->'p_route_pin'
    );
  else
    select * into r from public.accept_relay_request_v3(
      p_session_id => (p_args->>'p_session_id')::uuid,
      p_request_id => (p_args->>'p_request_id')::uuid,
      p_tenant_id => (p_args->>'p_tenant_id')::text,
      p_conversation_hash => (p_args->>'p_conversation_hash')::text,
      p_idempotency_key => (p_args->>'p_idempotency_key')::text,
      p_request_hash => (p_args->>'p_request_hash')::text,
      p_caller_intent_hash => (p_args->>'p_caller_intent_hash')::text,
      p_request_identity_version => (p_args->>'p_request_identity_version')::text,
      p_execution_mode => (p_args->>'p_execution_mode')::text,
      p_request_object_id => (p_args->>'p_request_object_id')::text,
      p_context_plan_object_id => (p_args->>'p_context_plan_object_id')::text,
      p_context_plan_hash => (p_args->>'p_context_plan_hash')::text,
      p_cache_plan_object_id => (p_args->>'p_cache_plan_object_id')::text,
      p_cache_plan_hash => (p_args->>'p_cache_plan_hash')::text,
      p_cache_resolution_status => (p_args->>'p_cache_resolution_status')::text,
      p_provider => (p_args->>'p_provider')::text,
      p_connection_id => (p_args->>'p_connection_id')::text,
      p_model => (p_args->>'p_model')::text,
      p_execution_pool => (p_args->>'p_execution_pool')::text,
      p_expected_history_version => (p_args->>'p_expected_history_version')::bigint,
      p_metadata => p_args->'p_metadata',
      p_job_id => (p_args->>'p_job_id')::uuid,
      p_job_expires_at => (p_args->>'p_job_expires_at')::timestamptz
    );
  end if;

  if r.id is null then
    raise exception 'REQUEST_ACCEPT_FAILED';
  end if;
  if r.id::text is distinct from p_args->>'p_request_id' then
    return next r;
    return;
  end if;

  select * into s from public.relay_sessions where id = r.session_id for update;
  if p->'identity'->>'session_id' is distinct from s.id::text
     or p->'identity'->>'connection_id' is distinct from s.connection_id
     or p->'identity'->>'account_scope_id' is distinct from s.metadata->'_relay_route'->>'account_scope_id'
     or p->'identity'->>'connection_spec_hash' is distinct from s.metadata->'_relay_route'->>'connection_spec_hash'
     or (p->>'history_version')::bigint is distinct from s.history_version
     or p->'verified_history_occurrences' is distinct from s.committed_material_ledger then
    raise exception 'MATERIAL_PLACEMENT_CONTEXT_MISMATCH';
  end if;

  update public.relay_requests
     set placement_contract_version = 'material-placement/3',
         material_placement_plan = p,
         material_placement_summary = jsonb_build_object(
           'plan_digest', p->>'plan_digest',
           'current_count', jsonb_array_length(p->'current_effective_material_ids'),
           'historical_count', jsonb_array_length(p->'verified_history_occurrences')
         )
   where id = r.id
  returning * into r;

  return next r;
end;
$$;

create or replace function public.seal_materials_and_dispatch_v110(
  p_args jsonb,
  p_material_occurrences jsonb,
  p_historical_bindings jsonb,
  p_safety_seconds integer
) returns boolean
language plpgsql security definer set search_path = public as $$
declare
  r public.relay_requests%rowtype;
  b public.provider_material_bindings%rowtype;
  m public.relay_materials%rowtype;
  parent_m public.relay_materials%rowtype;
  item jsonb;
  occ jsonb;
  snap jsonb;
  pins jsonb;
  eff_ids jsonb;
  req uuid := (p_args->>'p_request_id')::uuid;
  owner text := p_args->>'p_fence_owner';
  epoch bigint := (p_args->>'p_fence_epoch')::bigint;
  i integer := 0;
  valid boolean;
  v_now timestamptz := clock_timestamp();
  v_diagnostic jsonb;
  v_remaining_ttl integer;
  v_parent_id text;
begin
  if not public.validate_request_execution_fence_v71(req, owner, epoch, array['not_sent']) then
    return false;
  end if;

  select * into r from public.relay_requests where id = req for update;
  eff_ids := coalesce(r.material_placement_plan->'current_effective_material_ids', '[]'::jsonb);

  if r.placement_contract_version is distinct from 'material-placement/3'
     or jsonb_typeof(p_material_occurrences) is distinct from 'array'
     or jsonb_typeof(p_historical_bindings) is distinct from 'array'
     or jsonb_typeof(r.material_binding_snapshot) is distinct from 'array'
     or p_safety_seconds is null or p_safety_seconds < 30 or p_safety_seconds > 3600
     or p_safety_seconds is distinct from (r.material_placement_plan->>'binding_safety_seconds')::integer then
    raise exception 'MATERIAL_PLACEMENT_CONTRACT_INVALID';
  end if;

  -- Every effective flat material and every expanded composite visual child must match frozen snapshots.
  for occ in select value from jsonb_array_elements(p_material_occurrences) loop
    if occ->>'source_request_id' is distinct from req::text
       or (occ->>'part_index')::integer is distinct from i then
      raise exception 'CURRENT_TURN_MATERIAL_BINDING_MISMATCH';
    end if;

    v_parent_id := nullif(occ->>'logical_parent_material_id', '');
    if v_parent_id is not null then
      if not exists (
        select 1 from jsonb_array_elements_text(eff_ids) eid where eid = v_parent_id
      ) then
        raise exception 'CURRENT_TURN_MATERIAL_BINDING_MISMATCH';
      end if;
      if not exists (
        select 1 from public.relay_material_lineage l
         where l.child_material_id = occ->>'material_id'
           and l.parent_material_id = v_parent_id
           and l.relation = 'composite_child'
      ) then
        raise exception 'CURRENT_TURN_MATERIAL_BINDING_MISMATCH';
      end if;
    else
      if not exists (
        select 1 from jsonb_array_elements_text(eff_ids) eid where eid = (occ->>'material_id')
      ) then
        raise exception 'CURRENT_TURN_MATERIAL_BINDING_MISMATCH';
      end if;
    end if;

    select value into snap
      from jsonb_array_elements(r.material_binding_snapshot)
     where value->>'material_id' = occ->>'material_id'
     limit 1;

    if snap is null or not ((occ->'binding') @> snap) then
      raise exception 'CURRENT_TURN_MATERIAL_BINDING_MISMATCH';
    end if;

    i := i + 1;
  end loop;

  for occ in select value from jsonb_array_elements(r.material_placement_plan->'verified_history_occurrences') loop
    if not exists (
      select 1 from jsonb_array_elements(p_historical_bindings) x
       where x->>'material_id' = occ->>'material_id'
         and x->>'binding_generation' = occ->>'binding_generation'
         and (x->>'external_uri') is not distinct from (occ->'binding'->>'external_uri')
    ) then
      raise exception 'HISTORICAL_MATERIAL_UNPINNED';
    end if;
  end loop;

  pins := coalesce(p_historical_bindings, '[]'::jsonb)
       || coalesce((select jsonb_agg(x->'binding') from jsonb_array_elements(p_material_occurrences) x), '[]'::jsonb);

  -- Lock all effective parents, bound children, historical materials, and bindings in deterministic order.
  perform 1 from public.relay_materials
   where id in (
     select x->>'material_id' from jsonb_array_elements(pins) x
     union
     select eid from jsonb_array_elements_text(eff_ids) eid
   )
   order by id
   for update;

  perform 1 from public.provider_material_bindings
   where id::text in (select x->>'provider_binding_id' from jsonb_array_elements(pins) x)
   order by id
   for update;

  -- Verify all composite parent materials are ready and unbroken.
  for v_parent_id in select eid from jsonb_array_elements_text(eff_ids) eid loop
    select * into parent_m from public.relay_materials where id = v_parent_id;
    if not found
       or parent_m.tenant_id <> r.tenant_id
       or parent_m.conversation_hash <> r.conversation_hash
       or parent_m.status in ('deleted', 'failed', 'reupload_required') then
      raise exception 'MATERIAL_BINDING_SCOPE_MISMATCH';
    end if;
    if parent_m.material_kind = 'source_document' then
      raise exception 'MATERIAL_BINDING_SCOPE_MISMATCH';
    end if;
    if parent_m.material_kind = 'multimodal_sequence' then
      if parent_m.composite_object_id is null then
        raise exception 'MATERIAL_BINDING_SCOPE_MISMATCH';
      end if;
    else
      if not exists (
        select 1 from jsonb_array_elements(p_material_occurrences) occ
         where nullif(occ->>'logical_parent_material_id', '') is null
           and occ->>'material_id' = v_parent_id
      ) then
        raise exception 'CURRENT_TURN_MATERIAL_BINDING_MISMATCH';
      end if;
    end if;
  end loop;

  -- Verify composite_parent_sha256 for any composite child occurrences.
  for occ in select value from jsonb_array_elements(p_material_occurrences) loop
    v_parent_id := nullif(occ->>'logical_parent_material_id', '');
    if v_parent_id is not null and nullif(occ->>'composite_parent_sha256', '') is not null then
      select * into parent_m from public.relay_materials where id = v_parent_id;
      if parent_m.sha256 is distinct from occ->>'composite_parent_sha256' then
        raise exception 'MATERIAL_BINDING_SCOPE_MISMATCH';
      end if;
    end if;
  end loop;

  for item in select value from jsonb_array_elements(pins) loop
    select * into m from public.relay_materials where id = item->>'material_id';
    if not found or m.tenant_id <> r.tenant_id or m.conversation_hash <> r.conversation_hash
       or m.sha256 is distinct from item->>'content_sha256'
       or m.status in ('deleted', 'failed', 'reupload_required')
       or item->>'connection_id' is distinct from r.connection_id
       or item->>'account_scope_hash' is distinct from r.material_placement_plan->'identity'->>'account_scope_id' then
      raise exception 'MATERIAL_BINDING_SCOPE_MISMATCH';
    end if;

    if item->>'representation' <> 'gemini_inline_data' then
      select * into b from public.provider_material_bindings
       where id::text = item->>'provider_binding_id';

      v_remaining_ttl := null;
      if found and b.expires_at is not null then
        v_remaining_ttl := floor(extract(epoch from (b.expires_at - v_now)))::integer;
      end if;
      v_diagnostic := jsonb_build_object(
        'request_id', req::text,
        'session_id', r.session_id::text,
        'material_id', item->>'material_id',
        'connection_id', r.connection_id,
        'expected_generation', (item->>'binding_generation')::bigint,
        'actual_generation', case when found then b.generation else null end,
        'binding_state', case when found then b.state else 'missing' end,
        'processing_state', case when found then b.processing_state else null end,
        'remaining_ttl_seconds', v_remaining_ttl,
        'failure_stage', 'atomic_dispatch_seal_sql'
      );

      if not found then
        raise exception 'HISTORICAL_MATERIAL_BINDING_EXPIRED'
          using detail = (v_diagnostic || jsonb_build_object('validation_failure_reason', 'BINDING_ROW_MISSING'))::text;
      elsif b.material_id <> m.id or b.connection_id <> r.connection_id then
        raise exception 'HISTORICAL_MATERIAL_BINDING_EXPIRED'
          using detail = (v_diagnostic || jsonb_build_object('validation_failure_reason', 'BINDING_IDENTITY_MISMATCH'))::text;
      elsif b.account_scope_hash is distinct from item->>'account_scope_hash' then
        raise exception 'HISTORICAL_MATERIAL_BINDING_EXPIRED'
          using detail = (v_diagnostic || jsonb_build_object('validation_failure_reason', 'BINDING_ACCOUNT_SCOPE_MISMATCH'))::text;
      elsif b.generation is distinct from (item->>'binding_generation')::bigint then
        raise exception 'HISTORICAL_MATERIAL_BINDING_EXPIRED'
          using detail = (v_diagnostic || jsonb_build_object('validation_failure_reason', 'BINDING_GENERATION_MISMATCH'))::text;
      elsif b.representation is distinct from item->>'representation' then
        raise exception 'HISTORICAL_MATERIAL_BINDING_EXPIRED'
          using detail = (v_diagnostic || jsonb_build_object('validation_failure_reason', 'BINDING_REPRESENTATION_MISMATCH'))::text;
      elsif b.state not in ('ready', 'ready_provider', 'active') then
        raise exception 'HISTORICAL_MATERIAL_BINDING_EXPIRED'
          using detail = (v_diagnostic || jsonb_build_object('validation_failure_reason', 'BINDING_STATE_INVALID'))::text;
      elsif b.expires_at is null or b.expires_at <= v_now + make_interval(secs => p_safety_seconds) then
        raise exception 'HISTORICAL_MATERIAL_BINDING_EXPIRED'
          using detail = (v_diagnostic || jsonb_build_object('validation_failure_reason', 'BINDING_TTL_INSUFFICIENT'))::text;
      elsif coalesce(b.external_uri, b.file_uri) is distinct from item->>'external_uri' then
        raise exception 'HISTORICAL_MATERIAL_BINDING_EXPIRED'
          using detail = (v_diagnostic || jsonb_build_object('validation_failure_reason', 'BINDING_URI_MISMATCH'))::text;
      end if;
    end if;
  end loop;

  -- Pin all child and historical bindings.
  for item in select value from jsonb_array_elements(pins) loop
    insert into public.relay_material_pins(
      request_id, binding_key, material_id, provider_binding_id,
      binding_generation, binding_snapshot, status
    ) values (
      req,
      (item->>'material_id') || ':' || (item->>'binding_generation') || ':' || coalesce(item->>'provider_binding_id', 'inline'),
      item->>'material_id',
      nullif(item->>'provider_binding_id', '')::uuid,
      (item->>'binding_generation')::bigint,
      item,
      'active'
    )
    on conflict(request_id, binding_key) do update
      set status = 'active', released_at = null;
  end loop;

  -- Pin any composite parent materials so protect_pinned_material_v89 protects parents during dispatch.
  for v_parent_id in select eid from jsonb_array_elements_text(eff_ids) eid loop
    select * into parent_m from public.relay_materials where id = v_parent_id;
    if parent_m.material_kind = 'multimodal_sequence' then
      insert into public.relay_material_pins(
        request_id, binding_key, material_id, provider_binding_id,
        binding_generation, binding_snapshot, status
      ) values (
        req,
        v_parent_id || ':composite_parent',
        v_parent_id,
        null,
        0,
        jsonb_build_object('material_id', v_parent_id, 'kind', 'multimodal_sequence', 'sha256', parent_m.sha256),
        'active'
      )
      on conflict(request_id, binding_key) do update
        set status = 'active', released_at = null;
    end if;
  end loop;

  valid := public.seal_cache_and_dispatch_v3(
    p_request_id => (p_args->>'p_request_id')::uuid,
    p_binding_version => (p_args->>'p_binding_version')::integer,
    p_binding_hash => (p_args->>'p_binding_hash')::text,
    p_payload_hash => (p_args->>'p_payload_hash')::text,
    p_fence_owner => (p_args->>'p_fence_owner')::text,
    p_fence_epoch => (p_args->>'p_fence_epoch')::bigint
  );
  if not valid then
    raise exception 'MATERIAL_DISPATCH_SEAL_REJECTED';
  end if;

  update public.relay_requests
     set material_seal_occurrences = p_material_occurrences
   where id = req;

  if not public.validate_request_execution_fence_v71(req, owner, epoch, array['dispatch_started']) then
    raise exception 'EXECUTION_FENCE_LOST';
  end if;
  return true;
end;
$$;

create or replace function public.complete_material_request_v110(
  p_args jsonb,
  p_material_occurrences jsonb
) returns boolean
language plpgsql security definer set search_path = public as $$
declare
  r public.relay_requests%rowtype;
  s public.relay_sessions%rowtype;
  occ jsonb;
  i integer := 0;
  valid boolean;
begin
  if not public.validate_request_execution_fence_v71(
    (p_args->>'p_request_id')::uuid,
    p_args->>'p_fence_owner',
    (p_args->>'p_fence_epoch')::bigint,
    array['result_stored']
  ) then
    return false;
  end if;

  select * into r from public.relay_requests where id = (p_args->>'p_request_id')::uuid for update;
  select * into s from public.relay_sessions where id = r.session_id for update;

  if r.placement_contract_version is distinct from 'material-placement/3'
     or r.material_seal_occurrences is null
     or jsonb_typeof(p_material_occurrences) is distinct from 'array'
     or jsonb_array_length(p_material_occurrences) <> jsonb_array_length(r.material_seal_occurrences)
     or s.committed_material_ledger is distinct from r.material_placement_plan->'verified_history_occurrences' then
    raise exception 'MATERIAL_OCCURRENCE_ARCHIVE_INVALID';
  end if;

  for occ in select value from jsonb_array_elements(p_material_occurrences) loop
    if (occ - 'history_version' - 'transport_history_hash') is distinct from r.material_seal_occurrences->i
       or (occ->>'history_version')::bigint is distinct from r.expected_history_version + 1
       or occ->>'transport_history_hash' !~ '^[0-9a-f]{64}$' then
      raise exception 'MATERIAL_OCCURRENCE_ARCHIVE_INVALID';
    end if;
    i := i + 1;
  end loop;

  valid := public.complete_relay_request_v66(
    p_request_id => (p_args->>'p_request_id')::uuid,
    p_session_id => (p_args->>'p_session_id')::uuid,
    p_expected_history_version => (p_args->>'p_expected_history_version')::bigint,
    p_history_object_id => (p_args->>'p_history_object_id')::text,
    p_result_object_id => (p_args->>'p_result_object_id')::text,
    p_output_object_id => (p_args->>'p_output_object_id')::text,
    p_compact_result => p_args->'p_compact_result',
    p_provider_response_id => (p_args->>'p_provider_response_id')::text,
    p_fence_owner => (p_args->>'p_fence_owner')::text,
    p_fence_epoch => (p_args->>'p_fence_epoch')::bigint
  );
  if not valid then
    raise exception 'MATERIAL_COMMIT_FENCE_REJECTED';
  end if;

  update public.relay_sessions
     set committed_material_ledger = committed_material_ledger || p_material_occurrences
   where id = r.session_id;
  return true;
end;
$$;

create or replace function public.seal_continuation_context_v110(
  p_args jsonb,
  p_material_occurrences jsonb,
  p_historical_bindings jsonb,
  p_safety_seconds integer,
  p_continuation_binding jsonb,
  p_anchor_safety_seconds integer
) returns boolean
language plpgsql security definer set search_path = public as $$
declare
  r public.relay_requests%rowtype;
  s public.relay_sessions%rowtype;
  a public.relay_continuation_anchors%rowtype;
  req uuid := (p_args->>'p_request_id')::uuid;
  parent uuid := (p_continuation_binding->>'active_anchor_id')::uuid;
  owner text := p_args->>'p_fence_owner';
  epoch bigint := (p_args->>'p_fence_epoch')::bigint;
  route jsonb;
  topology jsonb;
  mode text := p_continuation_binding->>'effective_mode';
  valid boolean;
begin
  if not public.validate_request_execution_fence_v71(req, owner, epoch, array['not_sent']) then
    return false;
  end if;
  select * into r from public.relay_requests where id = req for update;
  select * into s from public.relay_sessions where id = r.session_id for update;
  route := s.metadata->'_relay_route';
  topology := r.metadata->'_relay_continuation'->'topology';

  if p_continuation_binding->>'schema_version' is distinct from 'relay-continuation-binding/2'
     or mode is null or mode not in ('stateless_full_replay', 'stateful_root_init', 'stateful_anchor_delta')
     or p_anchor_safety_seconds is null or p_anchor_safety_seconds not between 1 and 3600
     or (mode = 'stateful_anchor_delta') is distinct from (parent is not null)
     or (p_continuation_binding->'store_upstream_state') is distinct from to_jsonb(mode <> 'stateless_full_replay')
     or (parent is null and p_continuation_binding->>'upstream_handle' is not null)
     or (mode <> 'stateless_full_replay' and (
       topology->'reusable_on_commit' is distinct from 'true'::jsonb
       or topology->>'context_policy' is distinct from 'conversation'
       or coalesce(topology->>'history_mode', 'cumulative') is distinct from 'cumulative'
       or topology->>'parent_head_fingerprint' is distinct from p_continuation_binding->>'parent_head_fingerprint'
       or s.context_policy is distinct from 'conversation'
       or coalesce(s.history_mode, 'cumulative') is distinct from 'cumulative'
       or coalesce(r.material_placement_plan->>'context_policy', 'conversation') <> 'conversation'
     )) then
    raise exception 'CONTINUATION_BINDING_INVALID';
  end if;

  if parent is not null then
    select * into a from public.relay_continuation_anchors where id = parent for update;
    if not found or a.state <> 'active' or a.source_request_id is null
       or a.expires_at is null or a.expires_at <= clock_timestamp() + make_interval(secs => p_anchor_safety_seconds)
       or a.history_version > r.expected_history_version
       or a.session_id is distinct from s.id or a.tenant_id is distinct from r.tenant_id
       or a.conversation_hash is distinct from r.conversation_hash or a.provider is distinct from r.provider
       or a.connection_id is distinct from r.connection_id
       or a.connection_spec_hash is distinct from route->>'connection_spec_hash'
       or a.account_scope_hash is distinct from route->>'account_scope_id'
       or a.head_fingerprint is distinct from p_continuation_binding->>'parent_head_fingerprint'
       or a.turn_chain_digest is distinct from p_continuation_binding->>'covered_turn_chain_hash'
       or a.turn_chain_digest is distinct from (topology->'turn_prefix_chain'->>(a.covered_turn_count - 1))
       or a.upstream_handle is distinct from p_continuation_binding->>'upstream_handle'
       or a.covered_turn_count is distinct from (p_continuation_binding->>'covered_turn_count')::integer then
      raise exception 'CONTINUATION_PARENT_NO_LONGER_USABLE';
    end if;
    if exists (
      select 1 from jsonb_array_elements(a.covered_material_bindings) ref
      where not exists (
        select 1 from jsonb_array_elements(coalesce(p_historical_bindings, '[]'::jsonb)) binding
        where binding->>'material_id' = ref->>'material_id'
          and binding->>'binding_generation' = ref->>'binding_generation'
          and binding->>'provider_binding_id' is not distinct from ref->>'provider_binding_id'
          and binding->>'external_uri' is not distinct from ref->>'external_uri'
      )
    ) then
      raise exception 'CONTINUATION_PARENT_NO_LONGER_USABLE';
    end if;
  end if;

  if r.placement_contract_version = 'material-placement/3' then
    valid := public.seal_materials_and_dispatch_v110(
      p_args, p_material_occurrences, p_historical_bindings, p_safety_seconds
    );
  elsif r.placement_contract_version = 'material-placement/2' then
    valid := public.seal_materials_and_dispatch_v89(
      p_args, p_material_occurrences, p_historical_bindings, p_safety_seconds
    );
  else
    valid := public.seal_cache_and_dispatch_v3(
      req, (p_args->>'p_binding_version')::integer,
      p_args->>'p_binding_hash', p_args->>'p_payload_hash', owner, epoch
    );
  end if;
  if not valid then
    return false;
  end if;

  if parent is not null then
    if a.expires_at <= clock_timestamp() + make_interval(secs => p_anchor_safety_seconds) then
      raise exception 'CONTINUATION_PARENT_NO_LONGER_USABLE';
    end if;
    insert into public.relay_anchor_pins(request_id, anchor_id, hold_until) values(req, parent, null);
  end if;

  update public.relay_requests set sealed_continuation_binding = p_continuation_binding where id = req;
  if not public.validate_request_execution_fence_v71(req, owner, epoch, array['dispatch_started']) then
    raise exception 'EXECUTION_FENCE_LOST';
  end if;
  return true;
end;
$$;

create or replace function public.complete_continuation_context_v110(
  p_args jsonb,
  p_material_occurrences jsonb,
  p_anchor jsonb
) returns boolean
language plpgsql security definer set search_path = public as $$
declare
  r public.relay_requests%rowtype;
  s public.relay_sessions%rowtype;
  req uuid := (p_args->>'p_request_id')::uuid;
  owner text := p_args->>'p_fence_owner';
  epoch bigint := (p_args->>'p_fence_epoch')::bigint;
  parent uuid := (p_anchor->>'parent_anchor_id')::uuid;
  valid boolean;
begin
  select * into r from public.relay_requests where id = req for update;
  if r.status = 'succeeded' and r.session_id = (p_args->>'p_session_id')::uuid
     and exists (select 1 from public.relay_continuation_anchors where source_request_id = req) then
    return true;
  end if;
  if not public.validate_request_execution_fence_v71(req, owner, epoch, array['result_stored']) then
    return false;
  end if;
  select * into s from public.relay_sessions where id = r.session_id for update;
  if r.session_id is distinct from (p_args->>'p_session_id')::uuid
     or r.sealed_continuation_binding->'store_upstream_state' is distinct from 'true'::jsonb
     or r.sealed_continuation_binding->>'active_anchor_id' is distinct from parent::text
     or r.sealed_continuation_binding->>'parent_head_fingerprint' is distinct from p_anchor->>'head_fingerprint'
     or s.context_policy is distinct from 'conversation'
     or coalesce(s.history_mode, 'cumulative') is distinct from 'cumulative'
     or s.history_version is distinct from r.expected_history_version
     or p_args->>'p_history_object_id' is null
     or nullif(btrim(p_anchor->>'upstream_handle'), '') is null
     or p_anchor->>'upstream_handle' is distinct from r.provider_response_id
     or r.provider_response_id is distinct from p_args->>'p_provider_response_id'
     or (p_anchor->>'covered_turn_count')::integer is distinct from r.expected_history_version + 1
     or p_anchor->>'connection_spec_hash' is distinct from s.metadata->'_relay_route'->>'connection_spec_hash'
     or p_anchor->>'account_scope_hash' is distinct from s.metadata->'_relay_route'->>'account_scope_id'
     or coalesce(p_anchor->>'head_fingerprint', '') !~ '^[0-9a-f]{64}$'
     or coalesce(p_anchor->>'turn_chain_digest', '') !~ '^[0-9a-f]{64}$'
     or jsonb_typeof(p_anchor->'covered_material_bindings') is distinct from 'array'
     or p_anchor->>'expires_at' is null then
    raise exception 'CONTINUATION_ANCHOR_COMMIT_INVALID';
  end if;

  if r.placement_contract_version = 'material-placement/3' then
    valid := public.complete_material_request_v110(p_args, p_material_occurrences);
  elsif r.placement_contract_version = 'material-placement/2' then
    valid := public.complete_material_request_v89(p_args, p_material_occurrences);
  else
    valid := public.complete_relay_request_v66(
      req, s.id, r.expected_history_version,
      p_args->>'p_history_object_id', p_args->>'p_result_object_id', p_args->>'p_output_object_id',
      p_args->'p_compact_result', p_args->>'p_provider_response_id', owner, epoch
    );
  end if;
  if not valid then
    return false;
  end if;

  insert into public.relay_continuation_anchors (
    id, source_request_id, tenant_id, conversation_hash, session_id, parent_anchor_id,
    history_version, head_fingerprint, turn_chain_digest, upstream_handle,
    provider, connection_id, account_scope_hash, connection_spec_hash,
    state, expires_at, covered_turn_count, covered_material_bindings,
    anchor_class, affinity_epoch, protocol, model
  ) values (
    req, req, r.tenant_id, r.conversation_hash, s.id, parent,
    r.expected_history_version + 1, p_anchor->>'head_fingerprint', p_anchor->>'turn_chain_digest', p_anchor->>'upstream_handle',
    r.provider, r.connection_id, p_anchor->>'account_scope_hash', p_anchor->>'connection_spec_hash',
    'active', (p_anchor->>'expires_at')::timestamptz, (p_anchor->>'covered_turn_count')::integer, p_anchor->'covered_material_bindings',
    coalesce(p_anchor->>'anchor_class', 'immutable_tree_anchor'),
    nullif(p_anchor->>'affinity_epoch', '')::bigint,
    coalesce(p_anchor->>'protocol', s.metadata->'_relay_route'->>'protocol'),
    coalesce(p_anchor->>'model', r.model)
  );
  update public.relay_requests set produced_anchor_id = req where id = req;
  return true;
end;
$$;

create or replace function public.release_material_pins_v110()
returns trigger
language plpgsql security definer set search_path = public as $$
begin
  if new.placement_contract_version = 'material-placement/3' then
    if new.provider_dispatch_state = 'committed'
       or (new.status = 'failed' and coalesce((new.error->>'unknown_completion')::boolean, false) = false) then
      update public.relay_material_pins
         set status = 'released', released_at = clock_timestamp()
       where request_id = new.id;
    elsif new.status in ('indeterminate', 'cancelled', 'failed') then
      update public.relay_material_pins
         set status = 'held', released_at = null
       where request_id = new.id and status <> 'released';
    end if;
  end if;
  return new;
end;
$$;

drop trigger if exists release_material_pins_v110 on public.relay_requests;
create trigger release_material_pins_v110
  after update of status, provider_dispatch_state on public.relay_requests
  for each row execute function public.release_material_pins_v110();

revoke all on function
  public.accept_relay_request_v110(jsonb),
  public.seal_materials_and_dispatch_v110(jsonb, jsonb, jsonb, integer),
  public.complete_material_request_v110(jsonb, jsonb),
  public.seal_continuation_context_v110(jsonb, jsonb, jsonb, integer, jsonb, integer),
  public.complete_continuation_context_v110(jsonb, jsonb, jsonb),
  public.release_material_pins_v110()
  from public, anon, authenticated;

grant execute on function
  public.accept_relay_request_v110(jsonb),
  public.seal_materials_and_dispatch_v110(jsonb, jsonb, jsonb, integer),
  public.complete_material_request_v110(jsonb, jsonb),
  public.seal_continuation_context_v110(jsonb, jsonb, jsonb, integer, jsonb, integer),
  public.complete_continuation_context_v110(jsonb, jsonb, jsonb)
  to service_role;

notify pgrst, 'reload schema';
commit;
