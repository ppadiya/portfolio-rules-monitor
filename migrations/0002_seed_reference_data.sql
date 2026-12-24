-- =====================================================================
-- Portfolio Rules Monitor — reference data seed
-- Migration : 0002_seed_reference_data
--
-- Source of truth: monitor-fixtures.json (theme_map, theme_caps,
-- rules_config). Those values are the test oracle, so the database must
-- agree with them exactly or the evaluator will pass its tests and then
-- behave differently in production.
--
-- Idempotent: re-running updates values in place rather than erroring.
-- exit_conditions is deliberately NOT seeded — all positions missing an
-- invalidation is the correct day-one state and Rule 3 is supposed to nag
-- about it until 2026-08-31.
--
-- ---------------------------------------------------------------------
-- TWO AMBIGUITIES IN portfolio-rules-v1.md, RESOLVED BY DECISION
-- (2026-07-27). Recorded here because the numbers below only make sense
-- with these readings.
--
-- 1. Rule 2 states global thresholds (WARN > 0.30, ACTION > 0.35) AND a
--    per-theme cap table (Industrials 0.15, Broad Index 0.40, ...). These
--    disagree: under the global reading Industrials at 20% never alerts and
--    its cap is decorative. Resolution: the theme's OWN cap is the ACTION
--    threshold, and WARN sits at cap * (r2_warn / r2_action) — six
--    sevenths of the cap. For Technology (cap 0.35) that is exactly
--    0.30, reproducing the rules file's literal pair; for every other
--    theme it makes the cap operative. r2_warn and r2_action are kept as
--    the anchor pair defining the warn band, not as absolute thresholds.
--
--    The band is PROPORTIONAL rather than a fixed 5 points because the
--    fixtures rule the fixed version out: DELT puts Healthcare at 12.00%
--    of NAV against a 0.15 cap, and fixture 1 expects no Healthcare
--    breach. A fixed 5-point band warns above 0.10 and would emit one;
--    six sevenths warns above 0.1286 and correctly stays silent.
--
-- 2. Rule 3 prose specifies WARN "until" the 2026-08-31 documentation
--    deadline and is silent afterwards. Resolution: WARN on or before
--    r3_grace_until, ACTION after it. The escalation fires a notification
--    on 1 Sep through the ordinary dedup path — no special case needed.
-- ---------------------------------------------------------------------
--
-- Runs inside a caller-supplied transaction — see the note in 0001.
-- =====================================================================

-- ---------------------------------------------------------------------
-- Thresholds
-- ---------------------------------------------------------------------
insert into public.rules_config (key, num_value, text_value, description) values
    ('r1_entry_cap',                       0.10, null,
     'Rule 1 ENTRY BLOCK: max single-name % NAV after a trade. Pre-trade only; not evaluated by the daily monitor.'),
    ('r1_warn',                            0.15, null,
     'Rule 1 WARN: single-name market value / NAV strictly above this.'),
    ('r1_action',                          0.20, null,
     'Rule 1 ACTION: single-name market value / NAV strictly above this. Trim to <= r1_warn within 5 trading days.'),
    ('r2_warn',                            0.30, null,
     'Rule 2 warn-band anchor. A theme WARNs above cap * (r2_warn / r2_action), i.e. six sevenths of its cap. Proportional, not a fixed 5 points — see migration header for the Healthcare case that decides this.'),
    ('r2_action',                          0.35, null,
     'Rule 2 action anchor. The ACTION threshold for a theme is that theme''s own theme_cap row; this value is the Technology cap and sets the warn-band width.'),
    ('r3_grace_until',                     null, '2026-08-31',
     'Rule 3: date by which the ten grandfathered positions must have a written invalidation. Breach is WARN on or before this date, ACTION after it.'),
    ('r4d_long_premium_cap',               0.02, null,
     'Rule 4d: total long option premium at risk / NAV strictly above this is a breach.'),
    ('r4d_duplicate_underlying_threshold', 0.05, null,
     'Rule 4d: long call blocked where underlying stock position / NAV is at or above this.'),
    ('r5b_cash_floor',                     0.05, null,
     'Rule 5b WARN: cash / NAV strictly below this.')
