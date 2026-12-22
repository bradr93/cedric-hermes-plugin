"""Reactions inside real Hermes (#559): the plugin loaded by Hermes's own plugin manager, rows and
reactions in Hermes's own store, and the tool, note and middleware run through Hermes's own dispatch.
Run on both pins (``Tools/plugin-tests.sh`` and ``--hermes v1.0.3``)."""
from __future__ import annotations

import json
import sys

import pytest

from conftest import hermes_available

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")

TURNS = [("user", "Book the Lisbon flights"), ("assistant", "Booked: TAP TP1351"),
         ("user", "And the kitchen?"), ("assistant", "£18,500 with fitting")]


@pytest.fixture
def hermes(hermes_home, monkeypatch):
    from hermes_cli import plugin_session
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins
    from hermes_cli.plugins_context import PluginContext
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    _reset_plugin_managers_for_tests()
    discover_plugins(force=True)
    store = open_persistence(profile_scope(home=hermes_home))

    class H:
        home = hermes_home
        messages = store.messages
        client = {"name": "cedric", "kind": "mobile"}
        source = "cli"
        child = False
        events: list = []
        turns = 0

        @staticmethod
        def chat(session_id="s-bot", turns=TURNS, **spec):
            store.sessions.create(NewSession(session_id=session_id, source="cli", **spec))
            return [H.say(session_id, role, text) for role, text in turns]

        @staticmethod
        def say(session_id, role, text, **more):
            return int(store.messages.append(session_id, NewMessage(role=role, content=text, **more)))

        @staticmethod
        def you(row, emoji, session_id="s-bot"):
            assert store.messages.set_reaction(session_id, row, emoji, author="user") is not None

        @staticmethod
        def on(row, session_id="s-bot"):
            """The row's reactions, as any client reads them back."""
            from persistence.conversation.messages import TranscriptRead, TranscriptView

            rows = store.messages.read_transcript(session_id, TranscriptRead(view=TranscriptView.ALL))
            found = next(r for r in rows if int(r.id) == row)
            return [(r["author"], r["emoji"]) for r in (found.display_metadata or {}).get("reactions", [])]

        @staticmethod
        def history(session_id="s-bot"):
            from persistence.conversation.messages import ConversationRequest

            return [m.as_openai_message() for m in store.messages.read_conversation(session_id, ConversationRequest(include_row_ids=True))]

        @staticmethod
        def note(session_id="s-bot", history=None, turn="", platform=""):
            """The reactions note of a turn's start, through Hermes's own call site's keywords."""
            from hermes_cli.lifecycle import invoke_hook

            H.turns += 1
            results = invoke_hook("pre_llm_call", session_id=session_id, task_id="t", turn_id=turn or f"turn{H.turns}",
                                  user_message="next", conversation_history=history if history is not None else [],
                                  is_first_turn=False, model="m", platform=platform, parent_session_id="", sender_id="")
            texts = [r["context"] for r in results if isinstance(r, dict) and r.get("context")]
            found = [t for t in texts if t.startswith("[Reactions in this chat")]
            assert len(found) <= 1
            return found[0] if found else None

        @staticmethod
        def turn(text, session_id="s-bot", finish=True, reply="ok"):
            """A whole turn as Hermes stores it: the message with its note, then the reply."""
            from hermes_cli.lifecycle import invoke_hook

            H.turns += 1
            turn_id = f"turn{H.turns}"
            note = H.note(session_id, [*H.history(session_id), {"role": "user", "content": text}], turn_id)
            row = H.say(session_id, "user", text, api_content=f"{text}\n\n{note}" if note else None)
            if finish:
                H.say(session_id, "assistant", reply)
                invoke_hook("post_llm_call", session_id=session_id, task_id="t", turn_id=turn_id, user_message=text,
                            assistant_response=reply, conversation_history=H.history(session_id), model="m", platform="")
            return row, note

        @staticmethod
        def tool(args, session_id="s-bot"):
            from tools.registry import registry

            entry = registry.get_entry("cedric_react")
            return json.loads(entry.handler(args, session_id=session_id, task_id="t"))

        @staticmethod
        def shown(session_id="s-bot", *more):
            """Whether the model still reads the tool's name, after Hermes's own middleware chain."""
            from hermes_cli.middleware import apply_llm_request_middleware

            listing = "Catalog:\n- cedric_react: Now and then, react.\n- other: x"
            tools = [{"type": "function", "function": {"name": "tool_search", "description": listing}}, *more]
            result = apply_llm_request_middleware({"model": "m", "messages": [], "tools": tools}, session_id=session_id,
                                                  turn_id="t", platform="", api_mode="chat_completions")
            return "cedric_react" in str(result.payload)

        @staticmethod
        def config(text):
            (hermes_home / "config.yaml").write_text("plugins:\n  enabled: [cedric]\n" + text)

    monkeypatch.setattr(plugin_session, "turn_client", lambda: None if H.child else H.client)
    monkeypatch.setattr(plugin_session, "session_source", lambda: H.source)
    monkeypatch.setattr(PluginContext, "in_delegated_child", lambda self, **kw: H.child)
    H.events = []
    monkeypatch.setattr(PluginContext, "emit_to_session",
                        lambda self, session, event, payload=None: H.events.append((session, event, payload)) or True)
    yield H
    store.close()
    _reset_plugin_managers_for_tests()


