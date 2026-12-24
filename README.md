# IBKR Portfolio Rules Monitor

A read-only daily check of an Interactive Brokers portfolio against a fixed set
of written rules, which sends a single Telegram digest **only** when a rule
breach is new or has escalated in severity.

On a day when nothing has changed it sends nothing at all. That is the point.
A known breach with a documented glide path is not news, and a bot that pings
daily about it gets muted — at which point the whole system is worthless.

**Live demo:** <https://rules-monitor-demo.netlify.app>

- **Rules:** [`portfolio-rules-v1.md`](portfolio-rules-v1.md) — the specification
- **Test oracle:** [`monitor-fixtures.json`](monitor-fixtures.json) — two
  hand-verified portfolio states with their expected output. When it disagrees
  with the prose, **the fixtures win.**
- **Demo dashboard:** [`dashboard/`](dashboard/) — the source of the live demo, a
  static page showing the result of one run

> This is a public copy of a private tool. Every company, balance and position
> in it is fictional.

![The demo dashboard: two open breaches, rule status, theme exposure and positions](docs/screenshots/dashboard.png)

The same run's Telegram alert. This is a preview drawn from the program's real
output on the demo data, not a phone screenshot:

<img src="docs/screenshots/alert.png" width="420" alt="Alert preview: Healthcare is over its 15% cap and BOLT is over its 15% warning level">

| Rule | Checks | Limit |
|---|---|---|
| 1 | Largest single holding | WARN above 15% of NAV, ACTION above 20% |
| 2 | Exposure to one theme | ACTION above the theme's cap (15% to 40%), WARN from 6/7 of it |
| 3 | Written exit condition | Every holding needs one |
| 4 | Options | Short puts fully cash-secured, long premium at most 2% of NAV |
| 5 | Cash | ACTION below zero, WARN below 5% of NAV |
| 6 | Theme mapping | Every holding belongs to a theme |

The [rules document](portfolio-rules-v1.md) has every threshold and the reasoning.

---

## Try the demo

You need Python 3.10 or newer.

```sh
pip install -r requirements.txt
python seed.py --dry-run
```

That needs no accounts and no network. It evaluates 15 fictional holdings and
prints the digest:

```
📋 Portfolio Rules — 24 Dec 2026
NAV $600,000 · Cash $41,600 (6.9%)

🔴 ACTION
• Healthcare 16.0% NAV (cap 15%) — NEW

🟡 WARN
• BOLT 16.4% NAV (warn 15%) — NEW

✅ Rules 3, 4, 5, 6 clear
```

To see the dashboard, run `python -m http.server --directory dashboard` and open
<http://localhost:8000>. It reads `dashboard/demo-data.json`, which
`python seed.py --export dashboard/demo-data.json` regenerates. The live demo is
that folder, hosted as static files with no database behind it.

### With your own Supabase project

Use a new, empty project. The last SQL file makes its tables publicly readable.

1. In the Supabase SQL editor, run `migrations/0001_initial_schema.sql`,
   `migrations/0002_seed_reference_data.sql` and `demo/public_read.sql`, in that
   order.
2. Copy `.env.example` to `.env` and fill in `SUPABASE_URL` and
   `SUPABASE_SERVICE_ROLE_KEY`.
3. Run `python seed.py`. It should end with `2 open breaches (expected 2)`.
4. Put the project URL and **publishable** key in `dashboard/config.js`.

To send the digest to Telegram, also fill in the two `TELEGRAM_` values and run
`python seed.py --telegram`.

`seed.py` clears the demo tables before each run. It refuses to run against a
database holding snapshots it did not write.

---

## What it deliberately cannot do

These are structural properties, not settings.

1. **It cannot place an order.** No order-placement API is imported anywhere in
   the package, there is no order path, and no flag that could create one.
   `tests/test_no_order_apis.py` walks every module and fails the build if an
   order-transmitting symbol or library ever appears — including the route a
   simple denylist misses, `from somelib.helpers import place_order`.
   The IBKR credential it uses is a *reporting* token that cannot trade.
2. **It never alerts on price.** No P&L, no daily move, no drawdown, no
   percentage-change triggers. It reports rule state only. NAV and cash appear
   once in the digest header as the denominator the ratios are taken against.
3. **It proposes nothing.** No trade suggestions, no commentary, no sentiment,
   no news, and no LLM anywhere in the pipeline. It reports an observed value
   against the threshold it crossed, and stops.
