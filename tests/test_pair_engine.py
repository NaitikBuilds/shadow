"""Tests for C16: Silent Pair context selection and consent/exclusion gates.

Covers FR-P4-SPP-04 and its acceptance criteria:
  - AC-P4-SPP-02: Focus Shield deep-work (FOCUSED) → no cards / suppressed
  - AC-P4-SPP-05: password field present → context discarded, no model call
  - AC-P4-SPP-11: screen_capture revoked while evaluating → no model call

The engine is read-only: no model invocation happens in this commit (C17).
"""

from datetime import datetime

import pytest

from shadow.agent.consent_gate import ConsentGate, register_phase4_consent_channels
from shadow.agent.focus import FocusState
from shadow.config import phase4_config
from shadow.proactive.pair_engine import PairContext, PairEngine

pytestmark = pytest.mark.p4


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class FakeConsentStore:
    """Duck-typed consent store: get_consent/set_consent."""

    def __init__(self, granted: set[str] | None = None) -> None:
        self._values: dict[str, bool] = {c: True for c in (granted or set())}

    def get_consent(self, channel: str) -> bool | None:
        return self._values.get(channel)

    def set_consent(self, channel: str, granted: bool) -> None:
        self._values[channel] = granted

    def grant(self, channel: str) -> None:
        self._values[channel] = True

    def revoke(self, channel: str) -> None:
        self._values[channel] = False

    def ensure_consent(self, channel: str, granted: bool) -> bool:
        if channel in self._values:
            return False
        self._values[channel] = granted
        return True


class FakeUiaSource:
    """Returns a canned UIA sample; counts sample() calls."""

    def __init__(self, sample: dict | None) -> None:
        self._sample = sample
        self.calls = 0

    def sample(self) -> dict | None:
        self.calls += 1
        return self._sample


class FakeSession:
    """Minimal Session double with the fields PairEngine reads."""

    def __init__(self, primary_entity: tuple | None) -> None:
        self.primary_entity = primary_entity


class FakeSessionMemory:
    def __init__(self, sessions: list[FakeSession]) -> None:
        self._sessions = sessions

    def recent_sessions(self, hours: int = 24, limit: int = 10) -> list[FakeSession]:
        return self._sessions[:limit]


class FakeFocusShield:
    def __init__(self, state: FocusState = FocusState.NORMAL) -> None:
        self._state = state

    def current_state(self) -> FocusState:
        return self._state


class FakeDnd:
    def __init__(self, enabled: bool = False) -> None:
        self.enabled = enabled


def _tree(nodes: list[dict]) -> dict:
    """Build a root UIA node dict with given children (each a flat dict).

    The root container is nameless (the window title lives separately on
    the sample) so it does not pollute the textual-node lists under test.
    """
    children = []
    for n in nodes:
        node = {"name": "", "value": "", "control_type": "WindowControl", "children": []}
        node.update(n)
        children.append(node)
    return {"name": "", "value": "", "control_type": "WindowControl", "children": children}


def _sample(title: str, process: str, nodes: list[dict]) -> dict:
    return {
        "root": _tree(nodes),
        "node_count": len(nodes),
        "window_title": title,
        "process": process,
        "timestamp": "2026-12-29 10:00:00",
    }


def _make_engine(
    sample: dict | None = None,
    granted: set[str] | None = None,
    config: dict | None = None,
    sessions: list[FakeSession] | None = None,
    focus: FocusState = FocusState.NORMAL,
    dnd: bool = False,
) -> tuple[PairEngine, FakeConsentStore, FakeUiaSource, FakeDnd, FakeFocusShield]:
    if config is None:
        config = {"phase4": {"silent_pair_enabled": True}}
    if granted is None:
        granted = {"silent_pair", "screen_capture"}
    store = FakeConsentStore(granted)
    gate = ConsentGate(store)
    uia = FakeUiaSource(sample)
    smem = FakeSessionMemory(sessions or [])
    fshield = FakeFocusShield(focus)
    dnd_obj = FakeDnd(dnd)
    engine = PairEngine(config, gate, smem, uia, focus_shield=fshield, dnd=dnd_obj)
    return engine, store, uia, dnd_obj, fshield


# ---------------------------------------------------------------------------
# Consent gates (FR-P4-SPP-04, AC-P4-SPP-11)
# ---------------------------------------------------------------------------


