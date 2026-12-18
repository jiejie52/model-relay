-- Model Relay 11.0.0. Apply after 021_gemini_interactions_completion_evidence.sql.
-- Material Data Plane: source document IR parsing, lineage, and lease-fenced async/sync task queue.
begin;

alter table public.relay_materials
  add column if not exists material_kind text not null default 'atomic',
  add column if not exists parse_status text not null default 'none',
  add column if not exists parse_mode text not null default 'none',
  add column if not exists parser_version text,
  add column if not exists manifest_object_id text references public.relay_objects(id),
  add column if not exists ir_sequence_object_id text references public.relay_objects(id),
  add column if not exists ir_structure_object_id text references public.relay_objects(id),
  add column if not exists composite_object_id text references public.relay_objects(id),
  add column if not exists recipe_sha256 text,
  add column if not exists parse_error jsonb,
  add column if not exists parsed_at timestamptz;

alter table public.relay_materials drop constraint if exists relay_materials_kind_check;
alter table public.relay_materials add constraint relay_materials_kind_check check (
  material_kind in ('atomic', 'source_document', 'derived_visual', 'materialized_text', 'multimodal_sequence')
);

alter table public.relay_materials drop constraint if exists relay_materials_parse_status_check;
alter table public.relay_materials add constraint relay_materials_parse_status_check check (
  parse_status in ('none', 'queued', 'running', 'ready', 'failed')
);

alter table public.relay_materials drop constraint if exists relay_materials_parse_mode_check;
alter table public.relay_materials add constraint relay_materials_parse_mode_check check (
  parse_mode in ('none', 'structured_ir')
);

create index if not exists relay_materials_kind_idx
  on public.relay_materials (tenant_id, conversation_hash, material_kind, created_at desc);

create index if not exists relay_materials_recipe_idx
  on public.relay_materials (tenant_id, recipe_sha256)
  where recipe_sha256 is not null;

create table if not exists public.relay_material_lineage (
  id uuid primary key default gen_random_uuid(),
  tenant_id text not null,
  conversation_hash text not null,
  child_material_id text not null references public.relay_materials(id) on delete cascade,
  parent_material_id text not null references public.relay_materials(id) on delete cascade,
  relation text not null check (relation in ('derived_visual', 'materialized_from', 'composite_child')),
  source_ref text,
  part_index integer not null default 0,
  metadata jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default clock_timestamp(),
  unique (child_material_id, parent_material_id, relation, part_index)
);

create index if not exists relay_material_lineage_parent_idx
  on public.relay_material_lineage (parent_material_id, relation);

create index if not exists relay_material_lineage_child_idx
  on public.relay_material_lineage (child_material_id, relation);