4. **No secrets in the repo.** Environment variables only; `.env` is gitignored.
5. **Nothing during market hours.** It runs on a timer after the US close, and
   sends only when a breach is new or worse. No polling, no streaming, no webhook.

---

## How it works

```
collector    Flex XML -> normalised dict -> Supabase snapshot tables
evaluator    snapshot -> list[Breach]                    (PURE FUNCTION)
dedup        breaches + open rows -> Diff                (PURE FUNCTION)
digest       Diff -> one Telegram message                (PURE FUNCTION)
notifier     record -> send -> stamp                     (the I/O)
```

The evaluator is a pure function: state in, breaches out, no network, no
database, no clock. "Today" is always `snapshot.snapshot_date`, never
`date.today()`. That is what lets the fixtures act as a real oracle, and what
makes a breach reproducible six months later from a stored snapshot.
`tests/test_purity.py` enforces this by AST inspection.

**Ordering matters in the notifier:** record state → send → stamp what was
sent. A send that fails leaves the notification stamp behind, so the next run
sees a severity above what was last notified and retries rather than concluding
"unchanged since yesterday" and swallowing the alert forever. At-least-once is
the deliberate bias — a duplicate is a nuisance, a dropped ACTION alert is the
failure this system exists to prevent.

---

## Setup

### 1. Database

Two migrations, applied in order to the Supabase project:

```
migrations/0001_initial_schema.sql        six tables, RLS + deny-anon on all
migrations/0002_seed_reference_data.sql   thresholds, theme caps, theme map
```

Six tables, exactly as specified: `rules_config`, `theme_map`,
`exit_conditions`, `account_snapshot`, `positions_snapshot`, `rule_breaches`.

Every threshold is a **row**, not a constant in code — tune a limit with an
UPDATE, no deploy required. Per-theme Rule 2 caps live in `rules_config` under
the `theme_cap.` key prefix rather than a seventh table.

`exit_conditions` is deliberately **not** seeded at migration time. Rule 3
reports every position lacking a written invalidation, so an empty table
correctly reports everything from day one.

Rule 6 (added 2026-08-24) reports every position missing from `theme_map` the
same way — a held symbol with no row is invisible to Rule 2's theme exposure
math, so an unmapped position is a silent gap in the concentration check, not
just a missing label.

### theme_map / exit_conditions sync (added 2026-08-24)

Every daily run now reconciles both tables against that day's actual holdings,
before evaluating any rule:

| Table | Removes orphans? | Adds new holdings? |
|---|---|---|
| `theme_map` | Yes, automatically | **No** — Rule 2's exposure math would silently misclassify a wrong guess, so a new holding is only surfaced (Rule 6 WARN), never auto-mapped |
| `exit_conditions` | Yes, automatically | Yes — a **blank** row (symbol only). Rule 3 treats "no row" and "row with a NULL invalidation" identically, so this never changes whether Rule 3 breaches; it only pre-seeds the symbol so the user has less to type when writing the real thesis |

Both refuse to run at all when the collected snapshot has zero positions —
that could be a genuine full liquidation or a truncated Flex statement, and
the two are indistinguishable from here, so neither is a case to act on
unattended. See `SupabaseStore.sync_theme_map` / `sync_exit_conditions`.

### 2. The IBKR Flex Query

In Client Portal → **Performance & Reports → Flex Queries**, create an
**Activity Flex Query**. Use your **live** account, not paper — and note the
Flex Web Service is a reporting credential that cannot trade, which is exactly
why the monitor uses it instead of coupling to an IB Gateway session.

Three sections. The left column is what the parser actually reads out of the
XML and is authoritative; the right is roughly how IBKR labels it.

| XML attribute | Section | IBKR field, roughly |
|---|---|---|
| `reportDate`, `total`, `cash` | Net Asset Value (NAV) in Base | Report Date, Total, Cash |
| `currency`, `endingCash` | Cash Report | Currency, Ending Cash |
| `symbol`, `assetCategory`, `currency` | Open Positions | Symbol, Asset Class, Currency |
| `position`, `positionValue` | Open Positions | Quantity, Position Value |
| `levelOfDetail` | Open Positions | Level of Detail |
| `putCall`, `strike`, `expiry`, `multiplier` | Open Positions | Put/Call, Strike, Expiry, Multiplier |
| `positionValueInBase` | Open Positions | Position Value in Base — only needed if you hold non-USD |

