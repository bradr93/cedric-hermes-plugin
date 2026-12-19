"""Pinned messages' store and context block (#398), without Hermes. ``test_pins_hermes.py`` runs
the same through Hermes's own storage, hook call site and RPC table."""
from __future__ import annotations

import stat
from contextlib import contextmanager

import pytest

from conftest import plugin_module

pins = plugin_module("pins")


class FakeHermes:
    """Hermes's storage reader, as far as pins use it: rows with an owner and a visibility."""

    class _State:
        def __init__(self, session_id, visibility):
            self.session_id = session_id
            self.visibility = type("V", (), {"value": visibility})()
            self.superseded = False

    def __init__(self):
        self.rows: dict[int, tuple[str, str, str]] = {}  # row_id → (session, role, visibility)
        self.reset_from: dict[str, str] = {}
        self.lineage_root: dict[str, str] = {}
        outer = self

        class Lineage:
            def resume_lineage_ids(self, sid):
                root = outer.lineage_root.get(sid)
                return (root, sid) if root else (sid,)

        class Sessions:
            def get(self, sid):
                return type("R", (), {"reset_from": outer.reset_from.get(sid)})()

        class Messages:
            def message_storage_state(self, row_id):
                row = outer.rows.get(row_id)
                return None if row is None else FakeHermes._State(row[0], row[2])

            def message_role(self, sid, row_id):
                row = outer.rows.get(row_id)
                return row[1] if row and row[0] == sid else None

        self.lineage, self.sessions, self.messages = Lineage(), Sessions(), Messages()

    def reader(self, home):
        @contextmanager
        def open_():
            yield self
        return open_()


@pytest.fixture
def hermes():
    fake = FakeHermes()
    for row_id, role in ((1, "user"), (2, "assistant"), (3, "user"), (4, "assistant")):
        fake.rows[row_id] = ("chat", role, "active")
    return fake


def add(home, hermes, row_id, snippet="x", session_id="chat"):
    return pins.add_pin(home, {"session_id": session_id, "row_id": row_id, "snippet": snippet}, reader=hermes.reader)


def listed(home, hermes, session_id="chat"):
    return pins.list_pins(home, {"session_id": session_id}, reader=hermes.reader)


def test_pin_list_unpin_newest_first(tmp_path, hermes):
    add(tmp_path, hermes, 2, "Lisbon: TAP TP1351")
    added = add(tmp_path, hermes, 4, "Kitchen reno: £18,500")
    assert added["count"] == 2 and added["pin"]["role"] == "assistant"
    assert [p["row_id"] for p in listed(tmp_path, hermes)["pins"]] == [4, 2]
    assert pins.remove_pin(tmp_path, {"session_id": "chat", "row_id": 4}, reader=hermes.reader)["removed"] is True
    assert [p["row_id"] for p in listed(tmp_path, hermes)["pins"]] == [2]


def test_the_store_is_private_to_the_server_user(tmp_path, hermes):
    add(tmp_path, hermes, 2)
    mode = (tmp_path / "plugin-data" / "cedric" / "pins.db").stat().st_mode
    assert stat.S_IMODE(mode) == 0o600


def test_role_comes_from_hermes_not_the_app(tmp_path, hermes):
    out = pins.add_pin(tmp_path, {"session_id": "chat", "row_id": 1, "snippet": "hi", "role": "assistant"},
                       reader=hermes.reader)
    assert out["pin"]["role"] == "user"


def test_pinning_twice_keeps_one_pin(tmp_path, hermes):
    first = add(tmp_path, hermes, 2)
    again = add(tmp_path, hermes, 2, "other words")
    assert again["count"] == 1 and again["pin"] == first["pin"]


def test_a_21st_pin_is_refused_in_plain_words(tmp_path, hermes):
    for row_id in range(10, 30):
        hermes.rows[row_id] = ("chat", "user", "active")
        add(tmp_path, hermes, row_id)
    hermes.rows[30] = ("chat", "user", "active")
    with pytest.raises(pins.PinError, match="already has 20 pins"):
        add(tmp_path, hermes, 30)


@pytest.mark.parametrize("params", [{}, {"session_id": "chat"}, {"session_id": "chat", "row_id": True},
                                    {"session_id": "chat", "row_id": -1}, {"session_id": "", "row_id": 1},
                                    {"session_id": "chat", "row_id": 1, "snippet": 5},
                                    {"session_id": "chat", "row_id": 1}, {"session_id": "chat", "row_id": 1, "snippet": " "}])
def test_bad_params_are_refused(tmp_path, hermes, params):
    with pytest.raises(pins.PinError):
        pins.add_pin(tmp_path, params, reader=hermes.reader)


def test_a_rewound_or_missing_row_cannot_be_pinned(tmp_path, hermes):
    hermes.rows[3] = ("chat", "user", "rewound")
    with pytest.raises(pins.PinError, match="isn't in this chat"):
        add(tmp_path, hermes, 3)
    with pytest.raises(pins.PinError):
        add(tmp_path, hermes, 99)


def test_another_chats_row_cannot_be_pinned_here(tmp_path, hermes):
    hermes.rows[50] = ("other", "user", "active")
    with pytest.raises(pins.PinError):
        add(tmp_path, hermes, 50)


