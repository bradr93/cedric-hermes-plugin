"""Bot-to-bot handoffs inside real Hermes (#48).

The plugin adds ``ui_meta: {hermes-bots: {}}`` to each bot's ``profile.yaml`` so Hermes offers
``message_agent`` without Hermes Desktop. These tests check it against Hermes's own readers and
writers: ``bots.roster_probe`` (the tool's gate), ``profiles.list`` (what the app reads) and
``profiles.configure`` (what Desktop and the app's face editor write through, with per-key
compare-and-swap). Desktop itself can't run here; its writes are ``profiles.configure`` calls,
the same ones ``apps/desktop/src/plugins/hermes-bots/data.ts`` sends.
"""
from __future__ import annotations

import pytest

from conftest import hermes_available, plugin_module

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")


@pytest.fixture
def install(hermes_home):
    """The launch profile plus two bots, Scout and Pip, none marked."""
    from bots.roster_probe import _reset_cache_for_tests

    for name in ("scout", "pip"):
        bot = hermes_home / "profiles" / name
        bot.mkdir(parents=True)
        (bot / "config.yaml").write_text("model: x\n")
    _reset_cache_for_tests()
    yield hermes_home
    _reset_cache_for_tests()


def _yaml(path):
    import hermes_yaml

    return hermes_yaml.safe_load(path.read_text())


def _srv():
    import tui_gateway.server as srv

    return srv


def _row(name):
    rows = _srv()._methods["profiles.list"]("list", {"include_sessions": False})["result"]["profiles"]
    return next(row for row in rows if row["name"] == name)


def _configure(name, ui_meta, expected=None):
    params = {"name": name, "ui_meta": ui_meta}
    if expected is not None:
        params["ui_meta_expected_revisions"] = expected
    return _srv()._methods["profiles.configure"]("configure", params)["result"]["applied"]


def test_without_the_marker_hermes_offers_no_handoffs(install):
    from bots.roster_probe import is_bot_mode_managed

    assert not is_bot_mode_managed(install)
    assert not plugin_module("handoffs").ready(install)


def test_every_bot_gets_the_marker_and_hermes_turns_handoffs_on(install):
    from bots.roster_probe import get_bot_mode_protocol_section, is_bot_mode_managed

    handoffs = plugin_module("handoffs")
    assert handoffs.mark_all(install) == {"default": "added", "pip": "added", "scout": "added"}
    for home in (install, install / "profiles" / "scout", install / "profiles" / "pip"):
        meta = _yaml(home / "profile.yaml")
        assert meta["ui_meta"] == {"hermes-bots": {}}
        assert meta["_ui_meta_revisions"] == {"hermes-bots": 1}
        assert is_bot_mode_managed(home)
    assert handoffs.ready(install)
    section = get_bot_mode_protocol_section(install / "profiles" / "scout")
    assert "message_agent" in section and "`@pip`" in section


def test_the_app_sees_the_marker_in_profiles_list(install):
    plugin_module("handoffs").mark_all(install)
    row = _row("scout")
    assert row["ui_meta"] == {"hermes-bots": {}}
    assert row["ui_meta_revisions"] == {"hermes-bots": 1}


def test_marking_twice_changes_nothing(install):
    handoffs = plugin_module("handoffs")
    handoffs.mark_all(install)
    path = install / "profiles" / "scout" / "profile.yaml"
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    assert set(handoffs.mark_all(install).values()) == {"present"}
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_desktop_metadata_and_other_keys_are_kept(install):
    path = install / "profiles" / "scout" / "profile.yaml"
    path.write_text(
        "description: finds things\n"
        "display_name: Scout\n"
        "ui_meta:\n"
        "  hermes-bots:\n    title: Scout\n    shape: cloud\n    color: blue\n"
        "  cedric:\n    face:\n      silhouette: round\n      color: amber\n"
        "_ui_meta_revisions:\n  hermes-bots: 4\n  cedric: 2\n")
    before = path.read_bytes()
    assert plugin_module("handoffs").mark(path.parent) == "present"
    assert path.read_bytes() == before