class TestConsentGates:
    def test_consent_ok_when_both_channels_granted(self) -> None:
        engine, *_ = _make_engine(sample=_sample("Doc", "word.exe", [{"name": "text"}]))
        assert engine.consent_ok() is True

    def test_consent_missing_silent_pair(self) -> None:
        engine, *_ = _make_engine(granted={"screen_capture"})
        assert engine.consent_ok() is False

    def test_consent_missing_screen_capture(self) -> None:
        engine, *_ = _make_engine(granted={"silent_pair"})
        assert engine.consent_ok() is False

    def test_silent_pair_channel_registered(self) -> None:
        store = FakeConsentStore()
        added = register_phase4_consent_channels(store)
        assert "silent_pair" in added
        assert store.get_consent("silent_pair") is False  # default off


class TestConsentRevocation:
    """AC-P4-SPP-11: screen_capture revoked while evaluating → no model call."""

    def test_context_none_after_screen_capture_revoked(self) -> None:
        sample = _sample("Doc", "word.exe", [{"name": "hello"}])
        engine, store, uia, *_ = _make_engine(sample=sample)

        ctx = engine.collect_context()
        assert ctx is not None  # consent was fine at first

        store.revoke("screen_capture")
        assert engine.collect_context() is None
        result = engine.gates(None)
        assert result.allowed is False
        assert result.reason == "SPP_SUPPRESSED(consent_missing)"

    def test_context_none_after_silent_pair_revoked(self) -> None:
        sample = _sample("Doc", "word.exe", [{"name": "hello"}])
        engine, store, *_ = _make_engine(sample=sample)

        assert engine.collect_context() is not None
        store.revoke("silent_pair")
        assert engine.collect_context() is None


# ---------------------------------------------------------------------------
# Exclusion filters (FR-P4-SPP-04, AC-P4-SPP-05)
# ---------------------------------------------------------------------------


class TestExcludedApplications:
    def test_excluded_app_returns_none(self) -> None:
        sample = _sample("Editor", "code.exe", [{"name": "code text"}])
        config = {"phase4": {"silent_pair_enabled": True, "silent_pair_excluded_apps": ["code.exe"]}}
        engine, _, uia, *_ = _make_engine(sample=sample, config=config)

        assert engine.collect_context() is None

    def test_exclusion_is_case_insensitive(self) -> None:
        sample = _sample("Editor", "Code.exe", [{"name": "code text"}])
        config = {"phase4": {"silent_pair_enabled": True, "silent_pair_excluded_apps": ["CODE.EXE"]}}
        engine, *_ = _make_engine(sample=sample, config=config)
        assert engine.collect_context() is None

    def test_non_excluded_app_passes(self) -> None:
        sample = _sample("Editor", "code.exe", [{"name": "code text"}])
        config = {"phase4": {"silent_pair_enabled": True, "silent_pair_excluded_apps": ["other.exe"]}}
        engine, *_ = _make_engine(sample=sample, config=config)
        assert engine.collect_context() is not None


class TestSensitiveWindows:
    def test_password_title_discards_context(self) -> None:
        sample = _sample("GitHub - Password required", "chrome.exe", [{"name": "text"}])
        engine, *_ = _make_engine(sample=sample)
        assert engine.collect_context() is None

    def test_sign_in_title_discards_context(self) -> None:
        sample = _sample("Sign in to your account", "msedge.exe", [{"name": "text"}])
        engine, *_ = _make_engine(sample=sample)
        assert engine.collect_context() is None

    def test_normal_title_passes(self) -> None:
        sample = _sample("main.py - VS Code", "code.exe", [{"name": "def foo"}])
        engine, *_ = _make_engine(sample=sample)
        assert engine.collect_context() is not None


class TestPasswordFieldExclusion:
    """AC-P4-SPP-05: a password field in the UIA tree discards the context."""

    def test_password_node_discards_context(self) -> None:
        sample = _sample(
            "App",
            "app.exe",
            [{"name": "visible text"}, {"name": "pwd", "is_password": True}],
        )
        engine, *_ = _make_engine(sample=sample)
        assert engine.collect_context() is None

    def test_nested_password_node_discards_context(self) -> None:
        inner = {
            "name": "Form",
            "control_type": "GroupControl",
            "children": [{"name": "secret", "is_password": True, "control_type": "EditControl"}],
        }
        sample = _sample("App", "app.exe", [inner])
        engine, *_ = _make_engine(sample=sample)
        assert engine.collect_context() is None


