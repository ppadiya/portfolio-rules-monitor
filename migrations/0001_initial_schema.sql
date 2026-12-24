-- =====================================================================
-- Portfolio Rules Monitor — initial schema
-- Migration : 0001_initial_schema
-- Target    : Supabase project <project-ref> (ap-southeast-1)
-- Spec      : portfolio-rules-v1.md (effective 2026-07-30)
--
-- READ-ONLY MONITOR.
-- There is deliberately no orders table, no order-intent table, no
-- "proposed trade" column and no staging area for anything transmittable.
-- Hard prohibition #1: the system must be structurally incapable of
-- placing orders. That prohibition starts here, in the schema. If a
-- future migration adds a table that describes an order, this monitor has
-- become something else.
--
-- Six tables, exactly as specified in the brief:
--   rules_config, theme_map, exit_conditions,
--   account_snapshot, positions_snapshot, rule_breaches
--
-- This file expects to run inside a transaction supplied by the caller
-- (Supabase apply_migration, or `psql -1 -f`). It deliberately does not
-- open its own: theme_map's sum-to-1.0 check is a DEFERRABLE constraint
-- trigger that fires at COMMIT, and nesting BEGIN inside the runner's
-- transaction would commit it early.
-- =====================================================================

-- ---------------------------------------------------------------------
-- rules_config
--
-- Every threshold is a ROW, never a Python constant. Tuning a threshold
-- must not require editing code or re-importing an n8n workflow.
--
-- Two value columns because the config is genuinely mixed-type: the
-- thresholds are numeric but r3_grace_until is a date. A single text
-- column would push casting into the application and lose the ability to
-- sanity-check numbers in SQL.
--
-- Per-theme Rule 2 caps also live here, under the reserved key prefix
-- 'theme_cap.' (e.g. 'theme_cap.Technology'). The brief specifies six
-- tables and a seventh theme_caps table would break that, so the caps are
-- carried as config rows — which is also what they are: tunable numbers.
-- ---------------------------------------------------------------------
create table if not exists public.rules_config (
    key         text primary key,
    num_value   numeric,
    text_value  text,
    description text        not null,
    updated_at  timestamptz not null default now(),

    -- exactly one of the two value columns is populated
    constraint rules_config_exactly_one_value
        check ((num_value is not null) <> (text_value is not null))
);

comment on table public.rules_config is
    'Rule thresholds as tunable rows. Keys prefixed theme_cap. are per-theme Rule 2 caps.';


-- ---------------------------------------------------------------------
-- theme_map
--
-- A symbol may split across themes with fractional weights summing to 1.0.
-- MAXG is 0.5 Technology + 0.5 Broad Index so that the ETF's tech
-- concentration is counted honestly instead of hiding behind the ticker.
-- Do not "simplify" this to one theme per symbol.
-- ---------------------------------------------------------------------
create table if not exists public.theme_map (
    symbol     text          not null,
    theme      text          not null,
    weight     numeric(6, 4) not null,
    updated_at timestamptz   not null default now(),

    primary key (symbol, theme),

    -- a zero or negative weight is a deletion expressed badly
    constraint theme_map_weight_range check (weight > 0 and weight <= 1)
);

comment on table public.theme_map is
    'Symbol -> theme fractional weights. Weights per symbol must sum to 1.0.';

-- The per-symbol sum-to-1.0 invariant spans rows, so no CHECK can express
-- it. A DEFERRABLE INITIALLY DEFERRED constraint trigger is the right tool:
-- it fires at COMMIT, not per statement, so a multi-row insert of MAXG's
-- two 0.5 legs is legal while an insert of only one of them is not.
-- PostgREST wraps each request in a transaction, so sending both MAXG rows
-- in a single POST works; sending them as two separate requests will
-- correctly fail the first one.
-- search_path is pinned to empty: a trigger function that inherits the
-- caller's search_path can be hijacked by a same-named relation in an
-- earlier schema. Every reference below is schema-qualified; built-ins
-- still resolve because pg_catalog is always searched implicitly.
create or replace function public.theme_map_weights_sum_to_one()
returns trigger
language plpgsql
set search_path = ''
as $$
declare
    offending text;
begin
    select string_agg(symbol || ' sums to ' || total::text, ', ')
      into offending
      from (
          select symbol, sum(weight) as total
            from public.theme_map
           group by symbol
          -- tolerance absorbs numeric(6,4) representation, not sloppy data
          having abs(sum(weight) - 1.0) > 0.0001
      ) bad;

    if offending is not null then
        raise exception 'theme_map weights must sum to 1.0 per symbol (%)', offending
            using errcode = 'check_violation';
    end if;

    return null;
