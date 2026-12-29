"""Silent Pair Partner — context selection and consent/exclusion gates (C16).

Implements FR-P4-SPP-04: pair context MUST be derived only from consented
sources (screen_capture UIA + session memory) and MUST exclude password
fields, excluded applications and sensitive windows.

Design (per PRD §22, workstream F):
  - `collect_context()` builds the raw material from the active window
    (UIA tree, slimmed to textual nodes) plus recent session entities.
  - `gates()` evaluates the display-time gates (config, consent, DND,
    Focus Shield, excluded apps, sensitive-window heuristics) and
    returns a single allow/deny decision with a reason.
  - If any exclusion applies, `collect_context()` returns None and no
    model call may be made (AC-P4-SPP-05, AC-P4-SPP-11).
  - The model call itself is wired in C17; this commit only produces
    gated context and never invokes the model.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from shadow.agent.consent_gate import CHANNEL_SILENT_PAIR
from shadow.agent.focus import FocusState
from shadow.config import phase4_config

log = logging.getLogger(__name__)

# Window titles matching these substrings are treated as sensitive
# (credential entry, payment flows). Context is dropped, not redacted.
_SENSITIVE_TITLE_KEYWORDS = ("password", "sign in", "log in", "login", "pay")


@dataclass
class PairContext:
    """Raw material for one Silent Pair evaluation tick."""

    window_title: str
    process_name: str
    uia_nodes: list[dict] = field(default_factory=list)
    session_entities: list[tuple] = field(default_factory=list)
    timestamp: datetime = field(default_factory=datetime.utcnow)

    def to_dict(self) -> dict:
        return {
            "window_title": self.window_title,
            "process_name": self.process_name,
            "uia_nodes_count": len(self.uia_nodes),
            "session_entities": [list(e) for e in self.session_entities],
            "timestamp": self.timestamp.isoformat(sep=" ", timespec="seconds"),
        }


@dataclass
class PairGateResult:
    """Outcome of the gate evaluation for one context."""

    allowed: bool
    reason: str  # "" when allowed; otherwise SPP_SUPPRESSED(<reason>)


def _sensitive_title(title: str) -> bool:
    t = (title or "").lower()
    return any(k in t for k in _SENSITIVE_TITLE_KEYWORDS)


class PairEngine:
    """Selects and gates context for the Silent Pair Partner (C16).

    Read-only: this engine samples perception sources and classifies
    gates. It does not modify memory, invoke the model, or change
    anything on screen. The model call and card dispatch are C17/C18.
    """

    def __init__(
        self,
        config: dict,
        consent_gate,
        session_memory,
        uia_source,
        focus_shield=None,
        dnd=None,
    ) -> None:
        self.config = config
        self.consent_gate = consent_gate
        self.session_memory = session_memory
        self.uia_source = uia_source
        self.focus_shield = focus_shield
        self.dnd = dnd

    # ---------- consent (AC-P4-SPP-11) ----------

    def consent_ok(self) -> bool:
        """Re-check consent at call time.

        Consent may be revoked between tick start and the model call;
        the check MUST happen at evaluation time, not be cached.
        """
        return self.consent_gate.all_granted([CHANNEL_SILENT_PAIR, "screen_capture"])

    # ---------- context collection (FR-P4-SPP-04) ----------

    def collect_context(self) -> PairContext | None:
        """Build the current pair context, or None if it must be excluded.

        Returns None (no model call) when:
          - consent is missing at call time (AC-P4-SPP-11),
          - the active window is an excluded application,
          - the active window title is sensitive,
          - the UIA tree contains a password field (AC-P4-SPP-05),
          - no usable textual content is available.
        """
        if not self.consent_ok():
            return None

        p4 = phase4_config(self.config)
        sample = self.uia_source.sample()
        if not sample:
            return None

        window_title = sample.get("window_title", "")
        process_name = sample.get("process", "").lower()

        # Excluded applications (config list).
        excluded = [a.lower() for a in p4.get("silent_pair_excluded_apps", [])]
        if process_name in excluded:
            log.debug(
                "spp_context_excluded",
                extra={"code": "SPP_CONTEXT_EXCLUDED", "reason": "excluded_app",
                       "process": process_name},
            )
            return None

        # Sensitive windows (title heuristic; credentials/payments).
        if _sensitive_title(window_title):
            log.debug(
                "spp_context_excluded",
                extra={"code": "SPP_CONTEXT_EXCLUDED", "reason": "sensitive_window"},
            )
            return None

        # UIA tree → slim textual nodes. A password node anywhere in the
        # tree discards the whole context (AC-P4-SPP-05).
        root = sample.get("root")
        if not root:
            return None
        try:
            text_nodes = self._extract_textual_nodes(root)
        except _PasswordNodeFound:
            log.debug(
                "spp_context_excluded",
                extra={"code": "SPP_CONTEXT_EXCLUDED", "reason": "password_field"},
            )
            return None
        if not text_nodes:
            return None

        # Recent session entities (cross-context awareness, last hour).
        entities: list[tuple] = []
        try:
            for s in self.session_memory.recent_sessions(hours=1):
                if s.primary_entity:
                    entities.append(s.primary_entity)
        except Exception:
            entities = []

        return PairContext(
            window_title=window_title,
            process_name=process_name,
            uia_nodes=text_nodes,
            session_entities=list(dict.fromkeys(entities)),  # dedupe, keep order
        )

    # ---------- display-time gates ----------

    def gates(self, context: PairContext | None) -> PairGateResult:
        """Evaluate gates that decide whether context may proceed.

        Called at evaluation time (before any model call, C17) so a
        revocation or state change between ticks is honored.
        """
        p4 = phase4_config(self.config)

        if not p4.get("silent_pair_enabled", False):
            return PairGateResult(False, "SPP_SUPPRESSED(feature_disabled)")

        if not self.consent_ok():
            return PairGateResult(False, "SPP_SUPPRESSED(consent_missing)")

        if self.dnd is not None and self.dnd.enabled:
            return PairGateResult(False, "SPP_SUPPRESSED(dnd_active)")

        # AC-P4-SPP-02: deep-work (Focus Shield FOCUSED) → no cards.
        if self.focus_shield is not None and self.focus_shield.current_state() is FocusState.FOCUSED:
            return PairGateResult(False, "SPP_SUPPRESSED(focus_shield)")

        if context is None:
            return PairGateResult(False, "SPP_SUPPRESSED(no_context)")

        if _sensitive_title(context.window_title):
            return PairGateResult(False, "SPP_SUPPRESSED(sensitive_window)")

        return PairGateResult(True, "")

    # ---------- internals ----------

    @staticmethod
    def _extract_textual_nodes(node: dict) -> list[dict]:
        """Recursively collect textual UIA nodes.

        Raises _PasswordNodeFound if any password node is present, so
        the caller can discard the whole context (AC-P4-SPP-05).
        """
        results: list[dict] = []

        if node.get("is_password"):
            raise _PasswordNodeFound()

        name = (node.get("name") or "").strip()
        value = node.get("value") or ""  # preserve code indentation
        if name or value:
            results.append(
                {
                    "name": name,
                    "value": value,
                    "control_type": node.get("control_type", ""),
                }
            )

        for child in node.get("children", []):
            results.extend(PairEngine._extract_textual_nodes(child))

        return results


class _PasswordNodeFound(Exception):
    """Internal: a password control was found in the UIA tree."""
