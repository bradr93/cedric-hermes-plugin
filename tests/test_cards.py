"""The card skill inside real Hermes (#54): the plugin registers ``cedric:cards``, Hermes's own
skill tools find it, and its example block matches the schema in README.md.

Whether a model actually writes a card on request needs a live model; that's checked by hand.
"""
from __future__ import annotations

import json
import re

import pytest

from conftest import PLUGIN_DIR, hermes_available

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")

SKILL = PLUGIN_DIR / "skills" / "cards" / "SKILL.md"
TYPES = {"weather", "link", "event", "email", "checklist", "shipment", "choice", "place"}
WEATHER_V2 = {"now_c", "feels_c", "condition", "is_night", "rain_chance", "hours"}
#: The app's condition words (spec §4.2, WeatherCard.Condition).
CONDITIONS = {"clear", "partly_cloudy", "cloudy", "fog", "drizzle", "rain", "heavy_rain", "sleet", "snow", "thunder", "wind"}
#: The schema version each type is written with: ``choice`` is new in v2 (#248), ``place`` in v3 (#302).
VERSIONS = {kind: 1 for kind in TYPES} | {"choice": 2, "place": 3}
#: The shipment words the app draws as steps, plus ``exception`` (spec §2.2).
SHIPMENT_STATUSES = {"ordered", "shipped", "in_transit", "out_for_delivery", "delivered", "exception"}


@pytest.fixture
def manager(hermes_home):
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins, get_plugin_manager

    _reset_plugin_managers_for_tests()
    discover_plugins(force=True)
    yield get_plugin_manager()
    _reset_plugin_managers_for_tests()


def test_the_skill_is_registered_under_the_plugin_s_name(manager, hermes_home):
    assert manager.find_plugin_skill("cedric:cards") == hermes_home / "plugins" / "cedric" / "skills" / "cards" / "SKILL.md"
    assert "cards" in manager._plugin_rpc_methods["plugin.cedric.status"]({}, session_id=None)["features"]


def test_hermes_skill_view_reads_it(manager):
    from tools.skills_tool import skill_view

    shown = json.loads(skill_view("cedric:cards"))
    assert shown.get("success", True), shown
    assert "cedric-card" in json.dumps(shown)


def _blocks(text):
    return re.findall(r"```cedric-card\n(.*?)\n```", text, re.S)


@pytest.mark.parametrize("doc", [SKILL, PLUGIN_DIR / "README.md"])
def test_the_examples_follow_the_schema(doc):
    blocks = _blocks(doc.read_text())
    assert blocks
    for raw in blocks:
        card = json.loads(raw)
        assert card["type"] in TYPES
        assert isinstance(card["text"], str) and card["text"]
        # v2 for choice (#248), and for weather that uses a v2 field (#335), so v1-shaped cards
        # draw on older apps.
        weather_v2 = card["type"] == "weather" and set(card.get("data", {})) & WEATHER_V2
        assert card.get("v", 1) == (2 if weather_v2 else VERSIONS[card["type"]])
        if card["type"] == "choice":
            _check_choice(card)
        if card["type"] == "link":
            assert card["data"]["url"].startswith("https://")
        if card["type"] == "place":
            data = card["data"]
            assert data.get("address") or ("lat" in data and "lon" in data)


def _check_choice(card):
    """The app's checks (spec §2.2): 2–4 options, labels ≤ 40 and unique, details ≤ 24."""
    assert card.get("title"), "a choice's title is its question"
    options = card["data"]["options"]
    assert 2 <= len(options) <= 4
    labels = [option["label"].strip().lower() for option in options]
    assert len(set(labels)) == len(labels)
    for option in options:
        assert 0 < len(option["label"]) <= 40
        assert len(option.get("detail", "")) <= 24
        assert option.get("reply", option["label"]).strip()


def test_both_docs_show_a_choice():
    for doc in (SKILL, PLUGIN_DIR / "README.md"):
        assert any(json.loads(raw)["type"] == "choice" for raw in _blocks(doc.read_text())), doc


def test_the_skill_teaches_the_rules():
    skill = SKILL.read_text()
    assert "clarify tool" in skill
    assert "`https://`" in skill
    for status in SHIPMENT_STATUSES:
        assert f"`{status}`" in skill


def test_every_type_is_documented_in_both_places():
    skill, readme = SKILL.read_text(), (PLUGIN_DIR / "README.md").read_text()
    for kind in TYPES:
        assert f"`{kind}`" in skill and f"`{kind}`" in readme


@pytest.mark.parametrize("doc", [SKILL, PLUGIN_DIR / "README.md"])
def test_an_email_that_can_be_sent_in_its_thread(doc):
    """#334: both docs show an email card with ``reply_to`` and ``can_send``, the fields the app
    reads (an object with a string ``thread`` and an address ``account``; a JSON bool)."""
    sendable = [card for card in map(json.loads, _blocks(doc.read_text()))
                if card["type"] == "email" and "reply_to" in card.get("data", {})]
    assert sendable, f"{doc.name} has no email card with reply_to"
    for card in sendable:
        data = card["data"]
        assert data["can_send"] is True
        assert isinstance(data["reply_to"]["thread"], str) and data["reply_to"]["thread"]
        assert re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", data["reply_to"]["account"])
        assert re.fullmatch(r"[^@\s,]+@[^@\s,]+\.[^@\s,]+", data["to"]) and data["body"]


def test_the_skill_says_to_send_only_after_the_tap():
    skill = SKILL.read_text()
    assert "Never send a draft on your own" in skill and "Send the email to" in skill
    assert re.search(r"^version: 1\.5\.0$", skill, re.M)


def _weather_v2(doc):
    return [c for c in map(json.loads, _blocks(doc.read_text())) if c["type"] == "weather" and c.get("v") == 2]


def test_the_skill_shows_a_full_v2_weather_card_and_a_now_only_one():
    cards = _weather_v2(SKILL)
    full = next(c["data"] for c in cards if "hours" in c["data"])
    assert {"now_c", "feels_c", "condition", "high_c", "low_c", "rain_chance"} <= set(full)
    assert 1 <= len(full["hours"]) <= 6
    assert any(set(c["data"]) == {"place", "now_c", "feels_c", "condition"} for c in cards), "a now-only card"


@pytest.mark.parametrize("doc", [SKILL, PLUGIN_DIR / "README.md"])
def test_v2_weather_examples_pass_the_app_s_checks(doc):
    """The checks WeatherCard.decode makes, so an example never shows as text in the app."""
    cards = _weather_v2(doc)
    assert cards
    for card in cards:
        data = card["data"]
        for key in ("now_c", "feels_c", "high_c", "low_c"):
            assert key not in data or -90 <= data[key] <= 60
        assert "rain_chance" not in data or 0 <= data["rain_chance"] <= 100
        assert "condition" not in data or data["condition"] in CONDITIONS
        for hour in data.get("hours", []):
            assert re.fullmatch(r"\d{2}:\d{2}", hour["time"]), hour
            assert hour.get("condition", "clear") in CONDITIONS
            assert -90 <= hour.get("temp_c", 0) <= 60 and 0 <= hour.get("rain_chance", 0) <= 100


def test_the_skill_documents_every_condition_and_the_c_rule():
    skill = SKILL.read_text()
    for word in CONDITIONS:
        assert f"`{word}`" in skill
    assert "°C" in skill and "never invent" in skill