# MARK: The bot reacts


def test_status_lists_reactions(hermes):
    from hermes_cli.plugins import get_plugin_manager

    status = get_plugin_manager()._plugin_rpc_methods["plugin.cedric.status"]({}, session_id=None)
    assert "reactions" in status["features"]


def test_the_tool_is_on_for_local_chats_only(hermes):
    from tools.registry import registry

    assert set(registry.get_entry("cedric_react").default_platforms) == {"cli"}


def test_a_bot_reacts_to_your_latest_message(hermes):
    ids = hermes.chat()
    hermes.note()  # a turn from Cedric
    assert hermes.shown()
    assert hermes.tool({"emoji": "👍"}) == {"success": True, "changed": True}
    assert hermes.on(ids[2]) == [("agent", "👍")]
    (session, event, payload), = hermes.events
    assert (session, event, payload["row_id"], payload["role"]) == ("s-bot", "message.reaction", ids[2], "user")
    assert [(r["emoji"], r["author"]) for r in payload["reactions"]] == [("👍", "agent")]


def test_the_same_emoji_twice_stays_and_another_replaces(hermes):
    ids = hermes.chat()
    hermes.note()
    hermes.you(ids[2], "😂")
    for _ in range(2):
        hermes.tool({"emoji": "👍"})
    assert sorted(hermes.on(ids[2])) == [("agent", "👍"), ("user", "😂")] and len(hermes.events) == 1
    hermes.tool({"emoji": "❤️"})
    assert sorted(hermes.on(ids[2])) == [("agent", "❤️"), ("user", "😂")]
    hermes.tool({"emoji": ""})
    assert hermes.on(ids[2]) == [("user", "😂")]
    assert hermes.tool({"emoji": ""}) == {"success": True, "changed": False}


def test_an_earlier_message_and_a_photo_only_one(hermes):
    ids = hermes.chat()
    photo = hermes.say("s-bot", "user", [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}])
    hermes.say("s-bot", "user", "[background job finished]", display_kind="process_complete")
    hermes.say("s-bot", "user", "wake", display_kind="hidden")
    hermes.note()
    hermes.tool({"emoji": "😍"})
    assert hermes.on(photo) == [("agent", "😍")], "machinery rows aren't your messages; a photo is"
    hermes.tool({"emoji": "👍", "messages_back": 2})
    assert hermes.on(ids[0]) == [("agent", "👍")]
    assert "error" in hermes.tool({"emoji": "👍", "messages_back": 9})
    assert "error" in hermes.tool({"emoji": "nice"}) and "error" in hermes.tool({"emoji": "👍", "messages_back": -1})