Delivery: **Format XML**, **Period = Last Business Day**, Level of Detail
**Summary**. Date format does not matter — both `YYYYMMDD` and `YYYY-MM-DD`
parse.

The **Query ID** is the number beside the saved query, not its name. Generate
the **Flex Web Service token** from the panel on the same page; it lasts up to
a year.

If a field is missing the parser refuses and names it — `no strike`, `putCall`,
`could not find the Net Asset Value section`, `unsupported assetCategory`. Run
it, read the error, add the field. It never guesses, because a monitor that
quietly drops a position reports "no breach" for a book it never fully saw.

### 3. Environment variables

Copy `.env.example` to `.env`, fill it in, and lock it down:

```sh
cp .env.example .env && chmod 600 .env
```

| Variable | Where it comes from |
|---|---|
| `IBKR_FLEX_TOKEN` | Client Portal → Flex Queries → Flex Web Service panel |
| `IBKR_FLEX_QUERY_ID` | The numeric ID beside your saved query |
| `SUPABASE_URL` | `https://<project-ref>.supabase.co` |
| `SUPABASE_SERVICE_ROLE_KEY` | Supabase → Project Settings → API. Bypasses RLS — server-side only, never in client code |
| `TELEGRAM_BOT_TOKEN` | BotFather |
| `TELEGRAM_CHAT_ID` | Your chat with the bot |

Nothing has a default. A missing variable raises at startup rather than
silently falling back to something guessable and failing somewhere less
obvious.

`.env` is sourced as shell by `run.sh`, so no quotes and no spaces around `=`.

There is a helper for the two IBKR values that prompts for the token with
hidden input, so it never reaches a command line, shell history, process list
or log:

```sh
deploy/set-ibkr-credentials.sh
```

### 4. Deploy

Target is the VM at `/opt/portfolio-monitor`, owned by the user the timer runs
as.

```sh
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
chmod 700 run.sh
```

`requirements.txt` pins exact versions including transitives, so a deploy in six
months installs what was tested. The only runtime dependency is `requests`;
everything else is standard library.

> **Python 3.10+.** The code targets 3.10 because the host VM has 3.10.12.
> `models.StrValueEnum` stands in for 3.11's `enum.StrEnum` — see its
> docstring before "modernising" it.

### 5. Schedule

```sh
sudo cp deploy/portfolio-monitor.service deploy/portfolio-monitor.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now portfolio-monitor.timer
```

Fires daily at 06:00 and 16:00 Asia/Singapore, both outside US market hours. The
second run picks up statements IBKR had not finalised by 06:00. **Daily, not weekdays**
— a weekend run re-reads Friday's statement, finds every breach persisting, and
sends nothing. The dedup state machine already handles it, so no calendar logic
is needed anywhere.

`Persistent=true` means a run missed because the VM was down happens on the next
boot instead of being skipped silently. Re-running an unchanged snapshot is safe
by the same argument.

> n8n is **not** the scheduler, despite being the obvious choice on this host.
> n8n 2.x disables `executeCommand` by default, so it cannot run a local script.
> The alternatives — re-enabling it instance-wide, or storing an SSH key in n8n
> — both grant shell access to every workflow on the instance.

---

## Running it

```sh
sudo systemctl start portfolio-monitor.service    # run now, for real
systemctl list-timers portfolio-monitor.timer     # when does it next fire
journalctl -u portfolio-monitor -n 50             # what happened
```

A healthy quiet day looks like this, and sends nothing:

```
Flex statement retrieved on attempt 1
Saved snapshot for 2026-07-27: 9 positions, NAV 262520.00
2026-07-27: 3 breach(es), transitions {NEW: 0, ESCALATED: 0, PERSISTING: 3, ...}, 0 notifying
Nothing new or escalated on 2026-07-27 — sending nothing
```

Exit code is the whole interface: `0` = ran (digest sent, or correctly
withheld), `78` = `.env` missing, anything else = failed. **A failed run sends a
Telegram alert of its own**, because a timer does not watch its own output and a
monitor that silently stops monitoring is worse than none.

The one failure that cannot alert is a broken `.env` or broken Telegram
credentials — you cannot send an alert with the credentials that are themselves
broken. That is a setup-time failure, visible in the journal.

### The digest

Fixed shape:

