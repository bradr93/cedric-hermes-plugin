"""Pinned messages inside real Hermes (#398): the plugin loaded by Hermes's own plugin manager,
rows written to Hermes's own store, a rewind done by Hermes's own storage, and the context block
collected through Hermes's own ``pre_llm_call`` dispatch. Run on both pins
(``Tools/plugin-tests.sh`` and ``--hermes v1.0.0``)."""
from __future__ import annotations

import pytest

from conftest import hermes_available

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")


@pytest.fixture
def hermes(hermes_home):
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins, get_plugin_manager
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    _reset_plugin_managers_for_tests()
    discover_plugins(force=True)
    store = open_persistence(profile_scope(home=hermes_home))

    class H:
        home = hermes_home

        @staticmethod
        def rpc(method, params):
            return get_plugin_manager()._plugin_rpc_methods[f"plugin.cedric.{method}"](params, session_id=None)

        @staticmethod
        def chat(session_id, turns, **spec):
            store.sessions.create(NewSession(session_id=session_id, source="cli", **spec))
            return [store.messages.append(session_id, NewMessage(role=role, content=text)) for role, text in turns]

        @staticmethod
        def say(session_id, role, text):
            return store.messages.append(session_id, NewMessage(role=role, content=text))

        messages = store.messages

        @staticmethod
        def hook(session_id, history):
            from hermes_cli.lifecycle import invoke_hook

            # Hermes's own call site's keywords (agent/turn_context.py _collect_pre_llm_call_context).
            results = invoke_hook("pre_llm_call", session_id=session_id, task_id="t", turn_id="u",
                                  user_message="next", conversation_history=history, is_first_turn=not history,
                                  model="m", platform="", parent_session_id="", sender_id="")
            texts = [r["context"] for r in results if isinstance(r, dict) and r.get("context")]
            return [t for t in texts if t.startswith("[Pinned messages")]

    yield H
    _reset_plugin_managers_for_tests()


TURNS = [("user", "Book the Lisbon flights"), ("assistant", "Lisbon: TAP TP1351, Fri 15 Jan, Gatwick 06:15"),
         ("user", "And the kitchen?"), ("assistant", "Kitchen reno: £18,500 with fitting")]


def test_status_lists_pins(hermes):
    assert "pins" in hermes.rpc("status", {})["features"]


def test_pin_list_unpin_through_the_rpc_table(hermes):
    ids = hermes.chat("s-bot", TURNS)
    added = hermes.rpc("pins.add", {"session_id": "s-bot", "row_id": ids[1], "snippet": TURNS[1][1]})
    assert added["pin"]["role"] == "assistant" and added["count"] == 1 and added["chat"] == "s-bot"
    hermes.rpc("pins.add", {"session_id": "s-bot", "row_id": ids[3], "snippet": TURNS[3][1]})
    assert [p["row_id"] for p in hermes.rpc("pins.list", {"session_id": "s-bot"})["pins"]] == [ids[3], ids[1]]
    assert hermes.rpc("pins.remove", {"session_id": "s-bot", "row_id": ids[3]})["removed"] is True
    assert [p["row_id"] for p in hermes.rpc("pins.list", {"session_id": "s-bot"})["pins"]] == [ids[1]]


def test_refusals_come_back_as_words(hermes):
    hermes.chat("s-bot", TURNS)
    assert hermes.rpc("pins.add", {"session_id": "s-bot", "row_id": 999, "snippet": "x"})["error"].startswith("That message")
    assert "session_id" in hermes.rpc("pins.list", {})["error"]


def test_an_unknown_bot_is_refused(hermes):
    with pytest.raises(ValueError):
        hermes.rpc("pins.list", {"profile": "../etc", "session_id": "s"})


def test_a_rewound_message_loses_its_pin(hermes):
    """Edit & resend / Retry (#395) rewind the turn on the server: its pin goes."""
    ids = hermes.chat("s-bot", TURNS)
    hermes.rpc("pins.add", {"session_id": "s-bot", "row_id": ids[1], "snippet": TURNS[1][1]})
    hermes.rpc("pins.add", {"session_id": "s-bot", "row_id": ids[3], "snippet": TURNS[3][1]})
    hermes.messages.rewind_user_turn("s-bot", 1)  # the second user turn and its reply
    assert [p["row_id"] for p in hermes.rpc("pins.list", {"session_id": "s-bot"})["pins"]] == [ids[1]]


def test_new_topic_keeps_the_chats_pins(hermes):
    """New topic (session.mutate reset) runs the next turns in a child marked _reset_from."""
    ids = hermes.chat("s-bot", TURNS)
    hermes.rpc("pins.add", {"session_id": "s-bot", "row_id": ids[1], "snippet": TURNS[1][1]})
    hermes.chat("s-fresh", [("user", "New topic")], parent_session_id="s-bot",
                model_config={"_reset_from": "s-bot"})
    listed = hermes.rpc("pins.list", {"session_id": "s-fresh"})
    assert listed["chat"] == "s-bot" and [p["row_id"] for p in listed["pins"]] == [ids[1]]
    assert hermes.hook("s-fresh", []) and "Lisbon" in hermes.hook("s-fresh", [])[0]


def test_a_branch_is_its_own_chat(hermes):
    ids = hermes.chat("s-bot", TURNS)
    hermes.rpc("pins.add", {"session_id": "s-bot", "row_id": ids[1], "snippet": TURNS[1][1]})
    hermes.chat("s-branch", [("user", "Side question")], parent_session_id="s-bot",
                model_config={"_branched_from": "s-bot"})
    assert hermes.rpc("pins.list", {"session_id": "s-branch"})["pins"] == []
    assert hermes.rpc("pins.add", {"session_id": "s-branch", "row_id": ids[1], "snippet": "x"})["error"]


def test_hermess_dispatch_tells_the_bot_once(hermes):
    ids = hermes.chat("s-bot", TURNS)
    assert hermes.hook("s-bot", []) == []  # no pins: nothing, not even a store opened
    hermes.rpc("pins.add", {"session_id": "s-bot", "row_id": ids[1], "snippet": TURNS[1][1]})
    (told,) = hermes.hook("s-bot", [{"role": "user", "content": "hi"}])
    assert "from you: Lisbon: TAP TP1351" in told
    carried = [{"role": "user", "content": "hi\n\n" + told}, {"role": "assistant", "content": "ok"}]
    assert hermes.hook("s-bot", carried) == []
    # Another client's turn in the same chat (Telegram, a schedule) is told too: no Cedric gate.
    assert hermes.hook("s-bot", [{"role": "user", "content": "from telegram"}])


def test_a_rewound_pin_is_never_told(hermes):
    ids = hermes.chat("s-bot", TURNS)
    hermes.rpc("pins.add", {"session_id": "s-bot", "row_id": ids[3], "snippet": TURNS[3][1]})
    hermes.messages.rewind_user_turn("s-bot", 1)
    assert hermes.hook("s-bot", [{"role": "user", "content": "x"}]) == []