def test_a_bot_with_other_ui_meta_gets_the_marker_beside_it(install):
    path = install / "profiles" / "pip" / "profile.yaml"
    path.write_text("description: small helper\nui_meta:\n  cedric:\n    face: {silhouette: round}\n"
                    "_ui_meta_revisions:\n  cedric: 3\n")
    assert plugin_module("handoffs").mark(path.parent) == "added"
    meta = _yaml(path)
    assert meta["description"] == "small helper"
    assert meta["ui_meta"] == {"cedric": {"face": {"silhouette": "round"}}, "hermes-bots": {}}
    assert meta["_ui_meta_revisions"] == {"cedric": 3, "hermes-bots": 1}


@pytest.mark.parametrize("text", [
    "ui_meta:\n  hermes-bots: 7\n",       # a value that isn't a mapping: someone else's
    "ui_meta: hermes-bots\n",             # ui_meta isn't a mapping
    "- a\n- list\n",                      # the file isn't a mapping
    "ui_meta: {hermes-bots: [unclosed\n",  # doesn't parse
])
def test_a_profile_yaml_that_isn_t_ours_to_rewrite_is_left_alone(install, text):
    path = install / "profiles" / "pip" / "profile.yaml"
    path.write_text(text)
    assert plugin_module("handoffs").mark(path.parent) in ("skipped", "failed")
    assert path.read_text() == text


def test_a_parked_folder_is_not_a_bot(install):
    parked = install / "profiles" / "Backup.old"
    parked.mkdir()
    (parked / "config.yaml").write_text("model: x\n")
    plugin_module("handoffs").mark_all(install)
    assert not (parked / "profile.yaml").exists()


def test_a_named_bot_s_home_marks_the_whole_install(install):
    """The RPC runs in whichever bot's scope the request has."""
    outcomes = plugin_module("handoffs").mark_all(install / "profiles" / "pip")
    assert outcomes == {"default": "added", "pip": "added", "scout": "added"}


# MARK: with Desktop editing the same bots


def test_desktop_writing_first_is_kept(install):
    """Desktop names Scout before the plugin runs: the plugin leaves Desktop's dict alone."""
    applied = _configure("scout", {"hermes-bots": {"title": "Scout Prime", "shape": "cloud"}}, {"hermes-bots": 0})
    assert applied["ui_meta"] is True
    plugin_module("handoffs").mark_all(install)
    row = _row("scout")
    assert row["ui_meta"]["hermes-bots"] == {"title": "Scout Prime", "shape": "cloud"}
    assert row["ui_meta_revisions"]["hermes-bots"] == 1


def test_desktop_writing_after_reads_the_new_revision(install):
    """The plugin bumps the revision, so Desktop's next compare-and-swap uses the current one
    and its write lands whole."""
    plugin_module("handoffs").mark_all(install)
    revision = _row("scout")["ui_meta_revisions"]["hermes-bots"]
    applied = _configure("scout", {"hermes-bots": {"title": "Scout"}}, {"hermes-bots": revision})
    assert applied["ui_meta"] is True
    assert _row("scout")["ui_meta"]["hermes-bots"] == {"title": "Scout"}


def test_a_stale_desktop_write_conflicts_instead_of_clobbering(install):
    """Desktop read Scout before the marker (revision 0) and writes late: Hermes refuses it, so
    Desktop reads again rather than silently replacing what changed in between."""
    plugin_module("handoffs").mark_all(install)
    applied = _configure("scout", {"hermes-bots": {"title": "Scout"}}, {"hermes-bots": 0})
    assert applied["ui_meta"] is False
    assert applied["ui_meta_conflicts"] == {"hermes-bots": {"expected": 0, "actual": 1}}


def test_the_app_s_face_write_keeps_the_marker(install):
    """The app's face editor (#40) writes its own `cedric` key; the marker stays."""
    plugin_module("handoffs").mark_all(install)
    applied = _configure("scout", {"cedric": {"face": {"silhouette": "round"}}}, {"cedric": 0})
    assert applied["ui_meta"] is True
    assert _row("scout")["ui_meta"]["hermes-bots"] == {}


# MARK: the RPC


@pytest.fixture
def rpc(install):
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins, get_plugin_manager

    _reset_plugin_managers_for_tests()
    discover_plugins(force=True)

    def call(method, params=None):
        return get_plugin_manager()._plugin_rpc_methods[f"plugin.cedric.{method}"](params or {}, session_id=None)

    yield call
    _reset_plugin_managers_for_tests()


