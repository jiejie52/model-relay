-- Model Relay 11.0.2. Apply after 023_composite_material_placement.sql.
-- Additive hardening for Material Data Plane (022) and material-placement/3 RPCs (023):
--   1. Scope relay_material_tasks idempotency to (tenant_id, task_type, idempotency_key) and add heartbeat/expiry + relay_materials metadata columns.
--   2. Enforce lease_expires_at > clock_timestamp(), max_attempts convergence, retry parse_status reset, and cross-restart sync reconciliation.
--   3. Align seal_materials_and_dispatch_v110, seal_continuation_context_v110, complete_continuation_context_v110, and release_material_pins_v110
--      with sql/014, sql/016, sql/018, sql/020, and sql/021 safety invariants.
begin;

-- 1. Extend relay_materials and relay_material_tasks additively.
alter table public.relay_materials
  add column if not exists parse_execution text not null default 'none',
  add column if not exists parse_started_at timestamptz,
  add column if not exists parse_task_id uuid,
  add column if not exists declared_modalities jsonb not null default '[]'::jsonb,
  add column if not exists referenced_visual_material_ids jsonb not null default '[]'::jsonb;

alter table public.relay_materials drop constraint if exists relay_materials_kind_check;
alter table public.relay_materials add constraint relay_materials_kind_check check (
  material_kind in ('atomic', 'source_document', 'derived_visual', 'materialized_text', 'multimodal_sequence', 'archive_bundle')
);

alter table public.relay_materials drop constraint if exists relay_materials_parse_execution_check;
alter table public.relay_materials add constraint relay_materials_parse_execution_check check (
  parse_execution in ('none', 'auto', 'sync', 'async')
);

alter table public.relay_material_tasks
  add column if not exists heartbeat_at timestamptz,
  add column if not exists expires_at timestamptz not null default (clock_timestamp() + interval '7 days');

do $$
declare
  c_name text;
begin
  for c_name in
    select conname
      from pg_constraint
     where conrelid = 'public.relay_material_tasks'::regclass
       and contype = 'u'
       and array_length(conkey, 1) = 2
  loop
    execute format('alter table public.relay_material_tasks drop constraint if exists %I', c_name);
  end loop;
end $$;

create unique index if not exists relay_material_tasks_idempotency_uq
  on public.relay_material_tasks (tenant_id, task_type, idempotency_key);

do $$
declare
  fk_name text;
begin
  select conname into fk_name
    from pg_constraint
   where conrelid = 'public.relay_material_lineage'::regclass
     and contype = 'f'
     and confrelid = 'public.relay_materials'::regclass
     and conkey = array[
       (select attnum from pg_attribute
         where attrelid = 'public.relay_material_lineage'::regclass and attname = 'parent_material_id')
     ];
  if fk_name is not null then
    execute format('alter table public.relay_material_lineage drop constraint %I', fk_name);
  end if;
  alter table public.relay_material_lineage
    add constraint relay_material_lineage_parent_material_id_fkey
    foreign key (parent_material_id) references public.relay_materials(id) on delete restrict;
end $$;

-- 2. Harden relay_material_tasks RPCs (fencing, max_attempts convergence, sync reconciliation).
create or replace function public.claim_material_task_v1(
  p_worker_id text,
  p_execution_pools text[],
  p_lease_seconds integer,
  p_task_id uuid default null
) returns setof public.relay_material_tasks
language plpgsql security definer set search_path = public as $$
declare
  claimed public.relay_material_tasks%rowtype;
  expired_row public.relay_material_tasks%rowtype;
  lease_secs integer := greatest(10, least(coalesce(p_lease_seconds, 120), 1800));
  max_att_err jsonb := jsonb_build_object(
    'source', 'relay_recovery',
    'code', 'MATERIAL_TASK_MAX_ATTEMPTS_EXCEEDED',
    'message', 'Material task exceeded max_attempts after lease expiry'
  );
