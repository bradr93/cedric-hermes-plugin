"""Threads on a message inside real Hermes (#508): the plugin loaded by Hermes's own plugin
manager, a branch written to Hermes's own store the way its branch marks one (``lineage_kind``
BRANCH naming the parent), a rewind done by Hermes's own storage, and the RPCs called through
Hermes's RPC table. Run on both pins (``Tools/plugin-tests.sh`` and ``--hermes v1.0.3``). The
gateway's own ``session.mutate branch`` is checked on the rig (``Tools/e2e/capture-threads.py``)
and in ``RealHermesThreadsTests``."""
from __future__ import annotations

import pytest

from conftest import hermes_available

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")


@pytest.fixture
def hermes(hermes_home):
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins, get_plugin_manager
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession, SessionLineageKind
    from persistence_assembly import open_persistence, profile_scope

    _reset_plugin_managers_for_tests()
    discover_plugins(force=True)
    store = open_persistence(profile_scope(home=hermes_home))

    class H:
        home = hermes_home
        messages = store.messages
        sessions = store.sessions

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

        @staticmethod
        def tool_turn(session_id, question, answer):
            """A turn as Hermes stores one that used 4 tools in two rounds: the question, each
            round's tool-call line and its tool results, then the answer."""
            ids = [H.say(session_id, "user", question)]
            for round_ in range(2):
                calls = tuple({"id": f"call-{round_}-{n}", "type": "function",
                               "function": {"name": "web_search", "arguments": "{}"}} for n in range(2))
                ids.append(store.messages.append(session_id, NewMessage(
                    role="assistant", content="Let me check the timetable." if round_ == 0 else "", tool_calls=calls)))
                for call in calls:
                    ids.append(store.messages.append(session_id, NewMessage(
                        role="tool", content="{}", tool_call_id=call["id"], tool_name="web_search")))
            ids.append(H.say(session_id, "assistant", answer))
            return ids

        @staticmethod
        def compact(session_id, replacement):
            return store.messages.compact(session_id, [NewMessage(role=r, content=t, compressed_summary=summary)
                                                       for r, t, summary in replacement],
                                          carried_tail_count=1)

        @staticmethod
        def branch(parent, child, turns):
            """What Hermes's branch leaves: a BRANCH session naming the parent, the chat copied
            into its own new rows. Answers the thread's newest row (Cedric's boundary)."""
            ids = H.chat(child, turns, parent_session_id=parent, lineage_kind=SessionLineageKind.BRANCH)
            return ids[-1]

    yield H
    _reset_plugin_managers_for_tests()


TURNS = [("user", "When does the 10:03 get in?"), ("assistant", "The 10:03 from King's Cross gets into Leeds at 12:14."),
         ("user", "And back?"), ("assistant", "The 17:33 back gets in at 19:45.")]


def test_status_lists_threads(hermes):
    assert "threads" in hermes.rpc("status", {})["features"]


def test_a_branch_is_marked_as_hermes_marks_one(hermes):
    hermes.chat("s-bot", TURNS)
    hermes.branch("s-bot", "s-thread", TURNS)
    assert hermes.sessions.get("s-thread").branched_from == "s-bot"


def test_link_list_and_count_replies(hermes):
    ids = hermes.chat("s-bot", TURNS)
    boundary = hermes.branch("s-bot", "s-thread", TURNS)
    linked = hermes.rpc("threads.link", {"session_id": "s-bot", "thread_session_id": "s-thread", "row_id": ids[1],
                                         "snippet": TURNS[1][1], "boundary_row_id": boundary})
    assert linked["chat"] == "s-bot"
    assert linked["thread"]["role"] == "assistant" and linked["thread"]["replies"] == 0
    hermes.say("s-thread", "user", "Is there a later one?")
    hermes.say("s-thread", "assistant", "The 11:03, in at 13:14.")
    [thread] = hermes.rpc("threads.list", {"session_id": "s-bot"})["threads"]
    assert thread["thread_session_id"] == "s-thread" and thread["row_id"] == ids[1] and thread["replies"] == 2
    assert thread["boundary_row_id"] == boundary and thread["source_gone"] is False


def _linked(hermes):
    ids = hermes.chat("s-bot", TURNS)
    boundary = hermes.branch("s-bot", "s-thread", TURNS)
    hermes.rpc("threads.link", {"session_id": "s-bot", "thread_session_id": "s-thread", "row_id": ids[1],
                                "snippet": TURNS[1][1], "boundary_row_id": boundary})


def _replies(hermes):
    [thread] = hermes.rpc("threads.list", {"session_id": "s-bot"})["threads"]
    return thread["replies"]


