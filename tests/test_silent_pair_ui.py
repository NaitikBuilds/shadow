"""Tests for C18: Silent Pair UI cards & suppression.

Covers FR-P4-SPP-01/02/05/06/07/08/09/10:
  - TC-P4-SPP-001 (Security): suggestion cards only; no action call
  - TC-P4-SPP-002 (Integration): Focus Shield suppression
  - TC-P4-SPP-003 (Integration): DND suppression
  - TC-P4-SPP-008 (Unit): 24h dedup and 7d dismissal suppression
  - TC-P4-SPP-013 (E2E): clipboard copy-only on accept

These tests drive the C18 evaluator with the process-wide stores and
the DND / Focus Shield pre-filters.
"""

from datetime import datetime, timedelta

import pytest

from shadow.ui.silent_pair_card import (
    CardResult,
    _CooldownStore,
    _DedupStore,
    evaluate,
    gate_by_dnd_focus,
)

pytestmark = pytest.mark.p4

# ---------------------------------------------------------------------------
# Fixed reference tick (all times relative to this)
# ---------------------------------------------------------------------------
T0 = datetime(2026, 12, 29, 9, 0, 0)


def _t(hours_ago: int = 0) -> datetime:
    return T0 - timedelta(hours=hours_ago)


def _card_result(
    prompt: str = "guarded prompt",
    text: str = "hint",
    now: datetime | None = None,
    recently_shown: _DedupStore | None = None,
    dismissed: _CooldownStore | None = None,
) -> CardResult:
    return evaluate(
        prompt=prompt,
        suggestion_text=text,
        now=now or T0,
        recently_shown=recently_shown,
        dismissed=dismissed,
    )


# ---------------------------------------------------------------------------
# DND / Focus Shield (FR-P4-SPP-02, TC-P4-SPP-002/003)
# ---------------------------------------------------------------------------


class TestPreFilters:
    """TC-P4-SPP-002/003: DND and Focus Shield suppression."""

    def test_dnd_active_suppresses(self) -> None:
        allowed, reason = gate_by_dnd_focus(dnd_enabled=True, focus_state="normal")
        assert not allowed
        assert reason == "dnd_active"

    def test_focus_shield_suppresses(self) -> None:
        allowed, reason = gate_by_dnd_focus(dnd_enabled=False, focus_state="focused")
        assert not allowed
        assert reason == "focus_shield"

    def test_neither_allows(self) -> None:
        allowed, reason = gate_by_dnd_focus(dnd_enabled=False, focus_state="normal")
        assert allowed
        assert reason == ""

    def test_idle_allows(self) -> None:
        allowed, reason = gate_by_dnd_focus(dnd_enabled=False, focus_state="idle")
        assert allowed


# ---------------------------------------------------------------------------
# Dedup / Cooldown (FR-P4-SPP-06, TC-P4-SPP-008)
# ---------------------------------------------------------------------------


class TestHistorySuppression:
    """TC-P4-SPP-008: 24h dedup and 7d dismissal suppression."""

    def test_new_suggestion_allowed(self) -> None:
        res = _card_result(text="new hint")
        assert res.allowed
        assert res.suggestion == "new hint"

    def test_empty_suggestion_suppressed(self) -> None:
        res = _card_result(text=" ")
        assert not res.allowed
        assert res.reason == "SPP_SUPPRESSED(no_suggestion)"

    def test_recently_shown_dedup(self) -> None:
        """AC-P4-SPP-08: shown 1 hour ago recurrence is suppressed."""
        store = _DedupStore()
        text = "fix the regex"
        store.record_shown(text, _t(hours_ago=1))

        res = _card_result(text=text, recently_shown=store)
        assert not res.allowed
        assert res.reason == "SPP_SUPPRESSED(dup_24h)"

    def test_dedup_rolls_over_24h(self) -> None:
        store = _DedupStore()
        text = "fix the regex"
        store.record_shown(text, _t(hours_ago=25))

        res = _card_result(text=text, recently_shown=store)
        assert res.allowed

    def test_dismissed_cooldown(self) -> None:
        """AC-P4-SPP-08: dismissed 2 days ago recurrence is suppressed."""
        store = _CooldownStore()
        text = "try pytest-mock"
        # 2 days = 48 hours ago, still within 7-day cooldown
        store.record_dismissed(text, _t(hours_ago=48))

        res = _card_result(text=text, dismissed=store)
        assert not res.allowed
        assert res.reason == "SPP_SUPPRESSED(cooldown_7d)"

    def test_dismissed_rolls_over_7d(self) -> None:
        """Dismissed 8 days ago → outside 7d cooldown, allowed."""
        store = _CooldownStore()
        text = "try pytest-mock"
        # 8 days = 192 hours ago, outside 7-day cooldown
        store.record_dismissed(text, _t(hours_ago=192))

        res = _card_result(text=text, dismissed=store)
        assert res.allowed


# ---------------------------------------------------------------------------
# End-to-end / Security (FR-P4-SPP-01, TC-P4-SPP-001/013)
# ---------------------------------------------------------------------------


class TestSecurityInvariants:
    """TC-P4-SPP-001/013: suggestion only, no action call."""

    def test_no_prompt_suppresses(self) -> None:
        res = _card_result(prompt="")
        assert not res.allowed
        assert res.reason == "SPP_SUPPRESSED(no_prompt)"

    def test_suggestion_is_text_only(self) -> None:
        """AC-P4-SPP-01: No action registry call or file change."""
        res = _card_result(text="copy this")
        assert res.allowed
        # The result only contains text; the UI renders the copy button.
        assert res.suggestion == "copy this"
        # The class does not even have fields for actions/files.
        assert not hasattr(res, "action_registry_call")
        assert not hasattr(res, "file_to_write")
