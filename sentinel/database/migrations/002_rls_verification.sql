-- Run after 002_rls_hardening.sql. All statements are read-only except one
-- intentionally denied INSERT inside a rolled-back transaction.

-- 1. Policy inventory: every app table must have scoped SELECT policies and no
--    permissive ALL/true policies.
select schemaname, tablename, policyname, cmd, roles, qual, with_check
from pg_policies
where schemaname = 'public'
order by tablename, policyname;

-- 2. Must return zero rows.
select schemaname, tablename, policyname, cmd, qual, with_check
from pg_policies
where schemaname = 'public'
  and (cmd = 'ALL' or qual = 'true' or with_check = 'true');

-- 3. PUBLIC and anon must have no table grants; authenticated must have SELECT only.
select grantee, table_name, string_agg(privilege_type, ',' order by privilege_type) as privileges
from information_schema.role_table_grants
where table_schema = 'public'
  and grantee in ('PUBLIC', 'anon', 'authenticated')
  and table_name in (
      'users', 'devices', 'device_owners', 'pairing_codes', 'agents',
      'system_metrics', 'network_metrics', 'process_snapshots', 'logs',
      'anomalies', 'alerts', 'risk_events', 'documents', 'document_chunks',
      'rag_queries', 'ai_investigations', 'system_events'
  )
group by grantee, table_name
order by grantee, table_name;

-- 4. service_role must retain ALL privileges on every application table.
select table_name, string_agg(privilege_type, ',' order by privilege_type) as privileges
from information_schema.role_table_grants
where table_schema = 'public'
  and grantee = 'service_role'
  and table_name in (
      'users', 'devices', 'device_owners', 'pairing_codes', 'agents',
      'system_metrics', 'network_metrics', 'process_snapshots', 'logs',
      'anomalies', 'alerts', 'risk_events', 'documents', 'document_chunks',
      'rag_queries', 'ai_investigations', 'system_events'
  )
group by table_name
order by table_name;

-- 5. Authorized access: replace both UUIDs with real auth.users ids. Expected:
--    visible_devices > 0 when ownership rows exist; visible_documents = 0 unless
--    the mapped user is an admin; visible_events = 0 unless admin.
begin;
select set_config('request.jwt.claim.sub', '<authorized-auth-user-uuid>', true);
set local role authenticated;
select count(*) as visible_devices from public.devices;
select count(*) as visible_metrics from public.system_metrics;
select count(*) as visible_documents from public.documents;
select count(*) as visible_events from public.system_events;
rollback;

-- 6. Unauthorized access: a valid authenticated user with no device_owners row.
--    Expected: all counts = 0.
begin;
select set_config('request.jwt.claim.sub', '<unauthorized-auth-user-uuid>', true);
set local role authenticated;
select count(*) as visible_devices from public.devices;
select count(*) as visible_metrics from public.system_metrics;
select count(*) as visible_alerts from public.alerts;
select count(*) as visible_investigations from public.ai_investigations;
rollback;

-- 7. Anonymous access. Expected: permission denied for every SELECT.
begin;
set local role anon;
select count(*) from public.devices;
rollback;

-- 8. Authenticated write attempt. Expected: permission denied.
begin;
select set_config('request.jwt.claim.sub', '<authorized-auth-user-uuid>', true);
set local role authenticated;
insert into public.system_events (ts, level, source, message)
values (now(), 'INFO', 'rls-test', 'must be denied');
rollback;

-- 9. Service-role read. Expected: all rows; the backend uses this role only.
begin;
set local role service_role;
select count(*) as all_devices from public.devices;
rollback;

-- 10. Ownership mapping integrity. Expected zero rows: every ownership row must
--     reference a device and a user profile with a resolvable auth user id.
select o.device_pk, o.user_id, u.auth_user_id
from public.device_owners o
left join public.users u on u.id = o.user_id
left join public.devices d on d.id = o.device_pk
where u.id is null or u.auth_user_id is null or d.id is null;
