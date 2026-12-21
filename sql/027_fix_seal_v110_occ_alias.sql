-- Model Relay 11.3.1. Forward-only migration after 026_anchor_ttl_and_gc_closure.sql.
-- Fixes PostgreSQL 42702 ("column reference \"occ\" is ambiguous") inside
-- public.seal_materials_and_dispatch_v110 by renaming the 3 FROM-subquery table
-- aliases that collided with the declared PL/pgSQL variable `occ jsonb`.
-- Preserves 100% of sql/026 semantics (security definer, search_path, MATERIAL_RETIRING
-- gate, inline_data strip, lock ordering, pin inserts, and composite sha256 verification).
begin;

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
  v_diagnostic jsonb;
  v_remaining_ttl integer;
  v_parent_id text;
  v_state_failure text;
  v_expected_visual_count integer;
  v_actual_visual_count integer;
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

  for occ in select value from jsonb_array_elements(p_material_occurrences) loop
    if occ->>'source_request_id' is distinct from req::text
       or (occ->>'part_index')::integer is distinct from i
       or coalesce(occ->>'part_digest', '') !~ '^[0-9a-f]{64}$' then
      raise exception 'CURRENT_TURN_MATERIAL_BINDING_MISMATCH';
    end if;

    v_parent_id := nullif(occ->>'logical_parent_material_id', '');
    if v_parent_id is not null then
      if coalesce(occ->>'composite_parent_sha256', '') = '' then
        raise exception 'CURRENT_TURN_MATERIAL_BINDING_MISMATCH';
      end if;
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

    if snap is null or not ((occ->'binding') @> (snap - 'inline_data')) then
      raise exception 'CURRENT_TURN_MATERIAL_BINDING_MISMATCH';
    end if;

    i := i + 1;
  end loop;

  if r.material_placement_plan->>'context_policy' in ('explicit', 'session_materials_only')
     and jsonb_array_length(p_historical_bindings) <> 0 then
    raise exception 'HIDDEN_HISTORY_MATERIAL_PIN';
  end if;

  for occ in select value from jsonb_array_elements(r.material_placement_plan->'verified_history_occurrences')
    where coalesce(r.material_placement_plan->>'context_policy', 'conversation') = 'conversation'
      and coalesce((r.material_placement_plan->>'history_reuse_enabled')::boolean, true) = true
  loop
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

  perform 1 from public.relay_materials
   where id in (
     select x->>'material_id' from jsonb_array_elements(pins) x
     union
     select eid from jsonb_array_elements_text(eff_ids) eid
   )
   order by id
   for update;

  perform 1 from public.provider_material_bindings
   where id::text in (
     select nullif(x->>'provider_binding_id', '')
       from jsonb_array_elements(pins) x
      where nullif(x->>'provider_binding_id', '') is not null
   )
   order by id
   for update;

  for v_parent_id in select eid from jsonb_array_elements_text(eff_ids) eid loop
    select * into parent_m from public.relay_materials where id = v_parent_id;
    if found and parent_m.status = 'retiring' then
      raise exception 'MATERIAL_RETIRING';
    end if;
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
      if exists (
        select 1 from jsonb_array_elements(p_material_occurrences) as occ_row(val)
         where nullif(occ_row.val->>'logical_parent_material_id', '') is null
           and occ_row.val->>'material_id' = v_parent_id
      ) then
        raise exception 'CURRENT_TURN_MATERIAL_BINDING_MISMATCH';
      end if;
      v_expected_visual_count := jsonb_array_length(
        coalesce(
          nullif(parent_m.referenced_visual_material_ids, '[]'::jsonb),
          parent_m.metadata->'_relay_material_data_plane'->'visual_material_ids',
          '[]'::jsonb
        )
      );
      if v_expected_visual_count > 0 then
        select count(*) into v_actual_visual_count
          from jsonb_array_elements(p_material_occurrences) as occ_row(val)
         where occ_row.val->>'logical_parent_material_id' = v_parent_id;
        if v_actual_visual_count < 1 then
          raise exception 'CURRENT_TURN_MATERIAL_BINDING_MISMATCH';
        end if;
      end if;
    else
      if not exists (
        select 1 from jsonb_array_elements(p_material_occurrences) as occ_row(val)
         where nullif(occ_row.val->>'logical_parent_material_id', '') is null
           and occ_row.val->>'material_id' = v_parent_id
      ) then
        raise exception 'CURRENT_TURN_MATERIAL_BINDING_MISMATCH';
      end if;
    end if;
  end loop;

  for occ in select value from jsonb_array_elements(p_material_occurrences) loop
    v_parent_id := nullif(occ->>'logical_parent_material_id', '');
    if v_parent_id is not null then
      select * into parent_m from public.relay_materials where id = v_parent_id;
      if not found or parent_m.sha256 is distinct from occ->>'composite_parent_sha256' then
        raise exception 'MATERIAL_BINDING_SCOPE_MISMATCH';
      end if;
    end if;
  end loop;

  for item in select value from jsonb_array_elements(pins) loop
    select * into m from public.relay_materials where id = item->>'material_id';
    if found and m.status = 'retiring' then
      raise exception 'MATERIAL_RETIRING';
    end if;
    if not found or m.tenant_id <> r.tenant_id or m.conversation_hash <> r.conversation_hash
       or m.sha256 is distinct from item->>'content_sha256'
       or m.status in ('deleted', 'failed', 'reupload_required')
       or item->>'connection_id' is distinct from r.connection_id
       or item->>'account_scope_hash' is distinct from r.material_placement_plan->'identity'->>'account_scope_id' then
      raise exception 'MATERIAL_BINDING_SCOPE_MISMATCH';
    end if;

    if item->>'representation' is distinct from 'gemini_inline_data' then
      select * into b from public.provider_material_bindings
       where id = nullif(item->>'provider_binding_id', '')::uuid;

      v_remaining_ttl := null;
      if found and b.expires_at is not null then
        v_remaining_ttl := floor(extract(epoch from (b.expires_at - clock_timestamp())))::integer;
      end if;
      v_diagnostic := jsonb_build_object(
        'request_id', req::text,
        'session_id', r.session_id::text,
        'material_id', item->>'material_id',
        'connection_id', r.connection_id,
        'expected_generation', nullif(item->>'binding_generation', '')::bigint,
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
      elsif b.generation is distinct from nullif(item->>'binding_generation', '')::bigint then
        raise exception 'HISTORICAL_MATERIAL_BINDING_EXPIRED'
          using detail = (v_diagnostic || jsonb_build_object('validation_failure_reason', 'BINDING_GENERATION_MISMATCH'))::text;
      elsif b.representation is distinct from item->>'representation' then
        raise exception 'HISTORICAL_MATERIAL_BINDING_EXPIRED'
          using detail = (v_diagnostic || jsonb_build_object('validation_failure_reason', 'BINDING_REPRESENTATION_MISMATCH'))::text;
      end if;

      v_state_failure := public.provider_material_binding_state_failure_v891(b.state, b.processing_state);
      if v_state_failure is not null then
        raise exception 'HISTORICAL_MATERIAL_BINDING_EXPIRED'
          using detail = (v_diagnostic || jsonb_build_object('validation_failure_reason', v_state_failure))::text;
      elsif b.expires_at is null or b.expires_at <= clock_timestamp() + make_interval(secs => p_safety_seconds) then
        raise exception 'HISTORICAL_MATERIAL_BINDING_EXPIRED'
          using detail = (v_diagnostic || jsonb_build_object('validation_failure_reason', 'BINDING_TTL_INSUFFICIENT'))::text;
      elsif coalesce(b.external_uri, b.file_uri) is distinct from item->>'external_uri' then
        raise exception 'HISTORICAL_MATERIAL_BINDING_EXPIRED'
          using detail = (v_diagnostic || jsonb_build_object('validation_failure_reason', 'BINDING_URI_MISMATCH'))::text;
      end if;
    end if;
  end loop;

  for item in select value from jsonb_array_elements(pins) loop
    insert into public.relay_material_pins(
      request_id, binding_key, material_id, provider_binding_id,
      binding_generation, binding_snapshot, status
    ) values (
      req,
      (item->>'material_id') || ':' || coalesce(nullif(item->>'binding_generation', ''), '0') || ':' || coalesce(nullif(item->>'provider_binding_id', ''), 'inline'),
      item->>'material_id',
      nullif(item->>'provider_binding_id', '')::uuid,
      coalesce(nullif(item->>'binding_generation', '')::bigint, 0),
      item,
      'active'
    )
    on conflict(request_id, binding_key) do update
      set status = 'active', released_at = null;
  end loop;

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
    p_request_id => req,
    p_binding_version => (p_args->>'p_binding_version')::integer,
    p_binding_hash => (p_args->>'p_binding_hash')::text,
    p_payload_hash => (p_args->>'p_payload_hash')::text,
    p_fence_owner => owner,
    p_fence_epoch => epoch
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

revoke all on function
  public.seal_materials_and_dispatch_v110(jsonb, jsonb, jsonb, integer)
  from public, anon, authenticated;

grant execute on function
  public.seal_materials_and_dispatch_v110(jsonb, jsonb, jsonb, integer)
  to service_role;

notify pgrst, 'reload schema';
commit;
