-- Model Relay 10.11.0. Apply after 020_continuation_anchor_lifecycle.sql.
-- Preserve the v91 API and record Gemini completion evidence atomically.
begin;

create or replace function public.seal_continuation_context_v91(
    p_args jsonb, p_material_occurrences jsonb, p_historical_bindings jsonb,
    p_safety_seconds integer, p_continuation_binding jsonb, p_anchor_safety_seconds integer
) returns boolean language plpgsql security definer set search_path=public as $$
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
    if not public.validate_request_execution_fence_v71(req,owner,epoch,array['not_sent']) then
        return false;
    end if;
    select * into r from public.relay_requests where id=req for update;
    select * into s from public.relay_sessions where id=r.session_id for update;
    route := s.metadata->'_relay_route';
    topology := r.metadata->'_relay_continuation'->'topology';
    if p_continuation_binding->>'schema_version' is distinct from 'relay-continuation-binding/2'
       or mode is null or mode not in ('stateless_full_replay','stateful_root_init','stateful_anchor_delta')
       or p_anchor_safety_seconds is null or p_anchor_safety_seconds not between 1 and 3600
       or (mode='stateful_anchor_delta') is distinct from (parent is not null)
       or (p_continuation_binding->'store_upstream_state') is distinct from to_jsonb(mode<>'stateless_full_replay')
       or (parent is null and p_continuation_binding->>'upstream_handle' is not null)
       or (mode<>'stateless_full_replay' and (
            topology->'reusable_on_commit' is distinct from 'true'::jsonb
            or topology->>'context_policy' is distinct from 'conversation'
            or coalesce(topology->>'history_mode', 'cumulative') is distinct from 'cumulative'
            or topology->>'parent_head_fingerprint' is distinct from p_continuation_binding->>'parent_head_fingerprint'
            or s.context_policy is distinct from 'conversation'
            or coalesce(s.history_mode, 'cumulative') is distinct from 'cumulative'
            or coalesce(r.material_placement_plan->>'context_policy','conversation')<>'conversation')) then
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
        select * into a from public.relay_continuation_anchors where id=parent for update;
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
        if a.state<>'active' or a.source_request_id is null
           or coalesce(a.is_root_prefix, true) is distinct from true
           or a.expires_at is null or a.expires_at<=clock_timestamp()+make_interval(secs=>p_anchor_safety_seconds)
           or (
               route->>'protocol' = 'gemini_interactions'
               and (
                   route #>> '{protocol_profile,continuation,completion_evidence_version}' = 'gemini-interactions-completion/1'
                   or topology->>'completion_evidence_version' = 'gemini-interactions-completion/1'
               )
               and a.metadata->>'completion_evidence_version' is distinct from 'gemini-interactions-completion/1'
           )
           or a.history_version>r.expected_history_version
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
           or a.turn_chain_digest is distinct from (topology->'turn_prefix_chain'->>(a.covered_turn_count-1))
           or a.upstream_handle is distinct from p_continuation_binding->>'upstream_handle'
           or a.covered_turn_count is distinct from (p_continuation_binding->>'covered_turn_count')::integer then
            raise exception 'CONTINUATION_PARENT_NO_LONGER_USABLE';
        end if;
        if exists (
            select 1 from jsonb_array_elements(a.covered_material_bindings) ref
            where not exists (
                select 1 from jsonb_array_elements(coalesce(p_historical_bindings,'[]'::jsonb)) binding
                where binding->>'material_id'=ref->>'material_id'
                  and binding->>'binding_generation'=ref->>'binding_generation'
                  and binding->>'provider_binding_id' is not distinct from ref->>'provider_binding_id'
                  and binding->>'external_uri' is not distinct from ref->>'external_uri'
            )
        ) then raise exception 'CONTINUATION_PARENT_NO_LONGER_USABLE'; end if;
    end if;

    if r.placement_contract_version='material-placement/2' then
        valid := public.seal_materials_and_dispatch_v89(
            p_args,p_material_occurrences,p_historical_bindings,p_safety_seconds);
    else
        valid := public.seal_cache_and_dispatch_v3(req,(p_args->>'p_binding_version')::integer,
            p_args->>'p_binding_hash',p_args->>'p_payload_hash',owner,epoch);
    end if;
    if not valid then return false; end if;

    if parent is not null then
        if a.expires_at<=clock_timestamp()+make_interval(secs=>p_anchor_safety_seconds) then
            raise exception 'CONTINUATION_PARENT_NO_LONGER_USABLE';
        end if;
        insert into public.relay_anchor_pins(request_id, anchor_id, status, hold_until, released_at)
        values(req, parent, 'active', null, null)
        on conflict (request_id, anchor_id) do update
            set status = 'active', hold_until = null, released_at = null;
    end if;
    update public.relay_requests
       set sealed_continuation_binding = p_continuation_binding,
           continuation_binding_version = p_continuation_binding->>'schema_version',
           continuation_binding_hash = p_continuation_binding->>'binding_hash',
           parent_anchor_id = parent
     where id = req;
    if not public.validate_request_execution_fence_v71(req,owner,epoch,array['dispatch_started']) then
        raise exception 'EXECUTION_FENCE_LOST';
    end if;
    return true;
