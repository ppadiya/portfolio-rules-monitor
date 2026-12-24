# Portfolio Rules v1

**Effective:** 2026-07-30
**Account:** fictional demo account, NAV basis
**Review cadence:** monthly (rules), daily (breach check, automated)

Every rule below is written as a predicate the monitor can evaluate against a
daily snapshot. If a rule cannot be evaluated by code, it is not a rule — it is
an intention.

> Every ticker, balance and weight in this document is invented. The worked
> example is the `boundary_book` fixture in `monitor-fixtures.json`.

---

## Thresholds at a glance

| Rule | Checks | WARN | ACTION |
|---|---|---|---|
| 1 | Single holding / NAV | > 15% | > 20% |
| 2 | Theme exposure / NAV | > 6/7 of the theme's cap | > the theme's cap |
| 3 | Holdings with no written invalidation | any, until 2026-08-31 | any, after 2026-08-31 |
| 4a | Cash needed if every short put is assigned | — | > cash balance |
| 4b | Rules 1 and 2 after assigning every short put | — | either would breach |
| 4c | Short put on a symbol in an over-cap theme | — | any |
| 4d | Long option premium / NAV | — | > 2% |
| 4d | Long call on a stock already held | — | holding >= 5% of NAV |
| 5a | Cash balance | — | < 0 |
| 5b | Cash / NAV | < 5% | — |
| 6 | Holdings with no theme mapping | any | — |

Rule 1's 10% entry cap and Rules 4e, 5c, 5d and 5e guide decisions before a
trade. A daily snapshot cannot test them, so the monitor does not report them.

---

## Worked example

| Symbol | Market value | % NAV | Theme |
|---|---:|---:|---|
| BOLT | $52,500 | 20.0% | Technology |
| BRIX | $42,500 | 16.2% | Technology |
| MAXG | $24,000 | 9.1% | Broad Index (50% weighted to Technology) |
| BAKR | $22,500 | 8.6% | Consumer Staples |
| JIB | $20,000 | 7.6% | Emerging Markets |
| KITE | $17,500 | 6.7% | Technology |
| HALO | $15,000 | 5.7% | Technology |
| GALE | $12,000 | 4.6% | Industrials |
| LYNX | $9,000 | 3.4% | Financials |
| **Cash** | **$47,520** | **18.1%** | — |
| **NAV** | **$262,520** | | |

**Breaches:** BOLT (Rule 1, WARN — 19.998%, just under the ACTION boundary),
BRIX (Rule 1, WARN), Technology theme at 53.1% (Rule 2, ACTION), all nine
positions missing written invalidation (Rule 3, WARN).

The rules are not retroactive liquidation orders — see the grandfather clause
in Rule 1 and the glide path in Rule 2.

---

## Rule 1 — Single-name exposure

```
observed = position_market_value / nav

ENTRY BLOCK  observed_after_trade > 0.10
WARN         observed > 0.15
ACTION       observed > 0.20  -> trim to <= 0.15 within 5 trading days
```

**Grandfather clause.** Positions held on the effective date that already exceed
the cap are exempt from forced sale. They are instead flagged **NO-ADD**: no
new shares, no averaging down, no short puts that could increase the holding
(see Rule 4). They exit the grandfather state by falling below 15% through
price movement or a discretionary trim on strength — never by a forced sale
into weakness.

**Why 10/15/20:** at $262K NAV, a 10% entry cap sizes positions near $26K and
implies roughly ten positions. That is enough to matter and few enough to know.

---

## Rule 2 — Theme exposure

Themes are assigned in `theme_map`. A symbol may split across themes with
fractional weights summing to 1.0 (this is how MAXG's tech concentration gets
counted honestly rather than hidden behind an ETF ticker).

```
theme_exposure = SUM(position_market_value * theme_weight) / nav

ENTRY BLOCK  theme_exposure_after_trade > 0.35
WARN         theme_exposure > 0.30
ACTION       theme_exposure > 0.35
```

**Theme caps**

| Theme | Cap | Current |
|---|---:|---:|
| Technology | 35% | **53.1%** |
| Broad Index | 40% | 4.6% |
| Ex-US Developed | 25% | 0% |
| Industrials | 15% | 4.6% |
| Emerging Markets | 15% | 7.6% |
| Financials | 15% | 3.4% |
| Consumer Staples | 15% | 8.6% |
| Healthcare | 15% | 0% |

**Glide path.** The Technology breach is closed by directing new capital
elsewhere and by natural drift, not by a forced sale. No
discretionary sale is required. No new capital may enter the theme until it is
at or below 35%.

**Initial `theme_map`**

| Symbol | Theme | Weight |
|---|---|---:|
| BOLT | Technology | 1.0 |
| BRIX | Technology | 1.0 |
| KITE | Technology | 1.0 |
| HALO | Technology | 1.0 |
| MAXG | Technology | 0.5 |
| MAXG | Broad Index | 0.5 |
| GALE | Industrials | 1.0 |
| BAKR | Consumer Staples | 1.0 |
| JIB | Emerging Markets | 1.0 |
| LYNX | Financials | 1.0 |

