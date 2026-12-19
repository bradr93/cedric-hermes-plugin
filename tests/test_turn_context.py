"""Hidden per-turn context on Cedric's turns (#311), inside real Hermes.

Each test runs Hermes's own ``pre_llm_call`` collector (``agent/turn_context.py``
``_collect_pre_llm_call_context``, the function a real turn calls) with the plugin loaded by
Hermes's plugin manager, and binds the turn's client label the way Hermes's session authority
does for an admitted turn (``gateway.session_surface.surface_turn_scope``). The plugin reads it
back through the public ``hermes_cli.plugin_session.turn_client()``: nothing of ours is patched.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from conftest import hermes_available, plugin_module

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")

CEDRIC = {"name": "cedric", "version": "1.0", "kind": "mobile"}


@pytest.fixture
def loaded(hermes_home):
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins

    def load(config: str = "plugins:\n  enabled: [cedric]\n"):
        (hermes_home / "config.yaml").write_text(config)
        _reset_plugin_managers_for_tests()
        discover_plugins(force=True)

    load.home = hermes_home
    load()
    yield load
    _reset_plugin_managers_for_tests()


def _turn(client=None, platform="tui", text="Can you draft as an email card", session_id="s1") -> str:
    """The context Hermes collects for one turn submitted by *client* (``None``: no label)."""
    from agent.turn_context import _collect_pre_llm_call_context
    from gateway.session_surface import surface_turn_scope

    agent = SimpleNamespace(session_id=session_id, model="m", platform=platform, _persist_disabled=False)
    with surface_turn_scope({"client": dict(client)} if client else {}):
        return _collect_pre_llm_call_context(agent, effective_task_id="t1", turn_id="u1",
                                             original_user_message=text, messages=[],
                                             conversation_history=[])


def test_a_cedric_turn_gets_the_note(loaded):
    context = _turn(CEDRIC)
    turn_context = plugin_module("turn_context")
    assert context == turn_context.CONTEXT
    for kind in ("weather", "link", "event", "email", "checklist", "shipment"):
        assert kind in context
    assert "cedric-card" in context and "message_agent" in context


@pytest.mark.parametrize("client, platform", [
    (None, "tui"),                                         # the Desktop, the dashboard, the TUI
    (None, "telegram"),                                    # a messaging chat
    (None, "cron"),                                        # a scheduled job
    ({"name": "hermes-desktop", "kind": "desktop"}, "desktop"),  # another client that names itself
])
def test_other_turns_get_nothing(loaded, client, platform):
    assert _turn(client, platform=platform) == ""


def _session(home, session_id, *, source, title):
    from persistence_assembly import open_persistence, profile_scope

    store = open_persistence(profile_scope(home=home))
    try:
        store.sessions.create_exclusive(session_id, source=source, title=title)
    finally:
        store.close()


def test_a_cedric_group_turn_gets_the_group_note_with_cards(loaded, hermes_home):
    """A room member's turn: Hermes's room driver submits it (no client label), in a hidden
    ``bot_room`` session titled ``Group: <room_id>``; Cedric's rooms are ``cedric-<uuid>``.
    Cedric's group screen draws cards (#316), so the note allows them, with the chat's types."""
    _session(hermes_home, "room-s1", source="bot_room", title="Group: cedric-4f1c2a9e-0000-4000-8000-000000000001")
    turn_context = plugin_module("turn_context")
    context = _turn(None, platform="bot_room", text="What's the weather in Leeds?", session_id="room-s1")
    assert context == turn_context.GROUP_CONTEXT
    assert "cedric-card" in context and "plain text" not in context and "no card" not in context
    for kind in turn_context.CARD_TYPES:
        assert kind in context
    assert "message_agent" not in context and "review card" not in context


def test_a_room_turn_never_gets_the_chat_note(loaded, hermes_home):
    """Even if a client label ever reached a room turn, a group gets the group note, never the
    chat's (no ``message_agent`` review card in a room)."""
    _session(hermes_home, "room-lab", source="bot_room", title="Group: cedric-lab")
    _session(hermes_home, "room-dsk", source="bot_room", title="Group: desk-lab")
    turn_context = plugin_module("turn_context")
    assert _turn(CEDRIC, platform="bot_room", session_id="room-lab") == turn_context.GROUP_CONTEXT
    assert _turn(CEDRIC, platform="bot_room", session_id="room-dsk") == ""


def test_a_room_seen_before_its_row_is_asked_again(loaded, hermes_home):
    assert _turn(None, platform="bot_room", session_id="room-late") == ""
    _session(hermes_home, "room-late", source="bot_room", title="Group: cedric-late")
    assert _turn(None, platform="bot_room", session_id="room-late") == plugin_module("turn_context").GROUP_CONTEXT


def test_without_handoff_review_the_note_promises_no_review_card(loaded):
    loaded("plugins:\n  enabled: [cedric]\n  entries:\n    cedric:\n      settings:\n        handoff_review: 'off'\n")
    context = _turn(CEDRIC)
    assert "message_agent" in context and "review card" not in context


