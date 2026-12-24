"""The rule evaluator: a pure function from portfolio state to breaches.

PURITY CONTRACT — this module must never:
  * make a network call
  * touch a database
  * read the clock

"Today" is `snapshot.snapshot_date`, passed in. That is what makes the
fixtures work as tests, and it is what makes a breach reproducible six months
later from a stored snapshot. `tests/test_purity.py` enforces this by AST
inspection; do not defeat it.

The predicates below are implemented literally from portfolio-rules-v1.md.
Where the fixture oracle (monitor-fixtures.json) contradicts a literal
reading, the fixture wins and the divergence is commented at the site.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import replace

from .models import (
    ALL_RULE_IDS,
    STOCK_ASSET_CLASS,
    Account,
    Breach,
    OptionDirection,
    OptionRight,
    Position,
    RulesConfig,
    Severity,
    Snapshot,
)

# Rule 4a and 4b are written as `strike * 100 * contracts`. Implemented as
# written. OptionDetail.multiplier exists so the collector can reject an
# adjusted contract rather than let this constant silently lie.
SHARES_PER_CONTRACT = 100

_RULE_ORDER = {rule_id: index for index, rule_id in enumerate(ALL_RULE_IDS)}


def evaluate(snapshot: Snapshot, config: RulesConfig) -> list[Breach]:
    """Evaluate every machine-checkable rule against one day's snapshot.

    Returns breaches in a deterministic order (rule, then subject). Order is
    for the digest's benefit only — nothing downstream depends on it.
    """
    if snapshot.account.nav <= 0:
        # Every rule divides by NAV. Refuse rather than emit nonsense.
        raise ValueError(f"NAV must be positive, got {snapshot.account.nav!r}")

    breaches: list[Breach] = [
        *_rule_1_single_name(snapshot, config),
        *_rule_2_theme(snapshot, config),
        *_rule_3_written_invalidation(snapshot, config),
        *_rule_4a_cash_secured(snapshot, config),
        *_rule_4b_pre_assignment(snapshot, config),
        *_rule_4c_excluded_universe(snapshot, config),
        *_rule_4d_long_options(snapshot, config),
        *_rule_5_capital(snapshot, config),
        *_rule_6_theme_mapping(snapshot, config),
    ]
    return sorted(breaches, key=lambda b: (_RULE_ORDER[b.rule], b.subject))


def clear_rules(breaches: Sequence[Breach]) -> list[str]:
    """Rule ids that were evaluated and produced no breach.

    "Clear" means evaluated-and-passed. A rule that could not fire because
    its precondition was absent (Rule 4a with no short puts) still counts as
    clear — the fixtures' `expected_clear` lists confirm this.
    """
    breached = {b.rule for b in breaches}
    return [rule_id for rule_id in ALL_RULE_IDS if rule_id not in breached]


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _exposure_positions(snapshot: Snapshot) -> tuple[Position, ...]:
    """Positions counting toward single-name and theme exposure.

    Everything that is not an option. Excluding options is forced by the
    oracle: fixture 1's Technology exposure is 0.5780, and including the
    KITE long call's $4,500 market value would give 0.5960. Counting a
    derivative's premium as sector exposure would also double-count the
    underlying it is written against.

    Defined as not-an-option rather than equals-STK so that an unfamiliar
    asset class is counted rather than silently dropped. Under-reporting an
    exposure breach is the exact failure this monitor exists to prevent.
    """
    return tuple(p for p in snapshot.positions if not p.is_option)


def _market_value_by_symbol(positions: Sequence[Position]) -> dict[str, float]:
    totals: defaultdict[str, float] = defaultdict(float)
    for position in positions:
        totals[position.symbol] += position.market_value
    return dict(totals)


def _short_puts(snapshot: Snapshot) -> tuple[Position, ...]:
    return tuple(
        p
        for p in snapshot.positions
        if p.option is not None
        and p.option.right == OptionRight.PUT
        and p.option.direction == OptionDirection.SHORT
    )


def _long_options(snapshot: Snapshot) -> tuple[Position, ...]:
    return tuple(
        p
        for p in snapshot.positions
        if p.option is not None and p.option.direction == OptionDirection.LONG
    )


def _theme_exposure(snapshot: Snapshot, config: RulesConfig) -> dict[str, float]:
    """Theme exposure as a fraction of NAV.

    SUM(position_market_value * theme_weight) / nav, per Rule 2. Fractional
    weights are the point: MAXG contributes half its value to Technology
    so the ETF's tech concentration is counted rather than hidden.
    """
    market_values = _market_value_by_symbol(_exposure_positions(snapshot))
    totals: defaultdict[str, float] = defaultdict(float)
    for mapping in config.theme_map:
        value = market_values.get(mapping.symbol)
        if value is not None:
            totals[mapping.theme] += value * mapping.weight
    return {theme: total / snapshot.account.nav for theme, total in totals.items()}


def _themes_by_symbol(config: RulesConfig) -> dict[str, list[str]]:
    themes: defaultdict[str, list[str]] = defaultdict(list)
    for mapping in config.theme_map:
        themes[mapping.symbol].append(mapping.theme)
    return dict(themes)


# ---------------------------------------------------------------------------
# Rule 1 — single-name exposure
# ---------------------------------------------------------------------------


def _rule_1_single_name(snapshot: Snapshot, config: RulesConfig) -> Iterator[Breach]:
    """observed = position_market_value / nav; WARN > 0.15, ACTION > 0.20.

    The comparison is strictly greater-than, on the UNROUNDED ratio. This is
    the fixtures' deliberate boundary case: BOLT at 52,500.00 / 262,520.00 =
    0.199985 must produce WARN. A `>=`, or a round-then-compare, returns
    ACTION and is wrong.

    ENTRY BLOCK (> 0.10) is not evaluated here — it is a pre-trade predicate
    about a hypothetical post-trade portfolio. See ALL_RULE_IDS.

    The grandfather clause is not modelled: it changes what the *human* must
    do about a breach (no forced sale, flagged NO-ADD), not whether the
    breach exists. Both fixtures expect grandfathered positions to be
    reported.
    """
    nav = snapshot.account.nav
    market_values = _market_value_by_symbol(_exposure_positions(snapshot))

    for symbol in sorted(market_values):
        observed = market_values[symbol] / nav
        if observed > config.r1_action:
            yield Breach("1", symbol, observed, config.r1_action, Severity.ACTION)
        elif observed > config.r1_warn:
            yield Breach("1", symbol, observed, config.r1_warn, Severity.WARN)


# ---------------------------------------------------------------------------
# Rule 2 — theme exposure
# ---------------------------------------------------------------------------


def _rule_2_theme(snapshot: Snapshot, config: RulesConfig) -> Iterator[Breach]:
    """ACTION above the theme's own cap; WARN above six sevenths of it.

    See RulesConfig for why the cap is the ACTION threshold rather than the
    global 0.35: the rules file states both, and reading the global figure as
    authoritative would make the Industrials 15% cap unenforceable.

    The warn band is proportional to the cap rather than a fixed five points,
    because fixture 1 expects Healthcare (12.00% against a 15% cap) to stay
    clear. A fixed band would warn above 10% and breach it.
    """
    exposure = _theme_exposure(snapshot, config)
    for theme in sorted(exposure):
        observed = exposure[theme]
        cap = config.theme_caps.get(theme)
        if cap is None:
            # Silently skipping would stop monitoring a theme that is mapped
            # and held. The seed migration asserts this cannot happen.
            raise ValueError(f"no Rule 2 cap configured for theme {theme!r}")

        warn_at = config.theme_warn_threshold(cap)
        if observed > cap:
            yield Breach("2", theme, observed, cap, Severity.ACTION)
        elif observed > warn_at:
            yield Breach("2", theme, observed, warn_at, Severity.WARN)


# ---------------------------------------------------------------------------
# Rule 3 — written invalidation
# ---------------------------------------------------------------------------


def _rule_3_written_invalidation(snapshot: Snapshot, config: RulesConfig) -> Iterator[Breach]:
    """BREACH when a position has no exit_conditions row, a NULL
    invalidation, or a review_by that has passed.

    "Today" is the snapshot date — the evaluator does not read the clock.

    Note the literal predicate: a row with a thesis and an invalidation but a
    NULL review_by is NOT a breach, because `NULL < today` is not true. That
    reads like an oversight in the rules file (an undated review never comes
    due), but it is what is written, so it is what is implemented.

    Counted per distinct symbol among non-option positions: the fixtures
    expect 12 from 13 position rows, the difference being the KITE long call
    sharing a symbol with the KITE shares.
    """
    documented = {e.symbol: e for e in snapshot.exit_conditions}
    missing: list[str] = []

    for symbol in sorted({p.symbol for p in _exposure_positions(snapshot)}):
        entry = documented.get(symbol)
        if (
            entry is None
            or entry.invalidation is None
            or (entry.review_by is not None and entry.review_by < snapshot.snapshot_date)
        ):
            missing.append(symbol)

    if not missing:
        return

    # WARN during the documentation grace period, ACTION after it. The rules
    # file specifies WARN "until" 2026-08-31 and is silent afterwards;
    # escalating was the user's decision (2026-07-27). The escalation reaches
    # the phone through the ordinary dedup path, with no special case.
    severity = Severity.WARN if snapshot.snapshot_date <= config.r3_grace_until else Severity.ACTION
    yield Breach("3", "ALL", float(len(missing)), 0.0, severity, detail=", ".join(missing))


# ---------------------------------------------------------------------------
# Rule 4 — options policy
# ---------------------------------------------------------------------------


def _rule_4a_cash_secured(snapshot: Snapshot, config: RulesConfig) -> Iterator[Breach]:
    """BREACH when SUM(short_put_strike * 100 * contracts) > cash_balance.

    Only evaluated when a short put is actually open. Taken literally against
    fixture 1 — no short puts, cash of -12,500.00 — the predicate `0 > -12500.00`
    is true and would report a cash-securing failure for puts that do not
    exist. The fixture lists 4a as clear, so an empty sum means the rule does
    not apply. A negative cash balance is Rule 5a's business.
    """
    puts = _short_puts(snapshot)
    if not puts:
        return

    required = sum(
        p.option.strike * SHARES_PER_CONTRACT * p.option.contracts
        for p in puts
        if p.option is not None
    )
    if required > snapshot.account.cash:
        yield Breach(
            "4a",
            "ALL",
            required,
            snapshot.account.cash,
            Severity.ACTION,
            detail=f"{len(puts)} short put(s) require ${required:,.0f} secured",
        )


def _simulate_assignment(snapshot: Snapshot, puts: Sequence[Position]) -> Snapshot:
    """Portfolio as it would stand if every open short put were assigned at
    its strike, simultaneously.

    Assignment converts cash into stock at the strike, so NAV is unchanged to
    first order and only the composition moves. The assigned puts disappear;
    remaining options are dropped too, which is a no-op because Rules 1 and 2
    ignore options anyway.
    """
    assigned: defaultdict[str, float] = defaultdict(float)
    cash_spent = 0.0
    for put in puts:
        if put.option is None:  # pragma: no cover - guarded by _short_puts
            continue
        cost = put.option.strike * SHARES_PER_CONTRACT * put.option.contracts
        assigned[put.symbol] += cost
        cash_spent += cost

    market_values = _market_value_by_symbol(_exposure_positions(snapshot))
    for symbol, cost in assigned.items():
        market_values[symbol] = market_values.get(symbol, 0.0) + cost

    positions = tuple(
        Position(symbol, STOCK_ASSET_CLASS, value)
        for symbol, value in sorted(market_values.items())
    )
    account = Account(nav=snapshot.account.nav, cash=snapshot.account.cash - cash_spent)
    return replace(snapshot, positions=positions, account=account)


def _rule_4b_pre_assignment(snapshot: Snapshot, config: RulesConfig) -> Iterator[Breach]:
    """Simulate assignment of every open short put at once; breach if the
    resulting portfolio would breach Rule 1 or Rule 2.

    Rule 4b is written as a pre-trade gate ("before writing any put"). Applied
    to a daily snapshot it becomes: the puts already open would, if assigned
    together, put the book outside its own limits.

    Implemented literally, which makes it broad while an exposure breach is
    already open — with Technology over cap, any short put in that theme
    trips this. That breadth is the rule's stated intent: it is described as
    the rule that would have prevented the BOLT assignment.
    """
    puts = _short_puts(snapshot)
    if not puts:
        return

    simulated = _simulate_assignment(snapshot, puts)
    would_breach = [
        *_rule_1_single_name(simulated, config),
        *_rule_2_theme(simulated, config),
    ]
    if not would_breach:
        return

    subjects = ", ".join(f"Rule {b.rule} {b.subject}" for b in would_breach)
    yield Breach(
        "4b",
        "ALL",
        float(len(would_breach)),
        0.0,
        Severity.ACTION,
        detail=f"simultaneous assignment would breach: {subjects}",
    )


def _rule_4c_excluded_universe(snapshot: Snapshot, config: RulesConfig) -> Iterator[Breach]:
    """A symbol whose theme exceeds its Rule 2 cap is ineligible for short puts."""
    puts = _short_puts(snapshot)
    if not puts:
        return

    exposure = _theme_exposure(snapshot, config)
    themes_by_symbol = _themes_by_symbol(config)

    for symbol in sorted({p.symbol for p in puts}):
        over_cap = [
            (theme, exposure.get(theme, 0.0), config.theme_caps[theme])
            for theme in themes_by_symbol.get(symbol, [])
            if theme in config.theme_caps and exposure.get(theme, 0.0) > config.theme_caps[theme]
        ]
        if not over_cap:
            continue

        # Report the worst overshoot when a symbol spans several themes, so
        # that (rule, subject) stays unique for dedup.
        theme, observed, cap = max(over_cap, key=lambda item: item[1] - item[2])
        yield Breach(
            "4c",
            symbol,
            observed,
            cap,
            Severity.ACTION,
            detail=f"{theme} is over its cap",
        )


def _rule_4d_long_options(snapshot: Snapshot, config: RulesConfig) -> Iterator[Breach]:
    """Two clauses, both reported under rule id 4d.

    BREACH  SUM(long_option_premium_at_risk) / nav > 0.02
    BLOCK   long call on symbol where underlying_position / nav >= 0.05

    "Premium at risk" is read as the current market value of the long
    options: what is lost if they expire worthless.

    The second clause compares with >=, not >, exactly as written. The
    fixture confirms it fires for KITE at 0.0700 against 0.05.
    """
    nav = snapshot.account.nav
    longs = _long_options(snapshot)

    if longs:
        observed = sum(p.market_value for p in longs) / nav
        if observed > config.r4d_long_premium_cap:
            yield Breach(
                "4d",
                "ALL",
                observed,
                config.r4d_long_premium_cap,
                Severity.ACTION,
                detail=f"{len(longs)} long option position(s)",
            )

    stock_values = _market_value_by_symbol(_exposure_positions(snapshot))
    call_symbols = sorted(
        {p.symbol for p in longs if p.option is not None and p.option.right == OptionRight.CALL}
    )
    for symbol in call_symbols:
        observed = stock_values.get(symbol, 0.0) / nav
        if observed >= config.r4d_duplicate_underlying_threshold:
            yield Breach(
                "4d",
                symbol,
                observed,
                config.r4d_duplicate_underlying_threshold,
                Severity.ACTION,
                detail="long call duplicates an existing underlying holding",
            )


# ---------------------------------------------------------------------------
# Rule 5 — capital, cash and leverage
# ---------------------------------------------------------------------------


def _rule_5_capital(snapshot: Snapshot, config: RulesConfig) -> Iterator[Breach]:
    """5a: ACTION when cash < 0.  5b: WARN when cash / nav < 0.05.

    5b is evaluated only when cash is non-negative. Fixture 1 has cash of
    -12,500.00 — a ratio of -5.00%, plainly below the 5% floor — yet lists 5b
    as clear. So a margin debit is reported once, at ACTION, by 5a; it does
    not also generate a redundant WARN about being under the cash floor.
    5c, 5d and 5e are not snapshot-checkable and are not evaluated.
    """
    cash = snapshot.account.cash

    if cash < 0:
        yield Breach("5a", "CASH", cash, 0.0, Severity.ACTION)
        return

    observed = cash / snapshot.account.nav
    if observed < config.r5b_cash_floor:
        yield Breach("5b", "CASH", observed, config.r5b_cash_floor, Severity.WARN)


# ---------------------------------------------------------------------------
# Rule 6 — theme mapping coverage (not in the original brief; added
# 2026-08-24 by user decision, see models.ALL_RULE_IDS)
# ---------------------------------------------------------------------------


def _rule_6_theme_mapping(snapshot: Snapshot, config: RulesConfig) -> Iterator[Breach]:
    """BREACH when a held non-option symbol has no theme_map row.

    Mirrors Rule 3's shape exactly (one aggregate breach, symbols in `detail`)
    but checks `theme_map` coverage instead of `exit_conditions` coverage. An
    unmapped symbol is invisible to Rule 2 — its market value never enters
    _theme_exposure — so this is the check that makes Rule 2 trustworthy
    rather than silently partial.

    Always WARN, no grace-period escalation: unlike Rule 3, the brief never
    described a documentation deadline for theme_map, so none is invented.
    """
    mapped = {mapping.symbol for mapping in config.theme_map}
    missing = sorted({p.symbol for p in _exposure_positions(snapshot)} - mapped)

    if not missing:
        return

    yield Breach("6", "ALL", float(len(missing)), 0.0, Severity.WARN, detail=", ".join(missing))