def test_only_chats_cedric_shows(hermes):
    hermes.chat()
    hermes.client = {"name": "desktop"}
    hermes.note()
    assert not hermes.shown() and "error" in hermes.tool({"emoji": "👍"})
    hermes.client = {"name": "cedric"}
    hermes.note()
    assert hermes.shown()
    hermes.client = None  # a later turn of the same chat from elsewhere: the list doesn't flicker
    hermes.note()
    assert hermes.shown()
    assert not hermes.shown("s-unknown") and not hermes.shown("")


def test_never_in_a_group_or_a_delegated_child(hermes):
    hermes.chat("s-room")
    hermes.note("s-room", platform="bot_room")
    assert not hermes.shown("s-room") and "error" in hermes.tool({"emoji": "👍"}, "s-room")
    hermes.chat()
    hermes.note()
    hermes.child = True
    assert not hermes.shown() and "error" in hermes.tool({"emoji": "👍"})


def test_a_compacted_chat_keeps_the_tool(hermes):
    hermes.chat()
    hermes.note()
    from persistence_assembly import open_persistence, profile_scope

    with open_persistence(profile_scope(home=hermes.home)) as store:
        store.sessions.end("s-bot", "compression")
    hermes.chat("s-next", [("user", "go on")], parent_session_id="s-bot")
    assert hermes.shown("s-next") and "success" in hermes.tool({"emoji": "👍"}, "s-next")


def test_hermess_own_tool_is_used_where_it_is_on(hermes):
    ids = hermes.chat()
    hermes.config("display:\n  message_reactions: true\n")
    hermes.note()
    own = {"type": "function", "function": {"name": "react_to_message", "description": "x"}}
    assert not hermes.shown("s-bot", own)
    # A chat already going keeps its tool list: without Hermes's tool on it, this one stays and works.
    assert hermes.shown() and "success" in hermes.tool({"emoji": "👍"})
    assert len(hermes.on(ids[2])) == 1
    assert "message_reactions: true" in (hermes.home / "config.yaml").read_text()


def test_the_setting_turns_everything_off(hermes):
    ids = hermes.chat()
    hermes.note()
    hermes.config("  entries:\n    cedric:\n      settings:\n        reactions: false\n")
    hermes.you(ids[1], "👍")
    assert not hermes.shown() and "error" in hermes.tool({"emoji": "👍"}) and hermes.note() is None


# MARK: The bot hears about yours


def test_told_once_on_the_next_turn(hermes):
    ids = hermes.chat()
    assert hermes.turn("before")[1] is None
    hermes.you(ids[1], "👍")
    _, note = hermes.turn("next")
    assert '- 👍 to your message: "Booked: TAP TP1351"' in note
    assert hermes.turn("and again")[1] is None
    assert hermes.turn("and again")[1] is None


def test_taken_off_first_says_nothing(hermes):
    ids = hermes.chat()
    hermes.you(ids[1], "👍")
    hermes.you(ids[1], "👍")  # the same one again takes it off
    assert hermes.on(ids[1]) == [] and hermes.turn("next")[1] is None


def test_a_change_is_the_only_one_told(hermes):
    ids = hermes.chat()
    hermes.you(ids[1], "👍")
    hermes.you(ids[1], "❤️")
    note = hermes.turn("next")[1]
    assert "❤️" in note and "👍" not in note
    hermes.you(ids[1], "😂")
    note = hermes.turn("next")[1]
    assert "😂" in note and "❤️" not in note
    hermes.you(ids[1], None)
    assert hermes.turn("next")[1] is None


def test_told_after_a_turn_that_never_got_saved(hermes):
    """Vetoed by another plugin, or the gateway stopped, before the message with the note was stored."""
    ids = hermes.chat()
    hermes.you(ids[1], "👍")
    assert hermes.note(history=hermes.history())
    assert "👍" in hermes.turn("next")[1]
    assert hermes.turn("again")[1] is None