```
📋 Portfolio Rules — 27 Jul 2026
NAV $262,520 · Cash $47,520 (18.1%)

🔴 ACTION
• Technology 53.1% NAV (cap 35%) — NEW

🟡 WARN
• BOLT 20.0% NAV (warn 15%) — NEW
• Rule 3: 9 positions missing invalidation (due 31 Aug) — NEW

✅ Rules 4, 5 clear
```

Only lines that **caused** the digest to be sent carry a `— NEW` or
`— ESCALATED` marker. A persisting breach appears unmarked, for context, and
never triggers a digest on its own.

### Re-running the evaluator by hand

Both of these are read-only. They print what *would* have been sent, write
nothing, send nothing, and never touch the dedup state — so running them cannot
change what tomorrow's real run does.

```sh
# a day already stored in Supabase
python -m portfolio_monitor --replay 2026-07-27

# a snapshot file — a monitor-fixtures.json entry works as-is
python -m portfolio_monitor --snapshot my-snapshot.json
```

This is how to answer *"if I change this threshold, what would actually have
fired?"* against real history rather than a hypothetical: edit the row in
`rules_config`, then replay a stored day.

The markers are diffed against the genuinely open breaches, so a replay of a day
whose breaches are already known prints:

```
(no digest — nothing here is new or escalated against the currently open breaches)
```

A snapshot file is the canonical shape shared by the parser, the fixtures and
the tables:

```json
{
  "snapshot_date": "2026-07-30",
  "account": { "nav": 262520.00, "cash": 47520.00 },
  "positions": [
    { "symbol": "BOLT", "asset_class": "STK", "market_value": 52500.00 },
    { "symbol": "KITE", "asset_class": "OPT", "market_value": 4500.00,
      "option": { "right": "CALL", "direction": "LONG", "strike": 90.0,
                  "expiry": "2027-01-15", "contracts": 1 } }
  ],
  "exit_conditions": [
    { "symbol": "BOLT", "thesis": "...", "invalidation": "close below $40 weekly",
      "review_by": "2026-08-31" }
  ]
}
```

---

## Development

```sh
pip install -e ".[dev]"
python -m pytest        # 219 tests
python -m ruff check .
python -m ruff format .
```

No test touches IBKR, Supabase or Telegram — every network call is mocked.

The tests worth knowing about:

| File | What it protects |
|---|---|
| `test_evaluator.py` | Both fixtures reproduce exactly — same rules, subjects, severities, no extras |
| `test_notifier.py` | The `dedup_test` sequence produces `[1, 0, 1]`. The brief calls this the single most important behavioural test in the suite |
| `test_no_order_apis.py` | Prohibition #1, enforced by the build rather than by good intentions |
| `test_purity.py` | The evaluator makes no network, database or clock call |
| `test_digest.py` | The rendered digest matches the specified format byte for byte |
| `test_seed.py` | The demo has exactly two breaches, and the seed never touches a database it did not fill |
| `test_safe_xml.py` | A billion-laughs payload is refused before a parser sees it |

### Things that look like bugs but are not

Each of these is forced by the fixture oracle or by an explicit decision. All
are documented at the site in code. Do not "fix" them without re-running the
fixtures.

- **Rule 1 compares with strict `>` on the unrounded ratio.** BOLT at
  0.199985 must be WARN, not ACTION. A `>=`, or a round-then-compare, is wrong.
  The digest displays `20.0%` for that same value — display rounding, not the
  comparison.
- **Theme exposure excludes options.** Including them gives 0.5960 against an
  expected 0.5780.
- **Rule 2's WARN band is proportional to each theme's cap** (six sevenths), not
  a fixed number of points. A fixed band was tried and falsified by the
  fixtures.
- **Rule 5b is suppressed when cash is negative.** A margin debit is reported
  once, by 5a, not twice.
- **Rule 4a needs a short put to exist**, otherwise `SUM(0) > negative cash` is
  trivially true and reports a failure for puts that do not exist.
- **Rule 3 counts distinct symbols**, so a stock and an option on the same
  underlying count once.
- **Rule 6 never escalates.** Unlike Rule 3 it has no documentation deadline —
  a missing `theme_map` row stays WARN indefinitely rather than becoming
  ACTION over time.

### Schema note

`positions_snapshot` has primary key `(snapshot_date, symbol, asset_class)` as
specified, which permits exactly **one option row per symbol per day**. The
parser therefore *refuses* a statement with colliding keys rather than silently
dropping a leg — losing a short put would silently disable Rules 4a and 4b for
it. Extend the key with a contract identifier if you ever run multiple contracts
per underlying.