end;
$$;

create or replace function public.complete_continuation_context_v91(
    p_args jsonb, p_material_occurrences jsonb, p_anchor jsonb
) returns boolean language plpgsql security definer set search_path=public as $$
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
    select * into r from public.relay_requests where id=req for update;
    if r.status='succeeded' and r.session_id=(p_args->>'p_session_id')::uuid
       and exists(select 1 from public.relay_continuation_anchors where source_request_id=req) then
        return true;
    end if;
    if not public.validate_request_execution_fence_v71(req,owner,epoch,array['result_stored']) then
        return false;
    end if;
    select * into s from public.relay_sessions where id=r.session_id for update;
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
       or s.context_policy is distinct from 'conversation' or coalesce(s.history_mode, 'cumulative') is distinct from 'cumulative'
       or s.history_version is distinct from r.expected_history_version
       or p_args->>'p_history_object_id' is null
       or nullif(btrim(p_anchor->>'upstream_handle'),'') is null
       or p_anchor->>'upstream_handle' is distinct from r.provider_response_id
       or r.provider_response_id is distinct from p_args->>'p_provider_response_id'
       or (p_anchor->>'covered_turn_count')::integer is distinct from r.expected_history_version+1
       or p_anchor->>'connection_spec_hash' is distinct from s.metadata->'_relay_route'->>'connection_spec_hash'
       or p_anchor->>'account_scope_hash' is distinct from s.metadata->'_relay_route'->>'account_scope_id'
       or coalesce(p_anchor->>'head_fingerprint','') !~ '^[0-9a-f]{64}$'
       or coalesce(p_anchor->>'turn_chain_digest','') !~ '^[0-9a-f]{64}$'
       or jsonb_typeof(p_anchor->'covered_material_bindings') is distinct from 'array'
       or p_anchor->>'expires_at' is null then
        raise exception 'CONTINUATION_ANCHOR_COMMIT_INVALID';
    end if;

    if r.placement_contract_version='material-placement/2' then
        valid := public.complete_material_request_v89(p_args,p_material_occurrences);
    else
        valid := public.complete_relay_request_v66(req,s.id,r.expected_history_version,
            p_args->>'p_history_object_id',p_args->>'p_result_object_id',p_args->>'p_output_object_id',
            p_args->'p_compact_result',p_args->>'p_provider_response_id',owner,epoch);
    end if;
    if not valid then return false; end if;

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
        id,source_request_id,tenant_id,conversation_hash,session_id,parent_anchor_id,
        history_version,head_fingerprint,turn_chain_digest,upstream_handle,
        provider,connection_id,account_scope_hash,connection_spec_hash,
        state,expires_at,covered_turn_count,covered_material_bindings,
        anchor_class,affinity_epoch,protocol,model,
        is_root_prefix,covered_materials_digest,metadata,updated_at
    ) values (
        req,req,r.tenant_id,r.conversation_hash,s.id,parent,
        r.expected_history_version+1,p_anchor->>'head_fingerprint',p_anchor->>'turn_chain_digest',p_anchor->>'upstream_handle',
        r.provider,r.connection_id,p_anchor->>'account_scope_hash',p_anchor->>'connection_spec_hash',
        'active',(p_anchor->>'expires_at')::timestamptz,(p_anchor->>'covered_turn_count')::integer,p_anchor->'covered_material_bindings',
        v_anchor_class,
        nullif(p_anchor->>'affinity_epoch', '')::bigint,
        coalesce(p_anchor->>'protocol', s.metadata->'_relay_route'->>'protocol'),
        coalesce(p_anchor->>'model', r.model),
        coalesce((p_anchor->>'is_root_prefix')::boolean, true),
        p_anchor->>'covered_materials_digest',
        case when v_completion_evidence is null then '{}'::jsonb
             else jsonb_build_object('completion_evidence_version',v_completion_evidence) end,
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

    -- Enforce per-session max_active_anchors_per_session quota while keeping the
    -- newest committed anchor and skipping any pinned anchors in relay_anchor_pins.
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

notify pgrst, 'reload schema';
commit;