def test_a_turn_that_used_tools_is_two_replies(hermes):
    """#508: the phone showed "8 replies" for one question and one answer that used 4 tools."""
    _linked(hermes)
    hermes.tool_turn("s-thread", "Any delays on the 10:03?", "No delays: it's on time.")
    assert hermes.messages.display_count("s-thread") - len(TURNS) == 8  # what the old count showed
    assert _replies(hermes) == 2
    hermes.tool_turn("s-thread", "And the 11:03?", "Also on time.")
    assert _replies(hermes) == 4


def _last_reply(hermes):
    [thread] = hermes.rpc("threads.list", {"session_id": "s-bot"})["threads"]
    return thread["last_reply"]


def test_the_newest_reply_is_previewed_past_tool_rows(hermes):
    """The card's preview: the answer after the tools, never a step line or a tool result."""
    _linked(hermes)
    assert _last_reply(hermes) is None
    hermes.say("s-thread", "user", "Any delays on the 10:03?")
    assert _last_reply(hermes) == {"role": "user", "snippet": "Any delays on the 10:03?"}
    hermes.tool_turn("s-thread", "And the 11:03?", "Also on time.")
    assert _last_reply(hermes) == {"role": "assistant", "snippet": "Also on time."}
    hermes.compact("s-thread", [("user", "[Summary of the chat so far]", True), ("assistant", "Also on time.", False)])
    assert _last_reply(hermes) == {"role": "assistant", "snippet": "Also on time."}


def test_a_compacted_thread_keeps_its_count(hermes):
    """Hermes compacts in place: the display read keeps the originals, the summary isn't a reply."""
    _linked(hermes)
    hermes.tool_turn("s-thread", "Any delays on the 10:03?", "No delays: it's on time.")
    hermes.compact("s-thread", [("user", "[Summary of the chat so far]", True),
                                ("assistant", "No delays: it's on time.", False)])
    assert _replies(hermes) == 2
    hermes.say("s-thread", "user", "Thanks")
    assert _replies(hermes) == 3


def test_refusals_come_back_as_words(hermes):
    ids = hermes.chat("s-bot", TURNS)
    hermes.chat("s-other", TURNS)
    row = hermes.say("s-other", "user", "x")
    refused = hermes.rpc("threads.link", {"session_id": "s-bot", "thread_session_id": "s-other", "row_id": ids[1],
                                          "snippet": "x", "boundary_row_id": row})
    assert refused["error"] == "That thread isn't a branch of this chat."
    assert "session_id" in hermes.rpc("threads.list", {})["error"]


def test_a_retried_or_edited_source_keeps_its_thread(hermes):
    """Retry / Edit & resend (#395) rewind the turn: the thread stays, with the saved copy."""
    ids = hermes.chat("s-bot", TURNS)
    boundary = hermes.branch("s-bot", "s-thread", TURNS)
    hermes.rpc("threads.link", {"session_id": "s-bot", "thread_session_id": "s-thread", "row_id": ids[3],
                                "snippet": TURNS[3][1], "boundary_row_id": boundary})
    hermes.messages.rewind_user_turn("s-bot", 1)  # the second user turn and its reply
    [thread] = hermes.rpc("threads.list", {"session_id": "s-bot"})["threads"]
    assert thread["source_gone"] is True and thread["snippet"] == TURNS[3][1]


def test_new_topic_keeps_the_chats_threads(hermes):
    ids = hermes.chat("s-bot", TURNS)
    boundary = hermes.branch("s-bot", "s-thread", TURNS)
    hermes.rpc("threads.link", {"session_id": "s-bot", "thread_session_id": "s-thread", "row_id": ids[1],
                                "snippet": TURNS[1][1], "boundary_row_id": boundary})
    hermes.chat("s-fresh", [("user", "New topic")], parent_session_id="s-bot", model_config={"_reset_from": "s-bot"})
    listed = hermes.rpc("threads.list", {"session_id": "s-fresh"})
    assert listed["chat"] == "s-bot" and [t["thread_session_id"] for t in listed["threads"]] == ["s-thread"]


def test_get_names_the_parent(hermes):
    ids = hermes.chat("s-bot", TURNS)
    boundary = hermes.branch("s-bot", "s-thread", TURNS)
    hermes.rpc("threads.link", {"session_id": "s-bot", "thread_session_id": "s-thread", "row_id": ids[1],
                                "snippet": TURNS[1][1], "boundary_row_id": boundary})
    got = hermes.rpc("threads.get", {"thread_session_id": "s-thread"})
    assert got["chat"] == "s-bot" and got["thread"]["row_id"] == ids[1]
    assert hermes.rpc("threads.get", {"thread_session_id": "s-bot"}) == {"thread": None, "chat": None}
