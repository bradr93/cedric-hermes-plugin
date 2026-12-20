"""Threads on a message (#508): the link store, without Hermes. ``test_threads_hermes.py`` runs
the same through Hermes's own storage, branch and RPC table."""
from __future__ import annotations

import stat
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from conftest import plugin_module

threads = plugin_module("threads")


class FakeHermes:
    """Hermes's storage reader, as far as threads use it."""

    class _State:
        def __init__(self, session_id, visibility):
            self.session_id = session_id
            self.visibility = type("V", (), {"value": visibility})()
            self.superseded = False

    def __init__(self):
        self.rows: dict[int, tuple[str, str, str]] = {}  # row_id → (session, role, visibility)
        self.extra: dict[int, dict] = {}  # row_id → tool_calls, compressed_summary, display_kind, content
        self.reads: list = []
        self.sessions_: dict[str, dict] = {}
        self.lineage_root: dict[str, str] = {}
        self.tip: dict[str, str] = {}
        outer = self

        class Lineage:
            def resume_lineage_ids(self, sid):
                root = outer.lineage_root.get(sid, sid)
                tip = outer.tip.get(root, sid)
                return (root, tip) if tip != root else (root,)

        class Sessions:
            def get(self, sid):
                spec = outer.sessions_.get(sid)
                if spec is None:
                    return None
                return type("R", (), {"reset_from": None, "branched_from": spec.get("branched_from"),
                                      "last_activity_at": spec.get("last_activity_at")})()

        class Messages:
            def message_storage_state(self, row_id):
                row = outer.rows.get(row_id)
                return None if row is None else FakeHermes._State(row[0], row[2])

            def message_role(self, sid, row_id):
                row = outer.rows.get(row_id)
                return row[1] if row and row[0] == sid else None

            def display_count(self, sid):
                return sum(1 for r in outer.rows.values() if r[0] == sid and r[2] == "active")

            def read_transcript(self, sid, request):
                """Hermes's DISPLAY read, newest page first (``latest``), chronological in the page."""
                outer.reads.append(request)
                sids = {sid, outer.lineage_root.get(sid, sid)} if request.include_lineage else {sid}
                rows = [SimpleNamespace(id=i, role=r[1], **{"content": "text", "tool_calls": None,
                                                           "compressed_summary": False, "display_kind": None,
                                                           **outer.extra.get(i, {})})
                        for i, r in sorted(outer.rows.items()) if r[0] in sids and r[2] in ("active", "compacted")]
                end = len(rows) - request.offset
                return tuple(rows[max(0, end - request.limit):max(0, end)])

        self.lineage, self.sessions, self.messages = Lineage(), Sessions(), Messages()
        self.next_row = 1

    def say(self, sid, role, visibility="active", **extra):
        row = self.next_row
        self.next_row += 1
        self.rows[row] = (sid, role, visibility)
        if extra:
            self.extra[row] = extra
        return row

    def tool_turn(self, sid, tools=4):
        """One user message and one answer that used ``tools`` tools in two rounds: what the
        phone showed as "Thought 19s · 4 tools" under one reply."""
        self.say(sid, "user")
        for round_ in range(2):
            self.say(sid, "assistant", tool_calls=[{"id": f"c{round_}"}],
                     content="Let me look" if round_ == 0 else "")
            for _ in range(tools // 2):
                self.say(sid, "tool")
        self.say(sid, "assistant")

    def branch(self, parent, child):
        """Hermes's branch: the parent's shown rows copied into new rows of a new session."""
        self.sessions_[child] = {"branched_from": parent}
        copied = [self.say(child, r[1]) for _, r in sorted(self.rows.items()) if r[0] == parent and r[2] == "active"]
        return copied[-1]

    def reader(self, home):
        @contextmanager
        def open_():
            yield self
        return open_()


@pytest.fixture
def hermes(monkeypatch):
    monkeypatch.setattr(threads, "_transcript_read", lambda **fields: SimpleNamespace(**fields))
    fake = FakeHermes()
    fake.sessions_["chat"] = {}
    for role in ("user", "assistant", "user", "assistant"):
        fake.say("chat", role)
    return fake


def link(home, hermes, thread="thread", row_id=2, boundary=None, snippet="The 10:03 gets in at 12:14", chat="chat"):
    params = {"session_id": chat, "thread_session_id": thread, "row_id": row_id, "snippet": snippet,
              "boundary_row_id": boundary}
    return threads.link_thread(home, params, reader=hermes.reader, now=1000.0)


def listed(home, hermes, chat="chat"):
    return threads.list_threads(home, {"session_id": chat}, reader=hermes.reader)["threads"]


def test_link_then_list_counts_only_replies(tmp_path, hermes):
    boundary = hermes.branch("chat", "thread")
    answer = link(tmp_path, hermes, boundary=boundary)
    assert answer["chat"] == "chat"
    thread = answer["thread"]
    assert thread["thread_session_id"] == "thread" and thread["row_id"] == 2 and thread["role"] == "assistant"
    assert thread["replies"] == 0 and thread["last_reply_at"] is None and thread["source_gone"] is False
    assert thread["boundary_row_id"] == boundary
    hermes.say("thread", "user")
    hermes.say("thread", "assistant")
    hermes.sessions_["thread"]["last_activity_at"] = 2000.0
    [shown] = listed(tmp_path, hermes)
    assert shown["replies"] == 2 and shown["last_reply_at"] == 2000.0


def test_replies_count_messages_not_tool_rows(tmp_path, hermes):
    """#508: one question and one answer that used 4 tools is 2 replies, not 8."""
    link(tmp_path, hermes, boundary=hermes.branch("chat", "thread"))
    hermes.tool_turn("thread")
    assert hermes.messages.display_count("thread") - 4 == 8  # what the phone showed
    [shown] = listed(tmp_path, hermes)
    assert shown["replies"] == 2


def test_replies_skip_step_lines_hidden_rows_and_summaries(tmp_path, hermes):
    link(tmp_path, hermes, boundary=hermes.branch("chat", "thread"))
    hermes.say("thread", "user")
    hermes.say("thread", "assistant")  # a step line: its tool row follows, no tool_calls stored
    hermes.say("thread", "tool")
    hermes.say("thread", "assistant", display_kind="failed_turn")
    hermes.say("thread", "user", compressed_summary=True)
    hermes.say("thread", "assistant", content="   ")
    hermes.say("thread", "system")
    hermes.say("thread", "assistant", content=[{"type": "text", "text": "Here"}])
    [shown] = listed(tmp_path, hermes)
    assert shown["replies"] == 2


def test_last_reply_is_the_newest_message_not_a_tool_row(tmp_path, hermes):
    """The card's preview (#508): the newest message the count counts, never a step line or tool."""
    answer = link(tmp_path, hermes, boundary=hermes.branch("chat", "thread"))
    assert answer["thread"]["last_reply"] is None
    hermes.say("thread", "user", content="Can you check the 09:33?")
    [shown] = listed(tmp_path, hermes)
    assert shown["last_reply"] == {"role": "user", "snippet": "Can you check the 09:33?"}
    hermes.say("thread", "assistant", content="Let me look", tool_calls=[{"id": "c"}])
    hermes.say("thread", "tool", content="{\"fare\": 41}")
    hermes.say("thread", "assistant", content="  The 09:33 is cheaper if you can leave earlier.\n")
    hermes.say("thread", "assistant", display_kind="failed_turn", content="Something broke")
    [shown] = listed(tmp_path, hermes)
    assert shown["replies"] == 2
    assert shown["last_reply"] == {"role": "assistant", "snippet": "The 09:33 is cheaper if you can leave earlier."}


def test_last_reply_snippet_is_bounded_and_reads_text_parts(tmp_path, hermes):
    link(tmp_path, hermes, boundary=hermes.branch("chat", "thread"))
    hermes.say("thread", "user", content=[{"type": "image_url", "image_url": {"url": "x"}},
                                          {"type": "text", "text": "What's this?"}])
    [shown] = listed(tmp_path, hermes)
    assert shown["last_reply"] == {"role": "user", "snippet": "What's this?"}
    hermes.say("thread", "user", content=[{"type": "image_url", "image_url": {"url": "x"}}])
    [shown] = listed(tmp_path, hermes)
    assert shown["last_reply"] == {"role": "user", "snippet": ""}  # a photo alone: no words
    hermes.say("thread", "assistant", content="word " * 1000)
    [shown] = listed(tmp_path, hermes)
    snippet = shown["last_reply"]["snippet"]
    assert len(snippet) == threads.MAX_SOURCE and snippet.endswith("…")


def test_replies_read_back_only_past_the_boundary(tmp_path, hermes, monkeypatch):
    """The read grows with the replies, not with the copied chat; replies span pages."""
    monkeypatch.setattr(threads, "REPLY_PAGE", 3)
    for role in ("user", "assistant") * 10:
        hermes.say("chat", role)
    link(tmp_path, hermes, boundary=hermes.branch("chat", "thread"))
    hermes.reads.clear()
    hermes.tool_turn("thread")  # 8 rows: a step line's tool rows cross pages
    [shown] = listed(tmp_path, hermes)
    assert shown["replies"] == 2
    assert [r.offset for r in hermes.reads] == [0, 3, 6]


def test_linking_again_answers_the_same_link(tmp_path, hermes):
    boundary = hermes.branch("chat", "thread")
    first = link(tmp_path, hermes, boundary=boundary)["thread"]
    hermes.say("thread", "user")  # the first message went before the retry landed
    again = link(tmp_path, hermes, boundary=boundary)["thread"]
    assert again["created_at"] == first["created_at"] and again["replies"] == 1
    assert len(listed(tmp_path, hermes)) == 1


def test_one_thread_per_message(tmp_path, hermes):
    link(tmp_path, hermes, boundary=hermes.branch("chat", "thread"))
    with pytest.raises(threads.ThreadError, match="already has a thread"):
        link(tmp_path, hermes, thread="other", boundary=hermes.branch("chat", "other"))


def test_refuses_a_session_that_isnt_a_branch_of_the_chat(tmp_path, hermes):
    hermes.sessions_["elsewhere"] = {}
    hermes.sessions_["stranger"] = {"branched_from": "elsewhere"}
    row = hermes.say("stranger", "user")
    with pytest.raises(threads.ThreadError, match="isn't a branch of this chat"):
        link(tmp_path, hermes, thread="stranger", boundary=row)
    hermes.sessions_["plain"] = {}
    row = hermes.say("plain", "user")
    with pytest.raises(threads.ThreadError, match="isn't a branch"):
        link(tmp_path, hermes, thread="plain", boundary=row)


def test_refuses_a_boundary_from_another_session(tmp_path, hermes):
    hermes.branch("chat", "thread")
    with pytest.raises(threads.ThreadError, match="boundary_row_id"):
        link(tmp_path, hermes, boundary=2)  # the parent's row, not the thread's


def test_refuses_a_message_the_chat_no_longer_shows(tmp_path, hermes):
    boundary = hermes.branch("chat", "thread")
    hermes.rows[2] = ("chat", "assistant", "rewound")
    with pytest.raises(threads.ThreadError, match="isn't in this chat"):
        link(tmp_path, hermes, boundary=boundary)


def test_bad_params_are_refused_in_words(tmp_path, hermes):
    for params, words in (({}, "session_id"), ({"session_id": "chat"}, "thread_session_id"),
                          ({"session_id": "chat", "thread_session_id": "t", "row_id": 0}, "row_id"),
                          ({"session_id": "chat", "thread_session_id": "t", "row_id": 2, "boundary_row_id": True},
                           "boundary_row_id"),
                          ({"session_id": "chat", "thread_session_id": "t", "row_id": 2, "boundary_row_id": 3,
                            "snippet": " "}, "snippet")):
        with pytest.raises(threads.ThreadError, match=words):
            threads.link_thread(tmp_path, params, reader=hermes.reader)


def test_source_gone_keeps_the_thread_and_its_saved_copy(tmp_path, hermes):
    link(tmp_path, hermes, boundary=hermes.branch("chat", "thread"), snippet="Hold a window seat")
    hermes.rows[2] = ("chat", "assistant", "rewound")  # Retry replaced it
    [shown] = listed(tmp_path, hermes)
    assert shown["source_gone"] is True and shown["snippet"] == "Hold a window seat"


def test_a_thread_hermes_no_longer_has_is_forgotten(tmp_path, hermes):
    link(tmp_path, hermes, boundary=hermes.branch("chat", "thread"))
    del hermes.sessions_["thread"]
    assert listed(tmp_path, hermes) == []
    hermes.sessions_["thread"] = {"branched_from": "chat"}
    assert listed(tmp_path, hermes) == []  # dropped, not hidden


def test_a_compacted_thread_answers_its_current_segment(tmp_path, hermes):
    link(tmp_path, hermes, boundary=hermes.branch("chat", "thread"))
    hermes.sessions_["thread-2"] = {"branched_from": None, "last_activity_at": 3000.0}
    hermes.lineage_root["thread-2"] = "thread"
    hermes.tip["thread"] = "thread-2"
    hermes.say("thread-2", "user", compressed_summary=True)
    hermes.tool_turn("thread-2")
    [shown] = listed(tmp_path, hermes)
    assert shown["thread_session_id"] == "thread-2" and shown["replies"] == 2
    got = threads.get_thread(tmp_path, {"thread_session_id": "thread-2"}, reader=hermes.reader)
    assert got["chat"] == "chat" and got["thread"]["row_id"] == 2


def test_get_names_the_parent_chat_or_nothing(tmp_path, hermes):
    link(tmp_path, hermes, boundary=hermes.branch("chat", "thread"))
    got = threads.get_thread(tmp_path, {"thread_session_id": "thread"}, reader=hermes.reader)
    assert got["chat"] == "chat" and got["thread"]["thread_session_id"] == "thread"
    none = threads.get_thread(tmp_path, {"thread_session_id": "chat"}, reader=hermes.reader)
    assert none == {"thread": None, "chat": None}


def test_list_without_a_store_is_empty_and_writes_nothing(tmp_path, hermes):
    assert listed(tmp_path, hermes) == []
    assert not (tmp_path / "plugin-data" / "cedric" / "threads.db").exists()


def test_the_saved_copy_is_bounded_and_keeps_lines(tmp_path, hermes):
    text = "Line one\nLine two\n" + "x" * 5000
    thread = link(tmp_path, hermes, boundary=hermes.branch("chat", "thread"), snippet=text)["thread"]
    assert thread["snippet"].startswith("Line one\nLine two") and len(thread["snippet"]) == threads.MAX_SOURCE


def test_the_store_is_private(tmp_path, hermes):
    link(tmp_path, hermes, boundary=hermes.branch("chat", "thread"))
    mode = (tmp_path / "plugin-data" / "cedric" / "threads.db").stat().st_mode
    assert stat.S_IMODE(mode) == 0o600