begin
  -- Converge expired running tasks that exhausted max_attempts so workers never reclaim forever.
  for expired_row in
    select *
      from public.relay_material_tasks
     where status = 'running'
       and lease_expires_at is not null
       and lease_expires_at <= clock_timestamp()
       and attempt_count >= max_attempts
       and (p_task_id is null or id = p_task_id)
       and (p_task_id is not null or (execution_mode = 'async' and execution_pool = any(p_execution_pools)))
     for update skip locked
  loop
    update public.relay_material_tasks
       set status = 'failed',
           error = max_att_err,
           lease_expires_at = null,
           completed_at = clock_timestamp(),
           updated_at = clock_timestamp()
     where id = expired_row.id;

    if expired_row.task_type = 'parse_source' and expired_row.source_material_id is not null then
      update public.relay_materials
         set parse_status = 'failed',
             parse_error = max_att_err
       where id = expired_row.source_material_id
         and parse_status in ('queued', 'running');
    end if;
  end loop;

  if p_task_id is not null then
    select * into claimed
      from public.relay_material_tasks
     where id = p_task_id
       and attempt_count < max_attempts
       and (
         status = 'queued'
         or (status = 'running' and lease_expires_at is not null and lease_expires_at <= clock_timestamp())
       )
     for update skip locked;
  else
    select * into claimed
      from public.relay_material_tasks
     where execution_mode = 'async'
       and execution_pool = any(p_execution_pools)
       and available_at <= clock_timestamp()
       and attempt_count < max_attempts
       and (
         status = 'queued'
         or (status = 'running' and lease_expires_at is not null and lease_expires_at <= clock_timestamp())
       )
     order by created_at asc
     limit 1
     for update skip locked;
  end if;

  if claimed.id is null then
    return;
  end if;

  update public.relay_material_tasks
     set status = 'running',
         attempt_count = attempt_count + 1,
         lease_owner = p_worker_id,
         lease_epoch = lease_epoch + 1,
         lease_expires_at = clock_timestamp() + make_interval(secs => lease_secs),
         heartbeat_at = clock_timestamp(),
         started_at = coalesce(started_at, clock_timestamp()),
         updated_at = clock_timestamp()
   where id = claimed.id
  returning * into claimed;

  if claimed.task_type = 'parse_source' and claimed.source_material_id is not null then
    update public.relay_materials
       set parse_status = 'running',
           parse_execution = claimed.execution_mode,
           parse_task_id = claimed.id,
           parse_started_at = coalesce(parse_started_at, clock_timestamp())
     where id = claimed.source_material_id
       and parse_status in ('queued', 'failed', 'running');
  end if;

  return next claimed;
end;
$$;

create or replace function public.renew_material_task_lease_v1(
  p_task_id uuid,
  p_worker_id text,
  p_lease_epoch bigint,
  p_lease_seconds integer
) returns boolean
language plpgsql security definer set search_path = public as $$
declare
  lease_secs integer := greatest(10, least(coalesce(p_lease_seconds, 120), 1800));
begin
  update public.relay_material_tasks
     set lease_expires_at = clock_timestamp() + make_interval(secs => lease_secs),
         heartbeat_at = clock_timestamp(),
         updated_at = clock_timestamp()
   where id = p_task_id
     and status = 'running'
     and lease_owner = p_worker_id
     and lease_epoch = p_lease_epoch
     and lease_expires_at is not null
     and lease_expires_at > clock_timestamp();
  return found;
end;
$$;

create or replace function public.complete_material_task_v1(
  p_task_id uuid,
  p_worker_id text,
  p_lease_epoch bigint,
  p_result_summary jsonb,
  p_source_material_patch jsonb default null
) returns boolean
language plpgsql security definer set search_path = public as $$
declare
  task_row public.relay_material_tasks%rowtype;
