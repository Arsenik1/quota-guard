"""The short usage window (such as 5 hours) in what Hermes reports for a provider account."""

import re
from dataclasses import dataclass, replace

from hermes_sdk.models import AccountUsage

_SHORT = re.compile(r"\bsession\b|five.?hour|\b5\s*-?\s*h(ours?)?\b", re.IGNORECASE)


@dataclass(frozen=True)
class Reading:
    label: str
    used: float
    reset_at: float | None


def short_window(usage: AccountUsage | None, model: str) -> Reading | None:
    """The account's short window for *model*, or None when the provider reports none.

    Some providers report one per model family ("Gemini (5h)", "Claude/GPT (5h)"). The window that names
    the model wins, else the fullest, so an unknown model is never under-reported.
    """
    rows = [
        Reading(row.label, row.used_percent, row.reset_at)
        for row in (usage.windows if usage else ())
        if row.scope == "account" and row.used_percent is not None and _SHORT.search(row.label)
    ]
    named = [row for row in rows if any(word in model.lower() for word in re.findall("[a-z]{3,}", row.label.lower()))]
    return max(named or rows, key=lambda row: row.used, default=None)


def without_false_full(reading: Reading, last: Reading | None) -> Reading:
    """Hermes reports Anthropic's 1% as 100% (hermes-agent#139916). Believe 100% only when the same window was
    already in use at the last reading. If it is full after all, the provider refuses the turn and says so."""
    climbed = last and last.used > 1 and abs((last.reset_at or 0) - (reading.reset_at or 0)) < 60
    return reading if climbed or reading.used < 100 else replace(reading, used=1.0)