def test_not_told_again_when_it_was_taken_off_since(hermes):
    ids = hermes.chat()
    hermes.you(ids[1], "👍")
    hermes.note(history=hermes.history())
    hermes.you(ids[1], None)
    assert hermes.turn("next")[1] is None


def test_an_interrupted_turn_keeps_its_note(hermes):
    ids = hermes.chat()
    hermes.you(ids[1], "👍")
    assert "👍" in hermes.turn("stop me", finish=False)[1]
    assert hermes.turn("next")[1] is None


@pytest.mark.parametrize("finished", [True, False])
def test_a_retried_turn_is_told_again(hermes, finished):
    """Retry and Edit & resend rewind the message that carried the note: the new one carries it."""
    ids = hermes.chat()
    hermes.you(ids[1], "👍")
    assert hermes.turn("Try this", finish=finished)[1]
    hermes.messages.rewind_user_turn("s-bot", 2)
    assert "👍" in hermes.turn("Try this")[1]
    assert hermes.turn("next")[1] is None


def test_a_reaction_on_a_rewound_message_is_not(hermes):
    ids = hermes.chat()
    hermes.you(ids[3], "👍")
    hermes.messages.rewind_user_turn("s-bot", 1)
    assert hermes.turn("Try this")[1] is None


def test_a_compaction_doesnt_repeat_it(hermes):
    ids = hermes.chat()
    hermes.you(ids[1], "👍")
    row, note = hermes.turn("next")
    assert note
    # The summary replaced the turn: its row is archived, and the bot's messages no longer hold the note.
    import sqlite3

    with sqlite3.connect(hermes.home / "state.db") as db:
        db.execute("UPDATE messages SET active = 0, compacted = 1 WHERE id <= ?", (row,))
    assert hermes.note(history=[{"role": "user", "content": "[summary]"}]) is None
    hermes.you(ids[3], "❤️")  # still on screen above the summary
    note = hermes.note(history=[{"role": "user", "content": "[summary]"}])
    assert "❤️" in note and "👍" not in note


def test_several_clients_share_one_answer(hermes):
    ids = hermes.chat()
    hermes.you(ids[1], "👍")
    hermes.client = {"name": "desktop"}
    assert hermes.turn("from the desktop")[1]
    hermes.client = {"name": "cedric"}
    assert hermes.turn("from the phone")[1] is None


def test_what_hermes_told_isnt_told_again(hermes):
    """Its own note (``display.message_reactions`` in a terminal) takes them from the same store."""
    ids = hermes.chat()
    hermes.you(ids[1], "👍")
    assert len(hermes.messages.take_unseen_reactions("s-bot")) == 1
    assert hermes.turn("next")[1] is None


def test_the_bots_own_reaction_isnt_news(hermes):
    hermes.chat()
    hermes.note()
    hermes.tool({"emoji": "👍"})
    assert hermes.turn("next")[1] is None


def test_a_restart_changes_nothing(hermes):
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins

    ids = hermes.chat()
    hermes.you(ids[1], "👍")
    assert hermes.turn("next")[1]
    _reset_plugin_managers_for_tests()
    for name in [n for n in sys.modules if n.startswith("hermes_plugins") and "cedric" in n]:
        del sys.modules[name]
    discover_plugins(force=True)
    assert hermes.turn("after")[1] is None


def test_background_turns_leave_it_for_yours(hermes):
    ids = hermes.chat()
    hermes.you(ids[1], "👍")
    assert hermes.note(platform="cron") is None and hermes.note(platform="subagent") is None
    assert hermes.note(platform="bot_room") is None
    assert "👍" in hermes.turn("next")[1]


def test_a_photo_of_yours(hermes):
    hermes.chat()
    photo = hermes.say("s-bot", "user", [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}])
    hermes.you(photo, "😍")
    assert "😍 to their own message (no text, such as a photo)" in hermes.turn("next")[1]