def test_a_pin_whose_message_was_rewound_is_dropped(tmp_path, hermes):
    """Edit & resend (#395) rewinds the turn: the pin goes with it."""
    add(tmp_path, hermes, 3)
    add(tmp_path, hermes, 2)
    hermes.rows[3] = ("chat", "user", "rewound")
    assert [p["row_id"] for p in listed(tmp_path, hermes)["pins"]] == [2]
    hermes.rows[3] = ("chat", "user", "active")  # forgotten, not hidden
    assert [p["row_id"] for p in listed(tmp_path, hermes)["pins"]] == [2]


def test_a_compaction_archived_row_stays_pinned(tmp_path, hermes):
    add(tmp_path, hermes, 2)
    hermes.rows[2] = ("chat", "assistant", "compaction_archived")
    assert [p["row_id"] for p in listed(tmp_path, hermes)["pins"]] == [2]


def test_pins_follow_the_chat_through_rotation_and_new_topic(tmp_path, hermes):
    add(tmp_path, hermes, 2)
    hermes.lineage_root["chat-tip"] = "chat"  # a rotated compaction segment
    hermes.reset_from["fresh"] = "chat"  # New topic's child
    assert [p["row_id"] for p in listed(tmp_path, hermes, "chat-tip")["pins"]] == [2]
    assert [p["row_id"] for p in listed(tmp_path, hermes, "fresh")["pins"]] == [2]
    assert listed(tmp_path, hermes, "fresh")["chat"] == "chat"


def test_other_chats_have_their_own_pins(tmp_path, hermes):
    """#393: the chats sheet's other chats each keep their own pins."""
    hermes.rows[60] = ("kitchen", "assistant", "active")
    add(tmp_path, hermes, 2)
    add(tmp_path, hermes, 60, session_id="kitchen")
    assert [p["row_id"] for p in listed(tmp_path, hermes)["pins"]] == [2]
    assert [p["row_id"] for p in listed(tmp_path, hermes, "kitchen")["pins"]] == [60]


def test_a_bot_that_never_pinned_lists_none_without_a_file(tmp_path, hermes):
    assert listed(tmp_path, hermes)["pins"] == []
    assert not (tmp_path / "plugin-data" / "cedric" / "pins.db").exists()


def test_snippets_are_bounded(tmp_path, hermes):
    out = add(tmp_path, hermes, 2, "word " * 400)
    assert len(out["pin"]["snippet"]) <= pins.MAX_SNIPPET


# MARK: The context block


def test_no_store_means_no_context_and_no_reader(tmp_path):
    def boom(home):
        raise AssertionError("the hook opened Hermes's store for a bot with no pins")
    assert pins.context_for(tmp_path, "chat", [], reader=boom) is None


def test_the_bot_is_told_once_until_the_pins_change(tmp_path, hermes):
    add(tmp_path, hermes, 2, "Lisbon: TAP TP1351, Fri 15 Jan")
    first = pins.context_for(tmp_path, "chat", [], reader=hermes.reader)
    assert first.startswith(pins.MARKER) and "from you: Lisbon: TAP TP1351" in first
    history = [{"role": "user", "content": "hi", "api_content": "hi\n\n" + first}]
    assert pins.context_for(tmp_path, "chat", history, reader=hermes.reader) is None
    add(tmp_path, hermes, 1, "Morning")
    second = pins.context_for(tmp_path, "chat", history, reader=hermes.reader)
    assert "from the user: Morning" in second and "Lisbon" in second


def test_the_bot_is_told_again_when_its_copy_left_the_context(tmp_path, hermes):
    """A rewind, a compaction or a new topic took the turn that carried it."""
    add(tmp_path, hermes, 2, "Lisbon")
    assert pins.context_for(tmp_path, "chat", [], reader=hermes.reader)
    assert pins.context_for(tmp_path, "chat", [{"role": "user", "content": "later"}], reader=hermes.reader)


def test_the_last_unpin_is_said_once(tmp_path, hermes):
    add(tmp_path, hermes, 2, "Lisbon")
    told = pins.context_for(tmp_path, "chat", [], reader=hermes.reader)
    history = [{"role": "user", "content": [{"type": "text", "text": "hi\n" + told}]}]
    pins.remove_pin(tmp_path, {"session_id": "chat", "row_id": 2}, reader=hermes.reader)
    assert pins.context_for(tmp_path, "chat", history, reader=hermes.reader) == pins.CLEARED
    history.append({"role": "user", "content": "ok\n" + pins.CLEARED})
    assert pins.context_for(tmp_path, "chat", history, reader=hermes.reader) is None


def test_the_block_stays_small(tmp_path, hermes):
    for row_id in range(10, 30):
        hermes.rows[row_id] = ("chat", "assistant", "active")
        add(tmp_path, hermes, row_id, "x" * 600)
    assert len(pins.context_for(tmp_path, "chat", [], reader=hermes.reader)) < 3_500


def test_the_hook_never_raises(tmp_path):
    def broken():
        raise OSError("no home")
    assert pins.pre_llm_call(broken, session_id="chat") is None
