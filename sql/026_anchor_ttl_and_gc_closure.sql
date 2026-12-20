-- Model Relay 11.2.0. Forward-only migration after 025_material_queue_and_lifecycle_closure.sql.
-- Addresses continuation anchor TTL clamping/auditability and Material Data Plane GC closure:
--   1. Clamp complete_continuation_context_v110 expires_at against sealed material_seal_occurrences
--      (defense-in-depth, never relaxes) and persist ttl_limited_by metadata.
--   2. Fix lineage dependency direction deadlock in GC via material_has_live_dependent_v1.
--   3. Backfill expires_at on existing data-plane materials missing expiry with a 7-day grace window.
--   4. Add extend_material_leases_v1 (updates expires_at only; does not trigger protect_pinned_material_v89).
--   5. Raise explicit MATERIAL_RETIRING in seal_materials_and_dispatch_v110 under existing FOR UPDATE lock.
--   6. Add GC retry/backoff/lease columns, claim_retiring_materials_v1, record_material_gc_failure_v1,
--      dry_run_material_gc_v1, and update finalize_deleted_material_v1 to unlink object FKs while keeping audit row.
begin;

-- 1. GC operational columns (never alter sha256 or status; safe with protect_pinned_material_v89).
alter table public.relay_materials
  add column if not exists gc_attempts integer not null default 0,
  add column if not exists gc_next_attempt_at timestamptz,
  add column if not exists gc_last_error text,
  add column if not exists gc_lease_owner text,
  add column if not exists gc_lease_expires_at timestamptz;

create index if not exists relay_materials_retiring_claim_idx
  on public.relay_materials (gc_next_attempt_at, retired_at, id)
  where status = 'retiring';

-- 2. Backfill expires_at on existing data-plane materials with a safe 7-day forward grace window.
update public.relay_materials
   set expires_at = greatest(created_at, clock_timestamp()) + interval '7 days'
 where expires_at is null
   and status <> 'deleted'
   and material_kind in (
     'source_document', 'derived_visual', 'materialized_text',
     'multimodal_sequence', 'archive_bundle'
   );

-- 3. Unified lineage dependency predicate: true iff an unterminated dependent still needs p_id.
--    derived_visual   (child=visual, parent=source):    source depends on visual -> collect source first.
--    composite_child  (child=visual, parent=composite): composite depends on visual -> collect composite first.
--    materialized_from (child=derived, parent=source):  unexpired derived protects source -> collect derived first.
create or replace function public.material_has_live_dependent_v1(p_id text)
returns boolean
language sql stable security definer set search_path = public as $$
  select exists (
    select 1
      from public.relay_material_lineage l
      join public.relay_materials d
        on d.id = case l.relation
                    when 'materialized_from' then l.child_material_id
                    else l.parent_material_id
                  end
     where d.status <> 'deleted'
       and (
         (l.relation in ('derived_visual', 'composite_child') and l.child_material_id = p_id)
         or (
           l.relation = 'materialized_from'
           and l.parent_material_id = p_id
           and (d.expires_at is null or d.expires_at > clock_timestamp())
         )
       )
  );
$$;

-- 4. Replace mark_expired_materials_retiring_v1 to use material_has_live_dependent_v1 (fixes deadlock).
create or replace function public.mark_expired_materials_retiring_v1(
  p_batch_limit integer default 100
) returns setof public.relay_materials
language plpgsql security definer set search_path = public as $$
declare
  v_limit integer := least(1000, greatest(1, coalesce(p_batch_limit, 100)));
  cand record;
  updated_row public.relay_materials%rowtype;