def test_other_rooms_and_titles_get_nothing(loaded, hermes_home):
    _session(hermes_home, "room-desk", source="bot_room", title="Group: desk-room-1")  # a room the Desktop made
    _session(hermes_home, "not-room", source="cli", title="Group: cedric-looks-alike")  # not room plumbing
    assert _turn(None, platform="bot_room", session_id="room-desk") == ""
    assert _turn(None, platform="cli", session_id="not-room") == ""
    assert _turn(None, platform="bot_room", session_id="no-such-session") == ""


def test_the_setting_turns_it_off(loaded):
    loaded("plugins:\n  enabled: [cedric]\n  entries:\n    cedric:\n      settings:\n        turn_context: 'off'\n")
    assert _turn(CEDRIC) == ""
    _session(loaded.home, "room-off", source="bot_room", title="Group: cedric-off")
    assert _turn(None, platform="bot_room", session_id="room-off") == ""
    from hermes_cli.plugins import get_plugin_manager

    status = get_plugin_manager()._plugin_rpc_methods["plugin.cedric.status"]({}, session_id=None)
    assert status["turn_context"] is False and "turn-context" in status["features"]


def test_the_note_stays_small():
    """It rides every Cedric turn and stays in replayed history: about 145 tokens in a chat and
    100 in a group (tiktoken o200k/cl100k, measured for #311 and #316). 4 characters a token is a
    safe upper bound for English."""
    turn_context = plugin_module("turn_context")
    assert len(turn_context.CONTEXT) <= 600 and len(turn_context.CONTEXT) / 4 <= 150
    assert len(turn_context.GROUP_CONTEXT) <= 400 and len(turn_context.GROUP_CONTEXT) < len(turn_context.CONTEXT)


def test_another_plugins_note_and_ours_both_reach_the_model(loaded, hermes_home):
    """Order with another plugin's note (Redde on Brad's server): Hermes joins both; ours still
    says Cedric's cards win, whichever comes first."""
    other = hermes_home / "plugins" / "othernote"
    other.mkdir()
    (other / "plugin.yaml").write_text("name: othernote\nversion: 0.1.0\nmanifest_version: 2\napi_version: 1\n"
                                       "provides_hooks: [pre_llm_call]\n")
    (other / "__init__.py").write_text(
        "def register(ctx):\n"
        "    ctx.register_hook('pre_llm_call', lambda **kw: {'context': '[Other: draft mail with other_mail and show its review card.]'})\n")
    loaded("plugins:\n  enabled: [othernote, cedric]\n")
    context = _turn(CEDRIC)
    assert "[Other:" in context and plugin_module("turn_context").CONTEXT in context
    assert _turn(None) == "[Other: draft mail with other_mail and show its review card.]"


# MARK: Read through ctx (#364)

class _Ctx:
    """A plugin context that answers as Hermes's does under ``plugins.isolation: host``: from the
    gateway, while this process's own ``plugin_session`` functions see no turn."""

    def __init__(self, client=None, source=""):
        self.client, self.source = client, source

    def turn_client(self):
        return self.client

    def session_source(self):
        return self.source


def test_the_note_reads_the_turn_client_through_ctx(hermes_home):
    """No turn is bound here, so the module functions answer None/"": only ctx can say it's Cedric."""
    from hermes_cli.plugin_session import turn_client

    assert turn_client() is None
    turn_context = plugin_module("turn_context")
    assert turn_context.context_for("s1", "tui", ctx=_Ctx(CEDRIC)) == turn_context.CONTEXT
    assert turn_context.context_for("s1", "tui", ctx=_Ctx({"name": "hermes-desktop"})) is None
    assert turn_context.context_for("s1", "tui", ctx=_Ctx()) is None


def test_a_room_is_read_through_ctx_too(hermes_home):
    """A room turn whose hook ``platform`` isn't ``bot_room``: ctx's session source decides."""
    _session(hermes_home, "room-ctx", source="bot_room", title="Group: cedric-ctx")
    turn_context = plugin_module("turn_context")
    assert turn_context.context_for("room-ctx", "", ctx=_Ctx(source="bot_room")) == turn_context.GROUP_CONTEXT
    assert turn_context.context_for("room-ctx", "", ctx=_Ctx(CEDRIC, source="tui")) == turn_context.CONTEXT


def test_the_registered_hook_hands_hermess_ctx_to_the_note(loaded, monkeypatch):
    """The real hook asks the plugin's own PluginContext: a turn its ``turn_client`` calls Cedric's
    gets the note even when this process's ``plugin_session`` sees no client (isolation: host)."""
    from hermes_cli.plugins_context import PluginContext

    monkeypatch.setattr(PluginContext, "turn_client", lambda self: dict(CEDRIC))
    assert _turn(None) == plugin_module("turn_context").CONTEXT