begin
  select * into task_row
    from public.relay_material_tasks
   where id = p_task_id
   for update;

  if not found then
    return false;
  end if;
  if task_row.status = 'succeeded'
     and task_row.lease_owner = p_worker_id
     and task_row.lease_epoch = p_lease_epoch then
    return true;
  end if;
  if task_row.status <> 'running'
     or task_row.lease_owner is distinct from p_worker_id
     or task_row.lease_epoch is distinct from p_lease_epoch
     or task_row.lease_expires_at is null
     or task_row.lease_expires_at <= clock_timestamp() then
    return false;
  end if;

  update public.relay_material_tasks
     set status = 'succeeded',
         result_summary = p_result_summary,
         error = null,
         lease_expires_at = null,
         completed_at = clock_timestamp(),
         updated_at = clock_timestamp()
   where id = p_task_id;

  if task_row.source_material_id is not null and p_source_material_patch is not null then
    update public.relay_materials
       set parse_status = coalesce(p_source_material_patch->>'parse_status', 'ready'),
           parse_execution = coalesce(p_source_material_patch->>'parse_execution', parse_execution),
           parse_task_id = coalesce(nullif(p_source_material_patch->>'parse_task_id', '')::uuid, parse_task_id),
           parser_version = coalesce(p_source_material_patch->>'parser_version', parser_version),
           manifest_object_id = coalesce(p_source_material_patch->>'manifest_object_id', manifest_object_id),
           ir_sequence_object_id = coalesce(p_source_material_patch->>'ir_sequence_object_id', ir_sequence_object_id),
           ir_structure_object_id = coalesce(p_source_material_patch->>'ir_structure_object_id', ir_structure_object_id),
           declared_modalities = coalesce(p_source_material_patch->'declared_modalities', declared_modalities),
           referenced_visual_material_ids = coalesce(p_source_material_patch->'referenced_visual_material_ids', referenced_visual_material_ids),
           parse_error = null,
           parsed_at = coalesce((p_source_material_patch->>'parsed_at')::timestamptz, clock_timestamp())
     where id = task_row.source_material_id;
  end if;

  return true;
end;
$$;

create or replace function public.fail_material_task_v1(
  p_task_id uuid,
  p_worker_id text,
  p_lease_epoch bigint,
  p_error jsonb,
  p_retryable boolean default false,
  p_retry_delay_seconds integer default 5
) returns boolean
language plpgsql security definer set search_path = public as $$
declare
  task_row public.relay_material_tasks%rowtype;
  delay_secs integer := greatest(1, least(coalesce(p_retry_delay_seconds, 5), 300));
begin
  select * into task_row
    from public.relay_material_tasks
   where id = p_task_id
   for update;

  if not found
     or task_row.status <> 'running'
     or task_row.lease_owner is distinct from p_worker_id
     or task_row.lease_epoch is distinct from p_lease_epoch
     or task_row.lease_expires_at is null
     or task_row.lease_expires_at <= clock_timestamp() then
    return false;
  end if;

  if coalesce(p_retryable, false)
     and task_row.execution_mode = 'async'
     and task_row.attempt_count < task_row.max_attempts then
    update public.relay_material_tasks
       set status = 'queued',
           error = p_error,
           lease_owner = null,
           lease_expires_at = null,
           available_at = clock_timestamp() + make_interval(secs => delay_secs),
           updated_at = clock_timestamp()
     where id = p_task_id;

    if task_row.task_type = 'parse_source' and task_row.source_material_id is not null then
      update public.relay_materials
         set parse_status = 'queued',
             parse_error = p_error
       where id = task_row.source_material_id
         and parse_status = 'running';
    end if;
    return true;
  end if;

  update public.relay_material_tasks
     set status = 'failed',
         error = p_error,
         lease_expires_at = null,
         completed_at = clock_timestamp(),
         updated_at = clock_timestamp()
   where id = p_task_id;

  if task_row.task_type = 'parse_source' and task_row.source_material_id is not null then
    update public.relay_materials
       set parse_status = 'failed',
           parse_error = p_error
     where id = task_row.source_material_id;
  end if;

  return true;
end;
$$;