begin
  for cand in
    select m.id
      from public.relay_materials m
     where m.status = 'ready'
       and m.expires_at is not null
       and m.expires_at <= clock_timestamp()
       and m.material_kind in (
         'source_document', 'derived_visual', 'materialized_text',
         'multimodal_sequence', 'archive_bundle'
       )
       and not exists (
         select 1 from public.relay_material_pins p
          where p.material_id = m.id
            and p.status in ('active', 'held')
       )
       and not exists (
         select 1 from public.relay_sessions s
          where s.expires_at > clock_timestamp()
            and jsonb_typeof(s.material_manifest) = 'array'
            and s.material_manifest ? m.id
       )
       and not public.material_has_live_dependent_v1(m.id)
       and not exists (
         select 1 from public.relay_material_tasks t
          where t.source_material_id = m.id
            and t.status in ('queued', 'leased', 'running')
       )
     order by m.expires_at asc, m.id asc
     limit v_limit
     for update skip locked
  loop
    begin
      update public.relay_materials
         set status = 'retiring',
             retired_at = coalesce(retired_at, clock_timestamp()),
             gc_next_attempt_at = null,
             gc_last_error = null,
             gc_lease_owner = null,
             gc_lease_expires_at = null
       where id = cand.id
         and status = 'ready'
      returning * into updated_row;
      if found then
        return next updated_row;
      end if;
    exception when others then
      if sqlerrm like '%MATERIAL_RESOURCE_PINNED%' then
        continue;
      end if;
      raise;
    end;
  end loop;
end;
$$;

-- 5. Read-only dry-run inspector reporting eligible candidates and exact blocking reasons.
create or replace function public.dry_run_material_gc_v1(
  p_batch_limit integer default 100
) returns table (
  material_id text,
  material_kind text,
  expires_at timestamptz,
  blocked_reason text
)
language sql stable security definer set search_path = public as $$
  select
    m.id,
    m.material_kind,
    m.expires_at,
    case
      when exists (
        select 1 from public.relay_material_pins p
         where p.material_id = m.id and p.status in ('active', 'held')
      ) then 'pinned'
      when exists (
        select 1 from public.relay_sessions s
         where s.expires_at > clock_timestamp()
           and jsonb_typeof(s.material_manifest) = 'array'
           and s.material_manifest ? m.id
      ) then 'active_session_manifest'
      when public.material_has_live_dependent_v1(m.id) then 'live_dependent'
      when exists (
        select 1 from public.relay_material_tasks t
         where t.source_material_id = m.id
           and t.status in ('queued', 'leased', 'running')
      ) then 'active_task'
      else 'eligible'
    end as blocked_reason
  from public.relay_materials m
  where m.status = 'ready'
    and m.expires_at is not null
    and m.expires_at <= clock_timestamp()
    and m.material_kind in (
      'source_document', 'derived_visual', 'materialized_text',
      'multimodal_sequence', 'archive_bundle'
    )
  order by m.expires_at asc, m.id asc
  limit least(1000, greatest(1, coalesce(p_batch_limit, 100)));
$$;

-- 6. Sliding lease renewal over material + derived_visual/composite_child closure (primary-key update only).
create or replace function public.extend_material_leases_v1(
  p_tenant_id text,
  p_conversation_hash text,
  p_material_ids text[],
  p_until timestamptz
) returns integer
language plpgsql security definer set search_path = public as $$
declare
  v_count integer := 0;
begin
  if p_material_ids is null or array_length(p_material_ids, 1) is null or p_until is null then
    return 0;
  end if;

  with recursive closure(id) as (
    select m.id
      from public.relay_materials m
     where m.id = any(p_material_ids)
       and m.tenant_id = p_tenant_id
       and m.conversation_hash = p_conversation_hash
    union
    select l.child_material_id
      from public.relay_material_lineage l
      join closure c on c.id = l.parent_material_id
     where l.relation in ('derived_visual', 'composite_child')
  )
  update public.relay_materials m
     set expires_at = greatest(m.expires_at, p_until)
   where m.id in (select id from closure)
     and m.status = 'ready'
     and m.expires_at is not null
     and m.expires_at < p_until;

  get diagnostics v_count = row_count;
  return coalesce(v_count, 0);
end;
$$;

