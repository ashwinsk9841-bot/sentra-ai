create table if not exists public.device_owners (
    device_pk  uuid not null references public.devices(id) on delete cascade,
    user_id    uuid not null references public.users(id) on delete cascade,
    role       text not null default 'owner' check (role in ('owner', 'viewer', 'admin')),
    created_at timestamptz not null default now(),
    primary key (device_pk, user_id)
);

create index if not exists idx_device_owners_user on public.device_owners (user_id);

create or replace function public.current_app_user_id()
returns uuid
language sql
stable
security definer
set search_path = public
as $$
    select id from public.users where auth_user_id = auth.uid() limit 1;
$$;

create or replace function public.is_admin()
returns boolean
language sql
stable
security definer
set search_path = public
as $$
    select exists (
        select 1 from public.users
        where auth_user_id = auth.uid() and role = 'admin'
    );
$$;

create or replace function public.can_access_device(p_device_id uuid)
returns boolean
language sql
stable
security definer
set search_path = public
as $$
    select public.is_admin() or exists (
        select 1
        from public.device_owners o
        join public.users u on u.id = o.user_id
        where o.device_pk = p_device_id and u.auth_user_id = auth.uid()
    );
$$;

revoke all on function public.current_app_user_id() from public, anon;
revoke all on function public.is_admin() from public, anon;
revoke all on function public.can_access_device(uuid) from public, anon;
grant execute on function public.current_app_user_id() to authenticated, service_role;
grant execute on function public.is_admin() to authenticated, service_role;
grant execute on function public.can_access_device(uuid) to authenticated, service_role;

do $$
declare
    t text;
begin
    foreach t in array array[
        'users', 'devices', 'device_owners', 'pairing_codes', 'agents',
        'system_metrics', 'network_metrics', 'process_snapshots', 'logs',
        'anomalies', 'alerts', 'risk_events', 'documents', 'document_chunks',
        'rag_queries', 'ai_investigations', 'system_events'
    ]
    loop
        execute format('alter table public.%I enable row level security', t);
        execute format('revoke all privileges on table public.%I from public, anon, authenticated', t);
        execute format('grant select on table public.%I to authenticated', t);
        execute format('grant all privileges on table public.%I to service_role', t);
        execute format('drop policy if exists sentinel_authenticated_all on public.%I', t);
    end loop;
end
$$;

drop policy if exists users_self_read on public.users;
drop policy if exists users_self_select on public.users;
drop policy if exists device_owners_self_select on public.device_owners;

do $$
declare
    t text;
    column_name text;
begin
    foreach t in array array[
        'devices', 'agents', 'system_metrics', 'network_metrics',
        'process_snapshots', 'logs', 'anomalies', 'alerts', 'risk_events',
        'ai_investigations'
    ]
    loop
        column_name := case when t = 'devices' then 'id' when t = 'agents' then 'device_pk' else 'device_id' end;
        execute format('drop policy if exists sentra_device_select on public.%I', t);
        execute format(
            'create policy sentra_device_select on public.%I '
            'for select to authenticated using (public.can_access_device(%I))', t, column_name
        );
    end loop;

    foreach t in array array[
        'pairing_codes', 'documents', 'document_chunks', 'rag_queries', 'system_events'
    ]
    loop
        execute format('drop policy if exists sentra_admin_select on public.%I', t);
        execute format(
            'create policy sentra_admin_select on public.%I '
            'for select to authenticated using (public.is_admin())', t
        );
    end loop;
end
$$;

create policy users_self_select on public.users
    for select to authenticated
    using (auth_user_id = auth.uid() or public.is_admin());

create policy device_owners_self_select on public.device_owners
    for select to authenticated
    using (user_id = public.current_app_user_id() or public.is_admin());

alter view public.device_posture set (security_invoker = true);
revoke all privileges on table public.device_posture from public, anon, authenticated;
grant select on table public.device_posture to authenticated;
grant all privileges on table public.device_posture to service_role;

notify pgrst, 'reload schema';