on conflict (key) do update
    set num_value   = excluded.num_value,
        text_value  = excluded.text_value,
        description = excluded.description,
        updated_at  = now();


-- ---------------------------------------------------------------------
-- Rule 2 per-theme caps, carried as config rows under the 'theme_cap.'
-- prefix (see migration 0001 for why they are not a seventh table).
-- ---------------------------------------------------------------------
insert into public.rules_config (key, num_value, text_value, description) values
    ('theme_cap.Technology',        0.35, null, 'Rule 2 cap — Technology. In breach at effective date by design; glide path, not a liquidation order.'),
    ('theme_cap.Broad Index',       0.40, null, 'Rule 2 cap — Broad Index.'),
    ('theme_cap.Ex-US Developed',   0.25, null, 'Rule 2 cap — Ex-US Developed.'),
    ('theme_cap.Industrials',       0.15, null, 'Rule 2 cap — Industrials.'),
    ('theme_cap.Emerging Markets',  0.15, null, 'Rule 2 cap — Emerging Markets.'),
    ('theme_cap.Financials',        0.15, null, 'Rule 2 cap — Financials.'),
    ('theme_cap.Consumer Staples',  0.15, null, 'Rule 2 cap — Consumer Staples.'),
    ('theme_cap.Healthcare',        0.15, null, 'Rule 2 cap — Healthcare.')
on conflict (key) do update
    set num_value   = excluded.num_value,
        text_value  = excluded.text_value,
        description = excluded.description,
        updated_at  = now();


-- ---------------------------------------------------------------------
-- theme_map
--
-- Weights per symbol sum to 1.0; the deferred constraint trigger checks
-- this at COMMIT. MAXG's two 0.5 legs must therefore be inserted in the
-- same transaction, which they are.
--
-- CYAN, EMBR and DELT are included because monitor-fixtures.json includes
-- them (they are held in the stressed fixture). They are scheduled
-- to be exited on 2026-07-30; leaving their mappings in place is harmless
-- — theme exposure is computed from positions actually held.
-- ---------------------------------------------------------------------
insert into public.theme_map (symbol, theme, weight) values
    ('BOLT', 'Technology',        1.0),
    ('BRIX', 'Technology',        1.0),
    ('KITE', 'Technology',        1.0),
    ('HALO', 'Technology',        1.0),
    ('CYAN', 'Technology',        1.0),
    ('MAXG', 'Technology',        0.5),
    ('MAXG', 'Broad Index',       0.5),
    ('GALE', 'Industrials',       1.0),
    ('BAKR', 'Consumer Staples',  1.0),
    ('JIB',  'Emerging Markets',  1.0),
    ('LYNX', 'Financials',        1.0),
    ('EMBR', 'Financials',        1.0),
    ('DELT', 'Healthcare',        1.0)
on conflict (symbol, theme) do update
    set weight     = excluded.weight,
        updated_at = now();


-- ---------------------------------------------------------------------
-- Post-seed assertions. Fail the migration rather than leave the monitor
-- running against reference data that silently disagrees with the rules.
-- ---------------------------------------------------------------------
do $$
declare
    bad_symbol   text;
    cap_count    integer;
    themes_wo_cap text;
begin
    -- every symbol's weights sum to 1.0
    select string_agg(symbol, ', ') into bad_symbol
      from public.theme_map_weight_check;
    if bad_symbol is not null then
        raise exception 'seed failed: theme_map weights do not sum to 1.0 for %', bad_symbol;
    end if;

    -- every theme referenced by theme_map has a Rule 2 cap, otherwise the
    -- evaluator would silently skip that theme
    select string_agg(distinct t.theme, ', ') into themes_wo_cap
      from public.theme_map t
     where not exists (
        select 1 from public.rules_config c
         where c.key = 'theme_cap.' || t.theme
     );
    if themes_wo_cap is not null then
        raise exception 'seed failed: no theme_cap row for %', themes_wo_cap;
    end if;

    select count(*) into cap_count
      from public.rules_config where key like 'theme_cap.%';
    if cap_count <> 8 then
        raise exception 'seed failed: expected 8 theme caps, found %', cap_count;
    end if;
end;
$$;