-- 7. Multi-worker safe claim for retiring rows with backoff and attempt ceiling.
create or replace function public.claim_retiring_materials_v1(
  p_batch_limit integer default 100,
  p_worker_id text default 'gc-worker',
  p_lease_seconds integer default 120,
  p_max_attempts integer default 8
) returns setof public.relay_materials
language plpgsql security definer set search_path = public as $$
declare
  v_limit integer := least(1000, greatest(1, coalesce(p_batch_limit, 100)));
  v_lease integer := greatest(15, least(coalesce(p_lease_seconds, 120), 1800));
  v_max_attempts integer := greatest(1, least(coalesce(p_max_attempts, 8), 50));
begin
  return query
  with targets as (
    select m.id
      from public.relay_materials m
     where m.status = 'retiring'
       and m.gc_attempts < v_max_attempts
       and (m.gc_next_attempt_at is null or m.gc_next_attempt_at <= clock_timestamp())
       and (m.gc_lease_expires_at is null or m.gc_lease_expires_at <= clock_timestamp())
     order by coalesce(m.gc_next_attempt_at, m.retired_at, m.created_at) asc, m.id asc
     limit v_limit
     for update skip locked
  )
  update public.relay_materials m
     set gc_lease_owner = p_worker_id,
         gc_lease_expires_at = clock_timestamp() + make_interval(secs => v_lease)
    from targets t
   where m.id = t.id
  returning m.*;
end;
$$;

-- 8. Record a GC failure with bounded exponential backoff; returns true when max attempts reached.
create or replace function public.record_material_gc_failure_v1(
  p_material_id text,
  p_worker_id text,
  p_error text,
  p_max_attempts integer default 8,
  p_backoff_seconds integer default 60
) returns boolean
language plpgsql security definer set search_path = public as $$
declare
  v_max_attempts integer := greatest(1, least(coalesce(p_max_attempts, 8), 50));
  v_base_backoff integer := greatest(10, least(coalesce(p_backoff_seconds, 60), 3600));
  v_attempts integer;
begin
  update public.relay_materials
     set gc_attempts = gc_attempts + 1,
         gc_last_error = left(coalesce(p_error, 'unknown'), 512),
         gc_next_attempt_at = clock_timestamp() + make_interval(
           secs => least(86400, v_base_backoff * (2 ^ least(gc_attempts, 8))::integer)
         ),
         gc_lease_owner = null,
         gc_lease_expires_at = null
   where id = p_material_id
     and status = 'retiring'
     and (gc_lease_owner is null or gc_lease_owner = p_worker_id)
  returning gc_attempts into v_attempts;

  return coalesce(v_attempts >= v_max_attempts, false);
end;
$$;

-- 9. Update finalize_deleted_material_v1 to unlink object FKs while preserving audit row (id, sha256, deleted_at, metadata).
create or replace function public.finalize_deleted_material_v1(
  p_material_id text
) returns boolean
language plpgsql security definer set search_path = public as $$
begin
  if exists (
    select 1 from public.relay_material_pins p
     where p.material_id = p_material_id
       and p.status in ('active', 'held')
  ) then
    return false;
  end if;

  update public.relay_materials
     set status = 'deleted',
         deleted_at = coalesce(deleted_at, clock_timestamp()),
         object_id = null,
         manifest_object_id = null,
         ir_sequence_object_id = null,
         ir_structure_object_id = null,
         composite_object_id = null,
         gc_lease_owner = null,
         gc_lease_expires_at = null,
         gc_next_attempt_at = null,
         gc_last_error = null
   where id = p_material_id
     and status = 'retiring';

  if not found then
    return false;
  end if;

  delete from public.material_fallback_objects
   where material_id = p_material_id;

  return true;
end;
$$;

-- 10. Explicit MATERIAL_RETIRING check in seal_materials_and_dispatch_v110 (keeps existing FOR UPDATE lock).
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
        select 1 from jsonb_array_elements(p_material_occurrences) occ
         where nullif(occ->>'logical_parent_material_id', '') is null
           and occ->>'material_id' = v_parent_id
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
          from jsonb_array_elements(p_material_occurrences) occ
         where occ->>'logical_parent_material_id' = v_parent_id;
        if v_actual_visual_count < 1 then
          raise exception 'CURRENT_TURN_MATERIAL_BINDING_MISMATCH';
        end if;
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

