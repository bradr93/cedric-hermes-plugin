"""Reactions (#559), the parts that need no Hermes: which emoji is allowed, what a message's snippet
says, the note, the ledger, and what the middleware does to each provider's request."""
from __future__ import annotations

import copy

import pytest

from conftest import plugin_module

reactions = plugin_module("reactions")
Told = reactions.Told


@pytest.mark.parametrize("emoji", ["👍", "❤️", "❤", "👍🏽", "😂", "‼️", "🇬🇧", "1️⃣", "👩‍💻", "👨‍👩‍👧‍👦", "🏴󠁧󠁢󠁷󠁬󠁳󠁿", " 🎉 "])
def test_one_emoji_is_allowed(emoji):
    assert reactions.one_emoji(emoji) == emoji.strip()


@pytest.mark.parametrize("words", ["ok", "👍 nice", "👍👍", "thumbs up", "a", "5", "é", "日", "!", ":)", "👍" * 30])
def test_words_are_refused(words):
    with pytest.raises(reactions.Refused):
        reactions.one_emoji(words)


@pytest.mark.parametrize("nothing", ["", "  ", None])
def test_empty_takes_it_off(nothing):
    assert reactions.one_emoji(nothing) is None


def test_the_listed_line_keeps_reactions_occasional():
    """Hermes lists a plugin's tool by its first sentence, cut at 80 characters."""
    first = reactions.SCHEMA["description"].split(". ")[0] + "."
    assert len(first) <= 80 and "Now and then" in first
    assert "never replaces an answer" in reactions.SCHEMA["description"]


def test_a_snippet_is_what_the_person_sees():
    assert reactions.snippet_of("Book   the\nflights") == "Book the flights"
    assert reactions.snippet_of("x" * 500) == "x" * 139 + "…"
    stored = "What's this?\n[Image attached at: /home/me/cache/a.png]\n[screenshot]\n[Cedric: you're replying"
    assert reactions.snippet_of(stored) == "What's this?"
    assert reactions.snippet_of(stored, {"typed_ask": "What's this?"}) == "What's this?"
    assert reactions.snippet_of("[Image attached at: /home/me/cache/a.png]\n[screenshot]\n[Cedric: x]") == ""
    assert reactions.snippet_of([{"type": "text", "text": "Look"}, {"type": "image_url", "image_url": {}}]) == "Look"
    assert reactions.snippet_of('Booked.\n```cedric-card\n{"type":"event"}\n```') == "Booked."
    assert reactions.snippet_of(None) == ""


def test_the_note_says_which_message_and_is_found_again():
    text = reactions.note_text("0a1b2c3d", [Told(1, "assistant", "👍", "Booked."), Told(2, "user", "😂", "")])
    assert '- 👍 to your message: "Booked."' in text
    assert "- 😂 to their own message (no text, such as a photo)" in text
    assert reactions.notes_in([{"role": "user", "content": "hi", "api_content": "hi\n\n" + text, "_row_id": 7}]) == {"0a1b2c3d": 7}
    assert reactions.notes_in([{"role": "user", "content": [{"type": "text", "text": text}]}]) == {"0a1b2c3d": None}
    assert reactions.notes_in([{"role": "assistant", "content": text}]) == {}


def test_a_long_list_is_counted():
    text = reactions.note_text("0a1b2c3d", [Told(i, "assistant", "👍", f"m{i}") for i in range(14)])
    assert text.count("- 👍") == 10 and "and 4 earlier" in text and "m13" in text and '"m3"' not in text


def test_the_ledger_is_private_and_bounded(tmp_path):
    ledger = reactions.Ledger(tmp_path)
    assert ledger.told("c") == [] and not ledger.path.exists()  # reading makes no file
    ledger.save("c", [Told(i, "user", "👍", "", "n", "t") for i in range(150)])
    assert ledger.path.stat().st_mode & 0o777 == 0o600
    assert len(ledger.told("c")) == reactions.MAX_TOLD and ledger.told("other") == []
    ledger.carried("c", "n", 99)
    assert {(e.carrier, e.confirmed) for e in ledger.told("c")} == {(99, True)}


# MARK: The model's tool list

LISTING = ("Search tools.\nDeferred tool catalog:\n- apple_reminders: List open Apple reminders.\n"
           "- cedric_react: Now and then, react to the user's message with one emoji, like a tapback.\n"
           "github tools (2):\n- issues: x\n- pulls: y")
SHORT = LISTING.replace("- cedric_react: Now and then, react to the user's message with one emoji, like a tapback.\n", "")


def chat(name, text="d"):
    return {"type": "function", "function": {"name": name, "description": text, "parameters": {}}}


def flat(name, text="d"):
    return {"name": name, "description": text, "input_schema": {}}


def bedrock(name, text="d"):
    return {"toolSpec": {"name": name, "description": text, "inputSchema": {}}}


@pytest.mark.parametrize("shape", [chat, flat])
def test_the_tool_leaves_the_list_where_it_isnt_offered(shape):
    request = {"model": "m", "messages": [], "tools": [shape("terminal"), shape("tool_search", LISTING), shape("cedric_react")]}
    before = copy.deepcopy(request)
    changed = reactions.filtered(request, lambda: False)
    assert changed["tools"] == [shape("terminal"), shape("tool_search", SHORT)]
    assert changed["model"] == "m" and request == before  # Hermes's own list is never touched
    assert reactions.filtered(request, lambda: True) is None


def test_bedrocks_shape():
    request = {"toolConfig": {"tools": [bedrock("tool_search", LISTING)], "toolChoice": {}}}
    changed = reactions.filtered(request, lambda: False)
    assert changed["toolConfig"] == {"tools": [bedrock("tool_search", SHORT)], "toolChoice": {}}


def test_names_only_listings_too():
    request = {"tools": [chat("tool_search", "Catalog:\n- cedric_react\n- other")]}
    assert reactions.filtered(request, lambda: False)["tools"] == [chat("tool_search", "Catalog:\n- other")]


def test_hermess_own_tool_wins():
    for native in (chat("react_to_message"), chat("tool_search", LISTING + "\n- react_to_message: React")):
        request = {"tools": [native, chat("cedric_react")]}
        assert "cedric_react" not in str(reactions.filtered(request, lambda: True))


def test_requests_without_the_tool_are_left_alone():
    def never():
        raise AssertionError("asked about a chat for nothing")

    for request in ({}, {"tools": None}, {"tools": [chat("terminal")]}, None, {"toolConfig": {}}):
        assert reactions.filtered(request, never) is None
    alone = {"tools": [chat("cedric_react")], "tool_choice": "auto", "model": "m"}
    assert reactions.filtered(alone, lambda: False) == {"model": "m"}