end;
$$;

drop trigger if exists theme_map_weights_sum_to_one_trg on public.theme_map;
create constraint trigger theme_map_weights_sum_to_one_trg
    after insert or update or delete on public.theme_map
    deferrable initially deferred
    for each row
    execute function public.theme_map_weights_sum_to_one();

-- Standing check query, for eyeballing outside a transaction.
-- Correct state is zero rows.
--
-- security_invoker is mandatory here: a Postgres view defaults to running
-- with its CREATOR's privileges, which would let the view read theme_map
-- straight through the RLS policy that denies anon. The view must inherit
-- the caller's permissions, not ours.
create or replace view public.theme_map_weight_check
with (security_invoker = on) as
    select symbol, sum(weight) as total_weight
      from public.theme_map
     group by symbol
    having abs(sum(weight) - 1.0) > 0.0001;


-- ---------------------------------------------------------------------
-- exit_conditions
--
-- Rule 3. thesis/invalidation are nullable on purpose: the rule predicate
-- explicitly tests `invalidation IS NULL`, so a half-filled row must be
-- storable and must read as a breach. Making the column NOT NULL would
-- make the breach unrepresentable and quietly delete the rule.
-- ---------------------------------------------------------------------
create table if not exists public.exit_conditions (
    symbol       text primary key,
    thesis       text,
    invalidation text,
    review_by    date,
    created_at   timestamptz not null default now(),
    updated_at   timestamptz not null default now()
);

comment on table public.exit_conditions is
    'Rule 3: written thesis + falsifiable invalidation per open position.';
comment on column public.exit_conditions.invalidation is
    'Nullable by design — Rule 3 tests IS NULL. A price level, a fundamental metric or a date. Never "if the story changes".';


-- ---------------------------------------------------------------------
-- account_snapshot — one row per trading day
-- ---------------------------------------------------------------------
create table if not exists public.account_snapshot (
    snapshot_date        date primary key,
    nav                  numeric(18, 2) not null,
    cash                 numeric(18, 2) not null,   -- may be negative: Rule 5a
    gross_position_value numeric(18, 2) not null,
    source               text           not null default 'flex',
    created_at           timestamptz    not null default now(),

    -- every rule divides by NAV; a zero or negative NAV is bad data, not a
    -- portfolio state, and must fail loudly rather than produce nonsense
    constraint account_snapshot_nav_positive check (nav > 0)
);

comment on table public.account_snapshot is
    'Daily NAV / cash / gross position value from the IBKR Flex statement.';


-- ---------------------------------------------------------------------
-- positions_snapshot — one row per symbol per asset class per day
--
-- CAVEAT, deliberate and specified: the primary key is
-- (snapshot_date, symbol, asset_class). That permits exactly ONE option
-- row per symbol per day. Two open KITE contracts on the same date cannot
-- both be stored. The collector therefore refuses to write a colliding
-- row rather than silently dropping a leg — a monitor that silently loses
-- a short put is worse than one that fails. See README for the migration
-- to add if the wheel ever runs more than one contract per underlying.
-- ---------------------------------------------------------------------
create table if not exists public.positions_snapshot (
    snapshot_date    date           not null,
    symbol           text           not null,
    asset_class      text           not null,
    market_value     numeric(18, 2) not null,
    quantity         numeric(18, 4),

    -- option leg detail; all NULL for asset_class = 'STK'
    option_right     text,
    option_direction text,
    option_strike    numeric(18, 4),
    option_expiry    date,
    option_contracts integer,

    created_at       timestamptz    not null default now(),

    primary key (snapshot_date, symbol, asset_class),

    constraint positions_snapshot_right
        check (option_right is null or option_right in ('CALL', 'PUT')),
    constraint positions_snapshot_direction
        check (option_direction is null or option_direction in ('LONG', 'SHORT')),

    -- An OPT row must carry a full contract description, because Rule 4a
    -- needs strike x 100 x contracts and Rule 4d needs right + direction.
    -- A non-OPT row must carry none of it.
    constraint positions_snapshot_option_shape check (
        (    asset_class  = 'OPT'
         and option_right     is not null
         and option_direction is not null
         and option_strike    is not null
         and option_contracts is not null)
        or
        (    asset_class <> 'OPT'
         and option_right     is null
         and option_direction is null
         and option_strike    is null
         and option_expiry    is null
         and option_contracts is null)
    )
);

comment on table public.positions_snapshot is
    'Daily open positions. One row per (date, symbol, asset_class) — see PK caveat in migration 0001.';