-- 11. Clamp continuation anchor expires_at against sealed current-turn material bindings and persist ttl_limited_by metadata.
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
  parent uuid := nullif(p_anchor->>'parent_anchor_id', '')::uuid;
  v_anchor_class text;
  v_anchor_id uuid;
  v_max_active integer;
  v_completion_evidence text := p_anchor->>'completion_evidence_version';
  v_min_binding_exp timestamptz;
  v_requested_exp timestamptz;
  v_anchor_exp timestamptz;
  v_anchor_metadata jsonb;
  v_sql_clamped boolean := false;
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

  if (v_completion_evidence is not null and (
        s.metadata->'_relay_route'->>'protocol' is distinct from 'gemini_interactions'
        or v_completion_evidence is distinct from 'gemini-interactions-completion/1'
      ))
     or (s.metadata->'_relay_route'->>'protocol' = 'gemini_interactions'
         and (
           s.metadata #>> '{_relay_route,protocol_profile,continuation,completion_evidence_version}' = 'gemini-interactions-completion/1'
           or r.metadata #>> '{_relay_continuation,topology,completion_evidence_version}' = 'gemini-interactions-completion/1'
         )
         and v_completion_evidence is distinct from 'gemini-interactions-completion/1') then
    raise exception 'CONTINUATION_ANCHOR_COMPLETION_EVIDENCE_INVALID';
  end if;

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

  select min((o->'binding'->>'expires_at')::timestamptz)
    into v_min_binding_exp
    from jsonb_array_elements(coalesce(r.material_seal_occurrences, '[]'::jsonb)) o
   where nullif(o->'binding'->>'expires_at', '') is not null;

  v_requested_exp := (p_anchor->>'expires_at')::timestamptz;
  v_anchor_exp := least(v_requested_exp, coalesce(v_min_binding_exp, 'infinity'::timestamptz));
  v_sql_clamped := (v_min_binding_exp is not null and v_min_binding_exp < v_requested_exp);
  if v_anchor_exp <= clock_timestamp() then
    raise exception 'CONTINUATION_ANCHOR_TTL_EXPIRED';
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

  v_anchor_class := coalesce(
    nullif(p_anchor->>'anchor_class', ''),
    nullif(r.sealed_continuation_binding->>'anchor_class', ''),
    'immutable_tree_anchor'
  );
  if v_anchor_class in ('linear_ephemeral_cursor', 'mutable_session_container') then
    update public.relay_continuation_anchors
       set state = 'superseded',
           invalidated_by_request_id = case
             when state = 'invalidated'
              and invalidated_by_request_id = req
              and invalidation_reason = 'history_advanced_without_continuation_anchor'
             then null
             else invalidated_by_request_id
           end,
           invalidation_reason = case
             when state = 'invalidated'
              and invalidated_by_request_id = req
              and invalidation_reason = 'history_advanced_without_continuation_anchor'
             then null
             else invalidation_reason
           end,
           updated_at = clock_timestamp()
     where session_id = s.id
       and source_request_id is distinct from req
       and (
         state = 'active'
         or (
           state = 'invalidated'
           and invalidated_by_request_id = req
           and invalidation_reason = 'history_advanced_without_continuation_anchor'
         )
       );
  end if;

  v_anchor_metadata := case
    when jsonb_typeof(p_anchor->'metadata') = 'object' then p_anchor->'metadata'
    else '{}'::jsonb
  end;
  if v_completion_evidence is not null then
    v_anchor_metadata := v_anchor_metadata || jsonb_build_object('completion_evidence_version', v_completion_evidence);
  end if;
  if v_sql_clamped then
    v_anchor_metadata := v_anchor_metadata || jsonb_build_object('sql_clamped', true);
  end if;

  insert into public.relay_continuation_anchors (
    id, source_request_id, tenant_id, conversation_hash, session_id, parent_anchor_id,
    history_version, head_fingerprint, turn_chain_digest, upstream_handle,
    provider, connection_id, account_scope_hash, connection_spec_hash,
    state, expires_at, covered_turn_count, covered_material_bindings,
    anchor_class, affinity_epoch, protocol, model,
    is_root_prefix, covered_materials_digest, metadata, updated_at
  ) values (
    req, req, r.tenant_id, r.conversation_hash, s.id, parent,
    r.expected_history_version + 1, p_anchor->>'head_fingerprint', p_anchor->>'turn_chain_digest', p_anchor->>'upstream_handle',
    r.provider, r.connection_id, p_anchor->>'account_scope_hash', p_anchor->>'connection_spec_hash',
    'active', v_anchor_exp, (p_anchor->>'covered_turn_count')::integer, p_anchor->'covered_material_bindings',
    v_anchor_class,
    nullif(p_anchor->>'affinity_epoch', '')::bigint,
    coalesce(p_anchor->>'protocol', s.metadata->'_relay_route'->>'protocol'),
    coalesce(p_anchor->>'model', r.model),
    coalesce((p_anchor->>'is_root_prefix')::boolean, true),
    p_anchor->>'covered_materials_digest',
    v_anchor_metadata,
    clock_timestamp()
  )
  on conflict (source_request_id) do update
    set updated_at = clock_timestamp()
  returning id into v_anchor_id;

  update public.relay_requests set produced_anchor_id = v_anchor_id where id = req;

  update public.relay_anchor_pins
     set status = 'released',
         released_at = clock_timestamp()
   where request_id = req
     and status <> 'released';

  v_max_active := greatest(
    1,
    coalesce(
      nullif(p_anchor->>'max_active_anchors_per_session', '')::integer,
      128
    )
  );
  with ranked as (
    select a.id,
           row_number() over (
             order by
               case when a.id = v_anchor_id then 0 else 1 end asc,
               a.updated_at desc,
               a.history_version desc,
               a.created_at desc,
               a.id asc
           ) as rn
      from public.relay_continuation_anchors a
     where a.session_id = s.id
       and a.state = 'active'
  )
  update public.relay_continuation_anchors a
     set state = 'superseded',
         invalidation_reason = coalesce(nullif(a.invalidation_reason, ''), 'session_active_anchor_quota_evicted'),
         updated_at = clock_timestamp()
    from ranked r_evict
   where a.id = r_evict.id
     and a.id <> v_anchor_id
     and r_evict.rn > v_max_active
     and a.state = 'active'
     and not exists (
       select 1 from public.relay_anchor_pins p
        where p.anchor_id = a.id
          and p.status in ('active', 'held')
     );

  return true;
