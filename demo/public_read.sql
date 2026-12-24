-- =====================================================================
-- DEMO DATABASE ONLY. Never run this against a database with real data.
--
-- Migration 0001 blocks the public (anon) role from every table. The demo
-- dashboard reads with the publishable key, which uses that role, so this
-- file gives it SELECT and nothing else. Row level security stays on, and
-- with no insert, update or delete policy every write is still refused.
--
-- Run it after migrations 0001 and 0002. It stops if it finds snapshots
-- that seed.py did not write.
-- =====================================================================
do $$
begin
    if exists (select 1 from public.account_snapshot where source <> 'demo-seed') then
        raise exception 'account_snapshot holds non-demo rows; refusing to make it public';
    end if;
end;
$$;

do $$
declare
    t text;
begin
    foreach t in array array[
        'rules_config', 'theme_map', 'exit_conditions',
        'account_snapshot', 'positions_snapshot', 'rule_breaches'
    ] loop
        execute format('alter table public.%I enable row level security', t);
        execute format('revoke all on public.%I from anon', t);
        execute format('grant select on public.%I to anon', t);
        execute format('drop policy if exists deny_anon on public.%I', t);
        execute format('drop policy if exists demo_public_read on public.%I', t);
        execute format(
            'create policy demo_public_read on public.%I for select to anon using (true)', t);
    end loop;
end;
$$;
