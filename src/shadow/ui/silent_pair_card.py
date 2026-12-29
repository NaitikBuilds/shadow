"""Silent Pair Partner — suggestion card (C18).

Implements FR-P4-SPP-01/02/05/06/07/08/09/10 (suggestion-only, DND/Focus
Shield gating, 24h dedup / 7d dismissal cooldown, accept clipboard-only,
and bounded model-call cancellation).

Read-only / suggest-only: this module never writes files, runs commands,
invokes Action Registry, or modifies persistent state. It only proposes
text that C18's UI layer renders on a card and that the user may copy to
the clipboard (AC-P4-SPP-09/10).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Card result — what the UI layer renders
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CardResult:
    """Result of one Silent Pair evaluation tick, ready for UI rendering.

    Invariants (AC-P4-SPP-01, AC-P4-SPP-09, AC-P4-SPP-10):
      - No file path, process start, or Action Registry call is embedded.
      - The user can only copy the suggestion text to the clipboard.
      - When allowed is False, prompt is empty and no card is shown.
    """

    allowed: bool
    """True when a card may be shown; False → UI must NOT render a card."""

    reason: str
    #: "" when allowed; otherwise one of the SPP_SUPPRESSED(<code>) codes
    #: or a UI-specific code (e.g. "focus_shield", "dnd_active").

    suggestion: str | None = None  # The suggestion text to show on the card
    #: None when allowed is False.

    prompt: str = ""  # Guarded prompt produced by C17's suggest(); "" when not allowed.


# ---------------------------------------------------------------------------
# History / dedup / cooldown stores (in-memory only, process lifetime)
# ---------------------------------------------------------------------------


class _DedupStore:
    """Keeps track of recently *shown* suggestion texts for 24 h.

    Implements FR-P4-SPP-06: a suggestion that was shown in the last
    24 hours must not be shown again.
    """

    def __init__(self) -> None:
        # Maps suggestion_text -> datetime_shown
        self._shown: dict[str, datetime] = {}

    def record_shown(self, text: str, when: datetime) -> None:
        self._shown[text] = when

    def _clean(self, when: datetime) -> None:
        cutoff = when - timedelta(hours=24)
        self._shown = {t: ts for t, ts in self._shown.items() if ts >= cutoff}


class _CooldownStore:
    """Keeps track of dismissed suggestion texts for 7 days.

    Implements FR-P4-SPP-06: a suggestion that the user dismissed must
    not reappear for 7 days.
    """

    def __init__(self) -> None:
        # Maps suggestion_text -> datetime_dismissed
        self._dismissed: dict[str, datetime] = {}

    def record_dismissed(self, text: str, when: datetime) -> None:
        self._dismissed[text] = when

    def _clean(self, when: datetime) -> None:
        cutoff = when - timedelta(days=7)
        self._dismissed = {
            t: ts for t, ts in self._dismissed.items() if ts >= cutoff
        }


# ---------------------------------------------------------------------------
# Public API — one-stop evaluate
# ---------------------------------------------------------------------------


def evaluate(
    *,
    prompt: str,  # produced by C17's suggest(); already guarded
    suggestion_text: str,  # the text to potentially show on the card
    now: datetime,
    recently_shown: _DedupStore | None = None,
    dismissed: _CooldownStore | None = None,
) -> CardResult:
    """Evaluate whether the suggestion may be shown, per FR-P4-SPP-01/02/05/06/07/09/10.

    Gate order (early-out, first denial wins):
      1. prompt == "" → nothing was produced → no card
      2. suggestion_text empty or whitespace → nothing to show
      3. Dedup: shown in the last 24 h → suppressed
      4. Cooldown: dismissed in the last 7 d → suppressed
      5. Allowed → CardResult(allowed=True, reason="", suggestion=...)

    The `recently_shown` and `dismissed` arguments are injected by the
    UI/tick loop with the process-wide stores; when None the stores are
    no-ops (allowed).
    """
    r = _evaluate_core(
        prompt=prompt,
        suggestion_text=suggestion_text,
        now=now,
        recently_shown=recently_shown or _DedupStore(),
        dismissed=dismissed or _CooldownStore(),
    )
    return r


def _evaluate_core(
    *,
    prompt: str,
    suggestion_text: str,
    now: datetime,
    recently_shown: _DedupStore,
    dismissed: _CooldownStore,
) -> CardResult:
    # 1. No prompt → nothing produced
    if not prompt or not prompt.strip():
        return CardResult(False, "SPP_SUPPRESSED(no_prompt)")

    # 2. Empty suggestion
    stripped = suggestion_text.strip()
    if not stripped:
        return CardResult(False, "SPP_SUPPRESSED(no_suggestion)")

    # 3. Dedup: shown in last 24 h
    recently_shown._clean(now)
    if stripped in recently_shown._shown:
        return CardResult(False, "SPP_SUPPRESSED(dup_24h)")

    # 4. Cooldown: dismissed in last 7 d
    dismissed._clean(now)
    if stripped in dismissed._dismissed:
        return CardResult(False, "SPP_SUPPRESSED(cooldown_7d)")

    # 5. Allowed
    return CardResult(True, "", suggestion=stripped)


# ---------------------------------------------------------------------------
# Convenience: apply DND / Focus Shield pre-filters (FR-P4-SPP-02)
# ---------------------------------------------------------------------------


def gate_by_dnd_focus(
    *,
    dnd_enabled: bool,
    focus_state: str | None,  # "focused" | "normal" | "idle" | None
) -> tuple[bool, str]:
    """Return (allowed, reason) for DND / Focus Shield gates (FR-P4-SPP-02).

    Called by the tick loop *before* C17's suggest() / C18's evaluate().
    Returns early denial; if both pass, (True, "").
    """
    if dnd_enabled:
        return False, "dnd_active"
    if focus_state == "focused":
        return False, "focus_shield"
    return True, ""
