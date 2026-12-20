-- Model Relay 11.1.0. Apply after 024_material_data_plane_hardening.sql.
-- Additive closure for Material Data Plane queue retry, lifecycle GC, and status constraints:
--   1. Add relay_materials expires_at/retired_at/deleted_at columns and allow 'retiring' status.
--   2. Add reclaim_failed_sync_material_task_v1 so retryable failed sync tasks can be safely
--      reclaimed with the same Idempotency-Key (never auto-reviving async failed tasks).
--   3. Add 4-step idempotent GC RPCs (mark_expired_materials_retiring_v1,
--      finalize_deleted_material_v1, reap_expired_material_tasks_v1) with five-way
--      zero-reference protection respecting protect_pinned_material_v89 and lineage FKs.
begin;

-- 1. Extend relay_materials for lifecycle GC (existing rows keep expires_at = NULL).
alter table public.relay_materials
  add column if not exists expires_at timestamptz,
  add column if not exists retired_at timestamptz,
  add column if not exists deleted_at timestamptz;

alter table public.relay_materials drop constraint if exists relay_materials_status_check;
alter table public.relay_materials add constraint relay_materials_status_check check (
  status in (
    'receiving', 'binding', 'ready_provider', 'ready', 'fallback_stored',
    'degraded', 'reupload_required', 'retiring', 'failed', 'deleted'
  )
);

create index if not exists relay_materials_gc_idx
  on public.relay_materials (status, expires_at)
  where status in ('ready', 'retiring') and expires_at is not null;

-- 2. Explicit reclaim for retryable failed sync material tasks.
-- Strictly restricted to execution_mode='sync', status='failed', attempt_count < max_attempts,
-- and exact payload_sha256 match.
create or replace function public.reclaim_failed_sync_material_task_v1(
  p_task_id uuid,
  p_worker_id text,
  p_lease_seconds integer,
  p_expected_payload_sha256 text
) returns setof public.relay_material_tasks
language plpgsql security definer set search_path = public as $$
declare
  claimed public.relay_material_tasks%rowtype;
  lease_secs integer := greatest(10, least(coalesce(p_lease_seconds, 180), 1800));
begin
  select * into claimed
    from public.relay_material_tasks
   where id = p_task_id
     and execution_mode = 'sync'
     and status = 'failed'
     and attempt_count < max_attempts
     and payload_sha256 = p_expected_payload_sha256
   for update skip locked;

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
         error = null,
         completed_at = null,
         updated_at = clock_timestamp()
   where id = claimed.id
  returning * into claimed;

  if claimed.task_type = 'parse_source' and claimed.source_material_id is not null then
    update public.relay_materials
       set parse_status = 'running',
           parse_execution = 'sync',
           parse_task_id = claimed.id,
           parse_error = null
     where id = claimed.source_material_id
       and parse_status in ('failed', 'queued', 'running');
  end if;

  return next claimed;
end;
$$;

-- 3. Mark expired, unreferenced data-plane materials as 'retiring' (five-way zero-reference guard).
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
       and not exists (
         select 1 from public.relay_material_lineage l
           join public.relay_materials other on other.id = l.child_material_id
          where l.parent_material_id = m.id
            and other.status <> 'deleted'
       )
       and not exists (
         select 1 from public.relay_material_lineage l
           join public.relay_materials other on other.id = l.parent_material_id
          where l.child_material_id = m.id
            and other.status <> 'deleted'
            and l.relation in ('composite_child', 'materialized_from')
       )
       and not exists (
         select 1 from public.relay_material_tasks t
          where t.source_material_id = m.id
            and t.status in ('queued', 'running')
       )
     order by m.expires_at asc, m.id asc
     limit v_limit
     for update skip locked
  loop
    begin
      update public.relay_materials
         set status = 'retiring',
             retired_at = coalesce(retired_at, clock_timestamp())
       where id = cand.id
         and status = 'ready'
      returning * into updated_row;
      if found then
        return next updated_row;
      end if;
    exception when others then
      -- Concurrent pin triggered protect_pinned_material_v89; skip and retry next sweep.
      if sqlerrm like '%MATERIAL_RESOURCE_PINNED%' then
        continue;
      end if;
      raise;
    end;
  end loop;
end;
$$;

-- 4. Finalize soft deletion after storage bytes are removed (preserves audit row & sha256).
create or replace function public.finalize_deleted_material_v1(
  p_material_id text
) returns boolean
language plpgsql security definer set search_path = public as $$
begin
  -- Re-check active/held pins defensively before marking deleted.
  if exists (
    select 1 from public.relay_material_pins p
     where p.material_id = p_material_id
       and p.status in ('active', 'held')
  ) then
    return false;
  end if;

  update public.relay_materials
     set status = 'deleted',
         deleted_at = coalesce(deleted_at, clock_timestamp())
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

-- 5. Purge expired terminal rows from relay_material_tasks.
create or replace function public.reap_expired_material_tasks_v1(
  p_batch_limit integer default 500
) returns integer
language plpgsql security definer set search_path = public as $$
declare
  v_limit integer := least(5000, greatest(1, coalesce(p_batch_limit, 500)));
  v_deleted integer := 0;
begin
  with targets as (
    select t.id
      from public.relay_material_tasks t
     where t.expires_at is not null
       and t.expires_at <= clock_timestamp()
       and t.status in ('succeeded', 'failed', 'cancelled')
     order by t.expires_at asc, t.id asc
     limit v_limit
     for update skip locked
  ),
  deleted as (
    delete from public.relay_material_tasks t
     using targets x
     where t.id = x.id
     returning t.id
  )
  select count(*)::integer into v_deleted from deleted;

  return coalesce(v_deleted, 0);
end;
$$;

revoke all on function
  public.reclaim_failed_sync_material_task_v1(uuid, text, integer, text),
  public.mark_expired_materials_retiring_v1(integer),
  public.finalize_deleted_material_v1(text),
  public.reap_expired_material_tasks_v1(integer)
  from public, anon, authenticated;

grant execute on function
  public.reclaim_failed_sync_material_task_v1(uuid, text, integer, text),
  public.mark_expired_materials_retiring_v1(integer),
  public.finalize_deleted_material_v1(text),
  public.reap_expired_material_tasks_v1(integer)
  to service_role;

notify pgrst, 'reload schema';
commit;
