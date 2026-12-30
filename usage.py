"""Pick the short usage window that applies to a model, from what Hermes reports for its provider."""

import re
from dataclasses import dataclass

from hermes_sdk.models import AccountUsage

_SHORT = re.compile(r"\bsession\b|five.?hour|\b5\s*-?\s*h(?:ours?|r)?\b", re.IGNORECASE)


@dataclass(frozen=True)
class Reading:
    used: float
    reset_at: float | None
    label: str


def short_window(usage: AccountUsage | None, model: str) -> Reading | None:
    """The account's short window, or None when the provider reports none.

    A provider can report one short window per model family ("Gemini (5h)", "Claude/GPT (5h)"). The one
    that names the model wins; otherwise the fullest, so an unknown model is never under-reported.
    """
    if usage is None:
        return None
    rows = [
        Reading(float(row.used_percent), row.reset_at, row.label)
        for row in usage.windows
        if row.used_percent is not None and row.scope == "account" and _SHORT.search(row.label)
    ]
    if not rows:
        return None
    name = model.lower()
    named = [row for row in rows if any(word in name for word in re.findall(r"[a-z]{3,}", row.label.lower()))]
    return max(named or rows, key=lambda row: row.used)