create table if not exists public.relay_material_tasks (
  id uuid primary key default gen_random_uuid(),
  tenant_id text not null,
  conversation_hash text not null,
  task_type text not null check (task_type in ('parse_source', 'materialize_recipe')),
  execution_pool text not null default 'material_default',
  execution_mode text not null default 'async' check (execution_mode in ('sync', 'async')),
  idempotency_key text not null,
  payload_sha256 text not null,
  source_material_id text references public.relay_materials(id) on delete cascade,
  input_spec jsonb not null default '{}'::jsonb,
  status text not null default 'queued' check (status in ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
  result_summary jsonb,
  error jsonb,
  attempt_count integer not null default 0,
  max_attempts integer not null default 3,
  lease_owner text,
  lease_epoch bigint not null default 0,
  lease_expires_at timestamptz,
  available_at timestamptz not null default clock_timestamp(),
  started_at timestamptz,
  completed_at timestamptz,
  created_at timestamptz not null default clock_timestamp(),
  updated_at timestamptz not null default clock_timestamp(),
  unique (tenant_id, idempotency_key)
);

create index if not exists relay_material_tasks_claim_idx
  on public.relay_material_tasks (execution_pool, available_at, created_at)
  where status in ('queued', 'running');

create index if not exists relay_material_tasks_source_idx
  on public.relay_material_tasks (source_material_id)
  where source_material_id is not null;

alter table public.relay_material_lineage enable row level security;
alter table public.relay_material_tasks enable row level security;
revoke all on public.relay_material_lineage, public.relay_material_tasks from public, anon, authenticated;
grant all on public.relay_material_lineage, public.relay_material_tasks to service_role;

create or replace function public.claim_material_task_v1(
  p_worker_id text,
  p_execution_pools text[],
  p_lease_seconds integer,
  p_task_id uuid default null
) returns setof public.relay_material_tasks
language plpgsql security definer set search_path = public as $$
declare
  claimed public.relay_material_tasks%rowtype;
  lease_secs integer := greatest(10, least(coalesce(p_lease_seconds, 120), 1800));
begin
  if p_task_id is not null then
    select * into claimed
      from public.relay_material_tasks
     where id = p_task_id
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
         started_at = coalesce(started_at, clock_timestamp()),
         updated_at = clock_timestamp()
   where id = claimed.id
  returning * into claimed;

  if claimed.task_type = 'parse_source' and claimed.source_material_id is not null then
    update public.relay_materials
       set parse_status = 'running'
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
         updated_at = clock_timestamp()
   where id = p_task_id
     and status = 'running'
     and lease_owner = p_worker_id
     and lease_epoch = p_lease_epoch;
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
     or task_row.lease_epoch is distinct from p_lease_epoch then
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
           parser_version = coalesce(p_source_material_patch->>'parser_version', parser_version),
           manifest_object_id = coalesce(p_source_material_patch->>'manifest_object_id', manifest_object_id),
           ir_sequence_object_id = coalesce(p_source_material_patch->>'ir_sequence_object_id', ir_sequence_object_id),
           ir_structure_object_id = coalesce(p_source_material_patch->>'ir_structure_object_id', ir_structure_object_id),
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
     or task_row.lease_epoch is distinct from p_lease_epoch then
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

create or replace function public.reconcile_material_task_v1(
  p_task_id uuid,
  p_worker_id text,
  p_lease_epoch bigint,
  p_error jsonb
) returns jsonb
language plpgsql security definer set search_path = public as $$
declare
  task_row public.relay_material_tasks%rowtype;
begin
  select * into task_row
    from public.relay_material_tasks
   where id = p_task_id
   for update;

  if not found then
    return jsonb_build_object('reconciled', false, 'status', 'missing');
  end if;

  if task_row.status in ('succeeded', 'failed', 'cancelled') then
    return jsonb_build_object(
      'reconciled', false,
      'status', task_row.status,
      'result_summary', task_row.result_summary,
      'error', task_row.error
    );
  end if;

  if task_row.lease_owner is distinct from p_worker_id
     or task_row.lease_epoch is distinct from p_lease_epoch then
    return jsonb_build_object(
      'reconciled', false,
      'status', task_row.status,
      'lease_mismatch', true
    );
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
     where id = task_row.source_material_id
       and parse_status in ('queued', 'running');
  end if;

  return jsonb_build_object('reconciled', true, 'status', 'failed');
end;
$$;

revoke all on function
  public.claim_material_task_v1(text, text[], integer, uuid),
  public.renew_material_task_lease_v1(uuid, text, bigint, integer),
  public.complete_material_task_v1(uuid, text, bigint, jsonb, jsonb),
  public.fail_material_task_v1(uuid, text, bigint, jsonb, boolean, integer),
  public.reconcile_material_task_v1(uuid, text, bigint, jsonb)
  from public, anon, authenticated;

grant execute on function
  public.claim_material_task_v1(text, text[], integer, uuid),
  public.renew_material_task_lease_v1(uuid, text, bigint, integer),
  public.complete_material_task_v1(uuid, text, bigint, jsonb, jsonb),
  public.fail_material_task_v1(uuid, text, bigint, jsonb, boolean, integer),
  public.reconcile_material_task_v1(uuid, text, bigint, jsonb)
  to service_role;

notify pgrst, 'reload schema';
commit;