end;
$$;

revoke all on function
  public.material_has_live_dependent_v1(text),
  public.mark_expired_materials_retiring_v1(integer),
  public.dry_run_material_gc_v1(integer),
  public.extend_material_leases_v1(text, text, text[], timestamptz),
  public.claim_retiring_materials_v1(integer, text, integer, integer),
  public.record_material_gc_failure_v1(text, text, text, integer, integer),
  public.finalize_deleted_material_v1(text),
  public.seal_materials_and_dispatch_v110(jsonb, jsonb, jsonb, integer),
  public.complete_continuation_context_v110(jsonb, jsonb, jsonb)
  from public, anon, authenticated;

grant execute on function
  public.material_has_live_dependent_v1(text),
  public.mark_expired_materials_retiring_v1(integer),
  public.dry_run_material_gc_v1(integer),
  public.extend_material_leases_v1(text, text, text[], timestamptz),
  public.claim_retiring_materials_v1(integer, text, integer, integer),
  public.record_material_gc_failure_v1(text, text, text, integer, integer),
  public.finalize_deleted_material_v1(text),
  public.seal_materials_and_dispatch_v110(jsonb, jsonb, jsonb, integer),
  public.complete_continuation_context_v110(jsonb, jsonb, jsonb)
  to service_role;

notify pgrst, 'reload schema';
commit;