-- Cross-restart reconciliation for stuck execution_mode='sync' tasks on read/replay paths.
create or replace function public.reconcile_stale_sync_material_tasks_v1(
  p_tenant_id text,
  p_conversation_hash text,
  p_task_id uuid default null,
  p_material_id text default null,
  p_sync_timeout_seconds integer default 30,
  p_error jsonb default '{"source":"relay_recovery","code":"MATERIAL_SYNC_TASK_STALE","message":"Sync material task timed out or lost its API worker"}'::jsonb
) returns jsonb
language plpgsql security definer set search_path = public as $$
declare
  task_row public.relay_material_tasks%rowtype;
  timeout_secs integer := greatest(5, least(coalesce(p_sync_timeout_seconds, 30), 600));
  reconciled_count integer := 0;
begin
  for task_row in
    select *
      from public.relay_material_tasks
     where tenant_id = p_tenant_id
       and conversation_hash = p_conversation_hash
       and execution_mode = 'sync'
       and status in ('queued', 'running')
       and (p_task_id is null or id = p_task_id)
       and (p_material_id is null or source_material_id = p_material_id)
       and (
         (lease_expires_at is not null and lease_expires_at <= clock_timestamp())
         or coalesce(started_at, created_at) <= clock_timestamp() - make_interval(secs => timeout_secs)
       )
     for update skip locked
  loop
    update public.relay_material_tasks
       set status = 'failed',
           error = p_error,
           lease_expires_at = null,
           completed_at = clock_timestamp(),
           updated_at = clock_timestamp()
     where id = task_row.id;

    if task_row.task_type = 'parse_source' and task_row.source_material_id is not null then
      update public.relay_materials
         set parse_status = 'failed',
             parse_error = p_error
       where id = task_row.source_material_id
         and parse_status in ('queued', 'running');
    end if;

    reconciled_count := reconciled_count + 1;
  end loop;

  return jsonb_build_object('reconciled_count', reconciled_count);
end;
$$;

-- 3. Harden material-placement/3 v110 RPCs against sql/014, 016, 018, 020, 021 regressions.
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
      -- No flat occurrence may impersonate a multimodal_sequence parent.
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

-- Align seal_continuation_context_v110 with sql/021 seal_continuation_context_v91.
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
  parent uuid := nullif(p_continuation_binding->>'active_anchor_id', '')::uuid;
  owner text := p_args->>'p_fence_owner';
  epoch bigint := (p_args->>'p_fence_epoch')::bigint;
  route jsonb;
  topology jsonb;
  mode text := p_continuation_binding->>'effective_mode';
  v_binding_anchor_class text := nullif(btrim(p_continuation_binding->>'anchor_class'), '');
  v_session_tainted boolean := false;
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

  if mode <> 'stateless_full_replay' and v_binding_anchor_class = 'mutable_session_container' then
    v_session_tainted := exists (
      select 1
        from public.relay_requests pr
       where pr.session_id = s.id
         and pr.id <> req
         and (
           pr.status = 'indeterminate'
           or (
             pr.status in ('failed', 'cancelled')
             and pr.provider_dispatch_state in ('dispatch_started', 'result_stored')
             and pr.sealed_continuation_binding->>'anchor_class' = 'mutable_session_container'
             and coalesce(pr.sealed_continuation_binding->'store_upstream_state' = 'true'::jsonb, false)
           )
         )
    );
    if (mode = 'stateful_root_init' and coalesce(r.expected_history_version, 0) > 0)
       or v_session_tainted then
      raise exception 'CONTINUATION_PARENT_NO_LONGER_USABLE';
    end if;
  end if;

  if parent is not null then
    select * into a from public.relay_continuation_anchors where id = parent for update;
    if not found then
      raise exception 'CONTINUATION_PARENT_NO_LONGER_USABLE';
    end if;
    if a.anchor_class = 'mutable_session_container' and not v_session_tainted then
      v_session_tainted := exists (
        select 1
          from public.relay_requests pr
         where pr.session_id = s.id
           and pr.id <> req
           and (
             pr.status = 'indeterminate'
             or (
               pr.status in ('failed', 'cancelled')
               and pr.provider_dispatch_state in ('dispatch_started', 'result_stored')
               and pr.sealed_continuation_binding->>'anchor_class' = 'mutable_session_container'
               and coalesce(pr.sealed_continuation_binding->'store_upstream_state' = 'true'::jsonb, false)
             )
           )
      );
    end if;
    if a.state <> 'active' or a.source_request_id is null
       or coalesce(a.is_root_prefix, true) is distinct from true
       or a.expires_at is null or a.expires_at <= clock_timestamp() + make_interval(secs => p_anchor_safety_seconds)
       or (
         route->>'protocol' = 'gemini_interactions'
         and (
           route #>> '{protocol_profile,continuation,completion_evidence_version}' = 'gemini-interactions-completion/1'
           or topology->>'completion_evidence_version' = 'gemini-interactions-completion/1'
         )
         and a.metadata->>'completion_evidence_version' is distinct from 'gemini-interactions-completion/1'
       )
       or a.history_version > r.expected_history_version
       or (
         v_binding_anchor_class is not null
         and a.anchor_class is not null
         and a.anchor_class is distinct from v_binding_anchor_class
       )
       or (
         coalesce(a.anchor_class, 'immutable_tree_anchor') in ('linear_ephemeral_cursor', 'mutable_session_container')
         and (
           a.history_version is distinct from s.history_version
           or a.history_version is distinct from r.expected_history_version
           or a.covered_turn_count is distinct from r.expected_history_version
         )
       )
       or (a.anchor_class = 'mutable_session_container' and v_session_tainted)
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
    insert into public.relay_anchor_pins(request_id, anchor_id, status, hold_until, released_at)
    values (req, parent, 'active', null, null)
    on conflict (request_id, anchor_id) do update
      set status = 'active', hold_until = null, released_at = null;
  end if;

  update public.relay_requests
     set sealed_continuation_binding = p_continuation_binding,
         continuation_binding_version = p_continuation_binding->>'schema_version',
         continuation_binding_hash = p_continuation_binding->>'binding_hash',
         parent_anchor_id = parent
   where id = req;

  if not public.validate_request_execution_fence_v71(req, owner, epoch, array['dispatch_started']) then
    raise exception 'EXECUTION_FENCE_LOST';
  end if;
  return true;