---

## Rule 3 — Written invalidation

Every open position must have a row in `exit_conditions` containing a
**thesis** and a **falsifiable invalidation**.

```
BREACH  position exists AND (
          no exit_conditions row
          OR invalidation IS NULL
          OR review_by < today
        )
```

An invalidation must be checkable without judgement. Acceptable forms:

- a **price level** — "close below $40 on a weekly basis"
- a **fundamental metric** — "RPO growth below 20% YoY for two consecutive quarters"
- a **date** — "if not profitable by 2027-03-31, exit regardless"

Not acceptable: "if the story changes", "if I lose confidence", "if the sector
turns".

**Deadlines.** New positions require the row before or on the entry date.
Existing positions must be documented by **2026-08-31**. Until then the
monitor emits a daily WARN listing what is missing — the nag is the point.

**Automatic row seeding (added 2026-08-24).** The monitor creates a blank row
(symbol only) for a newly held position and removes the row for a fully
closed one, keyed off the same daily statement Rule 3 itself reads. This does
not weaken the deadline — a blank row still breaches, identically to no row
at all — it only saves retyping the symbol before writing the actual thesis.

---

## Rule 6 — Theme mapping coverage

*Added 2026-08-24, at the monthly-review decision point the "Open questions"
section originally deferred this to. Not part of the original brief.*

Every open position must have a row in `theme_map`. A symbol with no row is
invisible to Rule 2 — its market value never enters theme exposure, so a
concentration breach could go undetected.

```
BREACH  position exists AND no theme_map row for its symbol
```

Always WARN, with no escalation and no documentation deadline — unlike Rule 3,
missing coverage does not become more urgent with time, it just needs fixing.

---

## Rule 4 — Options policy

The wheel (selling cash-secured puts) is permitted, within these limits.

**4a — Cash-secured only.**
```
BREACH  SUM(short_put_strike * 100 * contracts) > cash_balance
```
No margin-secured puts. Ever. If the cash is not sitting there, the position
is leveraged regardless of what the margin calculation says.

**4b — Pre-assignment test.** Before writing any put, simulate assignment of
*every* open short put at its strike simultaneously. If the resulting portfolio
would breach Rule 1 or Rule 2, the write is not permitted.

> Assignment is never a surprise. It is the contracted outcome of the put, so
> its effect on concentration is known on the day the put is written.

**4c — Excluded universe.** Any symbol whose theme exceeds its Rule 2 cap is
ineligible for new short puts. **In the example that excludes BOLT, BRIX, KITE and HALO** —
the entire Technology bucket — until the theme is back under 35%.

**4d — Long options.**
```
BREACH  SUM(long_option_premium_at_risk) / nav > 0.02
BLOCK   long call on symbol where underlying_position / nav >= 0.05
```
The second clause is structural. If you already own 6.7% in the shares, a
leveraged duplicate adds an expiry date and nothing else.

**4e — Strike discipline.** Only write a put at a strike you would accept as an
entry price. Record that strike in the `exit_conditions` thesis at the time of
writing, not afterwards.

---

## Rule 5 — Capital, cash and leverage

**5a — No margin debit.**
```
ACTION  cash_balance < 0
```
Immediate, highest severity. Borrowing to hold equity positions turns a
drawdown into a financed drawdown.

**5b — Cash floor.**
```
WARN  cash_balance / nav < 0.05
```
Roughly $13K at the example NAV. Dry powder is a position, not a leftover.

**5c — Default destination.** All new capital goes to the theme furthest below
its cap until every Rule 2 cap is satisfied. In the example that is
Broad Index (4.6% vs 40%) and Ex-US Developed (0% vs 25%).

**5d — Wrapper.** Check fund domicile and dividend withholding before buying new
broad-market or ex-US exposure.

**5e — Freeze.** No discretionary allocation while any ACTION-level breach is
open. Fix the breach first.

---

## Monitor design principles

These constrain the alerting system as much as the rules constrain the book.

1. **Alert on rule state, never on price.** No "BOLT down 5% today". Price
   alerts recreate exactly the daily-checking reflex the rules exist to remove.
2. **One message per day, post-close.** A digest, not a stream.
3. **The monitor proposes nothing.** It reports observed vs threshold. It does
   not suggest trades. A bot that suggests trades becomes a bot you negotiate
   with.
4. **Deduplicate.** Alert only on new breaches or severity escalation. A breach
   that is known and has a glide path is not news.
5. **Missing documentation is a breach.** Rule 3 gaps appear in the digest with
   the same weight as an exposure breach.

---

## Amendment protocol

Rules change on the monthly review, in writing, with a reason — never on the
day a rule is inconvenient. An amendment made while an ACTION breach is open
is void.