class TestContextContent:
    def test_context_contains_slimmed_nodes(self) -> None:
        sample = _sample(
            "main.py",
            "code.exe",
            [
                {"name": "def foo():", "control_type": "EditControl"},
                {"name": "", "value": "    return 1", "control_type": "EditControl"},
                {"name": "", "control_type": "ButtonControl"},  # no text → dropped
            ],
        )
        engine, *_ = _make_engine(sample=sample)
        ctx = engine.collect_context()
        assert ctx is not None
        assert ctx.window_title == "main.py"
        assert ctx.process_name == "code.exe"
        assert ctx.uia_nodes[0]["name"] == "def foo():"
        assert ctx.uia_nodes[1]["value"] == "    return 1"
        assert len(ctx.uia_nodes) == 2

    def test_session_entities_deduped(self) -> None:
        sample = _sample("Doc", "word.exe", [{"name": "text"}])
        sessions = [FakeSession(("project", "alpha")), FakeSession(("project", "alpha"))]
        engine, *_ = _make_engine(sample=sample, sessions=sessions)
        ctx = engine.collect_context()
        assert ctx is not None
        assert ctx.session_entities == [("project", "alpha")]

    def test_none_when_no_textual_content(self) -> None:
        sample = _sample("Media Player", "vlc.exe", [{"name": "", "control_type": "PaneControl"}])
        engine, *_ = _make_engine(sample=sample)
        assert engine.collect_context() is None

    def test_none_when_no_sample(self) -> None:
        engine, *_ = _make_engine(sample=None)
        assert engine.collect_context() is None

    def test_to_dict_is_serializable(self) -> None:
        sample = _sample("Doc", "word.exe", [{"name": "text"}])
        engine, *_ = _make_engine(sample=sample)
        ctx = engine.collect_context()
        d = ctx.to_dict()
        assert d["window_title"] == "Doc"
        assert d["uia_nodes_count"] == 1
        datetime.fromisoformat(d["timestamp"])  # must parse


# ---------------------------------------------------------------------------
# Display-time gates (AC-P4-SPP-02)
# ---------------------------------------------------------------------------


class TestDisplayGates:
    def _ctx(self) -> PairContext:
        return PairContext(window_title="main.py", process_name="code.exe")

    def test_feature_disabled_suppressed(self) -> None:
        engine, *_ = _make_engine(config={"phase4": {"silent_pair_enabled": False}})
        result = engine.gates(self._ctx())
        assert result.allowed is False
        assert result.reason == "SPP_SUPPRESSED(feature_disabled)"

    def test_dnd_active_suppressed(self) -> None:
        engine, *_ = _make_engine(dnd=True)
        result = engine.gates(self._ctx())
        assert result.allowed is False
        assert result.reason == "SPP_SUPPRESSED(dnd_active)"

    def test_focus_shield_deep_work_suppressed(self) -> None:
        """AC-P4-SPP-02: deep-work active → no card is shown."""
        engine, *_ = _make_engine(focus=FocusState.FOCUSED)
        result = engine.gates(self._ctx())
        assert result.allowed is False
        assert result.reason == "SPP_SUPPRESSED(focus_shield)"

    def test_focus_idle_and_normal_not_suppressed(self) -> None:
        for state in (FocusState.IDLE, FocusState.NORMAL):
            engine, *_ = _make_engine(focus=state)
            result = engine.gates(self._ctx())
            assert result.allowed is True, state

    def test_no_context_suppressed(self) -> None:
        engine, *_ = _make_engine()
        result = engine.gates(None)
        assert result.allowed is False
        assert result.reason == "SPP_SUPPRESSED(no_context)"

    def test_all_gates_pass(self) -> None:
        engine, *_ = _make_engine()
        result = engine.gates(self._ctx())
        assert result.allowed is True
        assert result.reason == ""

    def test_all_denial_reasons_are_spp_suppressed(self) -> None:
        cases = [
            _make_engine(config={"phase4": {}}),
            _make_engine(dnd=True),
            _make_engine(focus=FocusState.FOCUSED),
            _make_engine(granted=set()),
        ]
        for engine, *_ in cases:
            result = engine.gates(self._ctx())
            assert result.allowed is False
            assert result.reason.startswith("SPP_SUPPRESSED(")


# ---------------------------------------------------------------------------
# Config plumbing
# ---------------------------------------------------------------------------


class TestConfig:
    def test_defaults_off(self) -> None:
        p4 = phase4_config({})
        assert p4["silent_pair_enabled"] is False
        assert p4["silent_pair_excluded_apps"] == []
        assert p4["silent_pair_min_confidence"] == 0.7
        assert p4["silent_pair_max_per_hour"] == 4
        assert p4["silent_pair_cooldown_min"] == 15

    def test_excluded_apps_list_validated(self) -> None:
        p4 = phase4_config({"phase4": {"silent_pair_excluded_apps": ["a.exe", "B.exe"]}})
        assert p4["silent_pair_excluded_apps"] == ["a.exe", "B.exe"]