end;
$$;

-- Align complete_continuation_context_v110 with sql/021 complete_continuation_context_v91.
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
    'active', (p_anchor->>'expires_at')::timestamptz, (p_anchor->>'covered_turn_count')::integer, p_anchor->'covered_material_bindings',
    v_anchor_class,
    nullif(p_anchor->>'affinity_epoch', '')::bigint,
    coalesce(p_anchor->>'protocol', s.metadata->'_relay_route'->>'protocol'),
    coalesce(p_anchor->>'model', r.model),
    coalesce((p_anchor->>'is_root_prefix')::boolean, true),
    p_anchor->>'covered_materials_digest',
    case when v_completion_evidence is null then '{}'::jsonb
         else jsonb_build_object('completion_evidence_version', v_completion_evidence) end,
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

create or replace function public.release_material_pins_v110()
returns trigger
language plpgsql security definer set search_path = public as $$
begin
  if new.placement_contract_version = 'material-placement/3' then
    if new.provider_dispatch_state = 'committed'
       or (
         new.status = 'failed'
         and (
           new.error is null
           or jsonb_typeof(new.error->'unknown_completion') is distinct from 'boolean'
           or coalesce((new.error->>'unknown_completion')::boolean, false) = false
         )
       ) then
      update public.relay_material_pins
         set status = 'released', released_at = clock_timestamp()
       where request_id = new.id
         and status <> 'released';
    elsif new.status in ('indeterminate', 'cancelled', 'failed') then
      update public.relay_material_pins
         set status = 'held', released_at = null
       where request_id = new.id and status <> 'released';
    end if;
  end if;
  return new;
end;
$$;

revoke all on function
  public.reconcile_stale_sync_material_tasks_v1(text, text, uuid, text, integer, jsonb)
  from public, anon, authenticated;

grant execute on function
  public.reconcile_stale_sync_material_tasks_v1(text, text, uuid, text, integer, jsonb)
  to service_role;

notify pgrst, 'reload schema';
commit;