-- ---------------------------------------------------------------------
-- rule_breaches — the dedup layer
--
-- This table exists to answer exactly one question: "was this breach open
-- yesterday, and at what severity?" Everything else is bookkeeping.
--
-- A breach is identified by (rule, subject) — e.g. ('1','BOLT'),
-- ('2','Technology'), ('3','ALL'), ('5a','CASH'). A row is OPEN from
-- the day the breach first appears until the day it stops appearing in the
-- evaluation, then RESOLVED. severity is the CURRENT severity; it is
-- updated in place on escalation and de-escalation alike, because a
-- de-escalated breach that later re-escalates must alert again.
--
-- last_notified_on / notified_severity record what was actually pushed to
-- the phone, which is what makes a same-day re-run idempotent: the runner
-- refuses to send twice for one snapshot_date.
-- ---------------------------------------------------------------------
create table if not exists public.rule_breaches (
    id                bigint generated always as identity primary key,

    rule              text        not null,   -- '1','2','3','4a','4b','4c','4d','5a','5b'
    subject           text        not null,   -- 'BOLT' | 'Technology' | 'ALL' | 'CASH'
    severity          text        not null,   -- current severity
    observed          numeric     not null,   -- ratio, dollar amount or count, per rule
    threshold         numeric     not null,

    status            text        not null default 'OPEN',
    first_seen        date        not null,
    last_seen         date        not null,
    resolved_on       date,

    last_notified_on  date,
    notified_severity text,

    created_at        timestamptz not null default now(),
    updated_at        timestamptz not null default now(),

    constraint rule_breaches_severity
        check (severity in ('WARN', 'ACTION')),
    constraint rule_breaches_notified_severity
        check (notified_severity is null or notified_severity in ('WARN', 'ACTION')),
    constraint rule_breaches_status
        check (status in ('OPEN', 'RESOLVED')),
    constraint rule_breaches_resolved_shape check (
        (status = 'OPEN'     and resolved_on is null) or
        (status = 'RESOLVED' and resolved_on is not null)
    ),
    constraint rule_breaches_seen_order
        check (last_seen >= first_seen)
);

comment on table public.rule_breaches is
    'Dedup state machine. At most one OPEN row per (rule, subject); history retained as RESOLVED rows.';

-- The dedup key. A partial unique index rather than a plain one so that
-- historical RESOLVED rows for the same (rule, subject) can accumulate:
-- BOLT may breach Rule 1, clear, and breach again next quarter, and both
-- episodes are worth keeping.
create unique index if not exists rule_breaches_one_open_per_subject
    on public.rule_breaches (rule, subject)
    where status = 'OPEN';

-- Supports "what did we send recently" and the same-day idempotency check.
create index if not exists rule_breaches_last_seen_idx
    on public.rule_breaches (last_seen desc);


-- =====================================================================
-- Row Level Security
--
-- Only server-side code (service_role, which bypasses RLS) touches these
-- tables. The anon key is public by definition, so every table gets RLS
-- plus an explicit deny-anon policy. With RLS on and no permissive policy
-- for `authenticated`, that role is denied by default as well.
-- =====================================================================
alter table public.rules_config       enable row level security;
alter table public.theme_map          enable row level security;
alter table public.exit_conditions    enable row level security;
alter table public.account_snapshot   enable row level security;
alter table public.positions_snapshot enable row level security;
alter table public.rule_breaches      enable row level security;

drop policy if exists deny_anon on public.rules_config;
create policy deny_anon on public.rules_config
    for all to anon using (false) with check (false);

drop policy if exists deny_anon on public.theme_map;
create policy deny_anon on public.theme_map
    for all to anon using (false) with check (false);

drop policy if exists deny_anon on public.exit_conditions;
create policy deny_anon on public.exit_conditions
    for all to anon using (false) with check (false);

drop policy if exists deny_anon on public.account_snapshot;
create policy deny_anon on public.account_snapshot
    for all to anon using (false) with check (false);

drop policy if exists deny_anon on public.positions_snapshot;
create policy deny_anon on public.positions_snapshot
    for all to anon using (false) with check (false);

drop policy if exists deny_anon on public.rule_breaches;
create policy deny_anon on public.rule_breaches
    for all to anon using (false) with check (false);

-- Supabase grants table privileges to anon by default; RLS is the real
-- boundary but there is no reason for the grant to exist at all here.
revoke all on public.rules_config       from anon;
revoke all on public.theme_map          from anon;
revoke all on public.exit_conditions    from anon;
revoke all on public.account_snapshot   from anon;
revoke all on public.positions_snapshot from anon;
revoke all on public.rule_breaches      from anon;
revoke all on public.theme_map_weight_check from anon;
