"""The Telegram digest. Pure: state in, one string out.

The shape is fixed by the brief and is not open to improvement:

    📋 Portfolio Rules — 30 Jul 2026
    NAV $262,520 · Cash $47,520 (18.1%)

    🔴 ACTION
    • Technology 53.1% NAV (cap 35%) — NEW

    🟡 WARN
    • BOLT 20.0% NAV (warn 15%) — NEW
    • BRIX 16.2% NAV (warn 15%) — NEW
    • Rule 3: 9 positions missing invalidation (due 31 Aug)

    ✅ Rules 4, 5 clear

WHAT THIS DELIBERATELY DOES NOT CONTAIN
---------------------------------------
No price, no P&L, no daily move, no drawdown (hard prohibition #2). No
suggestion, no "consider trimming", no commentary of any kind (#3). Every
line is an observed value against the threshold it crossed. NAV and cash
appear once, as the denominator the ratios are taken against — they are the
scale of the book, not its performance.

THE MARKER
----------
The brief says to mark each line NEW or ESCALATED, and its example leaves the
Rule 3 line unmarked. Both are satisfied by marking only the lines that
caused the digest to be sent: a persisting breach appears for context and
carries no marker, so the markers are exactly the day's news. A digest is
never sent for the unmarked lines alone.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from .dedup import Diff
from .evaluator import clear_rules
from .models import ALL_RULE_IDS, Breach, RulesConfig, Severity, Snapshot

# Explicit rather than strftime("%b"): %b is locale-dependent, and a digest
# that reads "30 juil. 2026" because the VM's locale changed is a bug nobody
# would think to look for.
MONTH_ABBREVIATIONS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)

SEVERITY_SECTIONS: tuple[tuple[Severity, str], ...] = (
    (Severity.ACTION, "🔴"),
    (Severity.WARN, "🟡"),
)

BULLET = "•"


def format_digest(snapshot: Snapshot, diff: Diff, config: RulesConfig) -> str:
    """Render one digest. Call only when `diff.should_notify` is true."""
    breaches = diff.current
    markers = diff.markers

    lines = [
        f"📋 Portfolio Rules — {_format_date(snapshot.snapshot_date)}",
        _account_line(snapshot),
    ]

    for severity, emoji in SEVERITY_SECTIONS:
        section = [b for b in breaches if b.severity == severity]
        if not section:
            continue
        lines.extend(["", f"{emoji} {severity.value}"])
        for breach in section:
            marker = markers.get(breach.key)
            suffix = f" — {marker}" if marker else ""
            lines.append(f"{BULLET} {_breach_line(breach, config)}{suffix}")

    clear = _clear_families(breaches)
    if clear:
        noun = "Rules" if len(clear) > 1 else "Rule"
        lines.extend(["", f"✅ {noun} {', '.join(clear)} clear"])

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------


def _account_line(snapshot: Snapshot) -> str:
    account = snapshot.account
    ratio = account.cash / account.nav
    return f"NAV {_money(account.nav)} · Cash {_money(account.cash)} ({_pct(ratio)})"


# ---------------------------------------------------------------------------
# One line per breach
#
# `observed` is polymorphic by rule — a ratio of NAV, a dollar amount or a
# count — so each rule states its own units. Rules 1 and 2 follow the brief's
# example exactly; the rest reuse its shape (subject, observed, threshold in
# parentheses) because the example does not pin them.
# ---------------------------------------------------------------------------


def _breach_line(breach: Breach, config: RulesConfig) -> str:
    if breach.rule in {"1", "2"}:
        return _ratio_line(breach)

    if breach.rule == "3":
        due = _format_day_month(config.r3_grace_until)
        return f"Rule 3: {int(breach.observed)} positions missing invalidation (due {due})"

    if breach.rule == "4a":
        required = _money(breach.observed)
        cash = _money(breach.threshold)
        return f"Rule 4a: short puts require {required} against {cash} cash"

    if breach.rule == "4b":
        return f"Rule 4b: {breach.detail}"

    if breach.rule == "4c":
        return f"{breach.subject} ineligible for short puts ({breach.detail})"

    if breach.rule == "4d":
        if breach.subject == "ALL":
            premium = _pct(breach.observed)
            return f"Rule 4d: long option premium {premium} NAV (cap {_threshold_pct(breach)})"
        holding = _pct(breach.observed)
        return (
            f"{breach.subject} long call duplicates a {holding} NAV holding "
            f"(cap {_threshold_pct(breach)})"
        )

    if breach.rule == "5a":
        return f"Cash {_money(breach.observed)} (margin debit)"

    if breach.rule == "5b":
        return f"Cash {_pct(breach.observed)} NAV (floor {_threshold_pct(breach)})"

    if breach.rule == "6":
        return f"Rule 6: {int(breach.observed)} positions missing theme mapping"

    # Unreachable while ALL_RULE_IDS and this dispatch agree; a new rule must
    # not reach the phone as a bare repr.
    raise ValueError(f"no digest line defined for rule {breach.rule!r}")


def _ratio_line(breach: Breach) -> str:
    """`BOLT 20.0% NAV (warn 15%)` — the brief's exact shape.

    Note that the displayed percentage is rounded for reading while the rule
    was decided on the unrounded ratio. BOLT at 0.199985 renders as 20.0% and
    is correctly a WARN, not an ACTION. Do not "fix" the comparison to match
    the display.
    """
    limit = "cap" if breach.severity is Severity.ACTION else "warn"
    return f"{breach.subject} {_pct(breach.observed)} NAV ({limit} {_threshold_pct(breach)})"


# ---------------------------------------------------------------------------
# Footer
# ---------------------------------------------------------------------------


def _clear_families(breaches: Sequence[Breach]) -> list[str]:
    """Top-level rule numbers with no breach in any of their sub-rules.

    Reported by family ("Rules 4, 5 clear") rather than by sub-rule, per the
    brief's example. A family with one sub-rule breached is not clear, and is
    simply omitted — the breach itself is already listed above.
    """
    families: dict[str, list[str]] = {}
    for rule_id in ALL_RULE_IDS:
        families.setdefault(rule_id[0], []).append(rule_id)

    clear = set(clear_rules(breaches))
    return [family for family, rule_ids in families.items() if set(rule_ids) <= clear]


# ---------------------------------------------------------------------------
# Formatting primitives
# ---------------------------------------------------------------------------


def _format_date(value: date) -> str:
    return f"{value.day} {MONTH_ABBREVIATIONS[value.month - 1]} {value.year}"


def _format_day_month(value: date) -> str:
    return f"{value.day} {MONTH_ABBREVIATIONS[value.month - 1]}"


def _money(value: float) -> str:
    """Whole dollars. Cents in a rules digest are noise."""
    if value < 0:
        return f"-${abs(value):,.0f}"
    return f"${value:,.0f}"


def _pct(ratio: float) -> str:
    return f"{ratio * 100:.1f}%"


def _threshold_pct(breach: Breach) -> str:
    """Thresholds drop a trailing zero: 0.35 -> "35%", 0.12857 -> "12.9%"."""
    text = f"{breach.threshold * 100:.1f}".rstrip("0").rstrip(".")
    return f"{text}%"