def test_status_marks_new_bots_and_says_handoffs_are_on(rpc, install):
    status = rpc("status")
    assert "handoffs" in status["features"]
    assert status["handoffs"] is True
    assert _yaml(install / "profiles" / "scout" / "profile.yaml")["ui_meta"] == {"hermes-bots": {}}
    later = install / "profiles" / "wren"
    later.mkdir()
    (later / "config.yaml").write_text("model: x\n")
    rpc("status")
    assert _yaml(later / "profile.yaml")["ui_meta"] == {"hermes-bots": {}}


def test_enable_reports_each_bot(rpc, install):
    (install / "profiles" / "pip" / "profile.yaml").write_text("ui_meta:\n  hermes-bots: 7\n")
    result = rpc("handoffs.enable")
    assert result == {"ready": True, "profiles": {"default": "added", "pip": "skipped", "scout": "added"}}
    assert rpc("handoffs.enable")["profiles"] == {"default": "present", "pip": "skipped", "scout": "present"}


@pytest.mark.parametrize("value", ["'off'", "false", "off"])
def test_handoffs_can_be_turned_off(rpc, install, value):
    # #457: `hermes config set plugins.entries.cedric.settings.handoffs off` saves YAML `false`;
    # a bare `off` is YAML false too. Each one turns handoffs off.
    (install / "config.yaml").write_text(
        f"plugins:\n  enabled: [cedric]\n  entries:\n    cedric:\n      settings:\n        handoffs: {value}\n")
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins

    _reset_plugin_managers_for_tests()
    discover_plugins(force=True)
    assert rpc("status")["handoffs"] is False
    assert rpc("handoffs.enable") == {"ready": False, "profiles": {}, "turned_off": True}
    assert not (install / "profiles" / "scout" / "profile.yaml").exists()


# MARK: review before sending (#240)


def _directive(tool, args):
    from hermes_cli.plugins import _get_pre_tool_call_directive_details

    return _get_pre_tool_call_directive_details(tool, args)


def test_hermes_asks_before_a_handoff_through_its_own_gate(rpc, install):
    """The hook's answer is one Hermes's dispatcher acts on: ``approve`` sends the call to the
    human-approval gate, with our description and one allowlist rule for every handoff."""
    (install / "profiles" / "scout" / "profile.yaml").write_text("display_name: Scout\n")
    details = _directive("message_agent", {"target": "scout", "message": "Is the share back?"})
    assert details.action == "approve"
    assert details.rule_key == "cedric:handoff"
    assert details.message == "Message for Scout (@scout):\n\nIs the share back?"


def test_the_description_names_bots_the_way_the_app_reads_it(rpc, install):
    handoffs = plugin_module("handoffs")
    (install / "profiles" / "scout" / "profile.yaml").write_text("display_name: Scout\n")
    described = handoffs.review_description(
        {"target": "Scout, pip", "message": "Check the share.", "constraints": "Two lines",
         "expecting": "Yes or no", "expects_reply": "false"}, install)
    assert described == ("Message for Scout (@scout), pip (@pip):\n\nCheck the share.\n\n"
                         "Constraints: Two lines\nReply needed: Yes or no\n\n(No reply needed.)")
    # The launch profile answers to @hermes; a name nobody holds shows as written.
    assert handoffs.review_description({"target": "@hermes", "message": "Hi"}, install).startswith(
        "Message for hermes (@default):")
    assert handoffs.review_description({"target": "peer/scribe", "message": "Hi"}, install).startswith(
        "Message for peer/scribe:")


def test_withdrawing_a_request_and_other_tools_are_never_asked(rpc, install):
    assert _directive("message_agent", {"target": "scout", "cancel": "abc"}).action is None
    assert _directive("message_agent", {"target": "scout", "message": "  "}).action is None
    assert _directive("terminal", {"command": "ls"}).action is None


def test_review_can_be_turned_off(rpc, install):
    (install / "config.yaml").write_text(
        "plugins:\n  enabled: [cedric]\n  entries:\n    cedric:\n      settings:\n        handoff_review: 'off'\n")
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins

    _reset_plugin_managers_for_tests()
    discover_plugins(force=True)
    assert _directive("message_agent", {"target": "scout", "message": "Hi"}).action is None
    assert rpc("status")["handoff_review"] is False
