"""The Made log inside real Hermes (#123): Hermes's own hook call sites fire the plugin's hooks,
each bot's turns land in that bot's log, and `plugin.cedric.made.*` reads it back.

Bots are Hermes profiles. Hermes loads plugins per profile (each home's `plugins/` and
`config.yaml`), and a routed turn runs with that profile's home bound, so a bot logs only when the
plugin is installed and on in its own profile. Called directly, `made.list` says so with
`recording`; through the gateway, a bot without the plugin can't answer at all (#203, below).
"""
from __future__ import annotations

import json
import shutil

import pytest

from conftest import PLUGIN_DIR, hermes_available

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")


def _install(home, *, enabled=True):
    (home / "plugins").mkdir(parents=True, exist_ok=True)
    shutil.copytree(PLUGIN_DIR, home / "plugins" / "cedric",
                    ignore=shutil.ignore_patterns("tests", "__pycache__", ".pytest_cache"))
    (home / "config.yaml").write_text("plugins:\n  enabled: [cedric]\n" if enabled else "plugins:\n  enabled: []\n")


@pytest.fixture
def hermes(hermes_home):
    """Hermes with the plugin in the launch profile, plus two bots: Scout has the plugin, Pip
    doesn't. Yields a helper that runs code as one bot's turn would (its home bound)."""
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins, get_plugin_manager
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    scout = hermes_home / "profiles" / "scout"
    pip = hermes_home / "profiles" / "pip"
    _install(scout)
    pip.mkdir(parents=True)
    (pip / "config.yaml").write_text("model: x\n")
    _reset_plugin_managers_for_tests()
    discover_plugins(force=True)

    class Bots:
        home = hermes_home
        homes = {"default": hermes_home, "scout": scout, "pip": pip}

        @staticmethod
        def turn(profile, fn):
            token = set_hermes_home_override(Bots.homes[profile])
            try:
                discover_plugins()
                return fn()
            finally:
                reset_hermes_home_override(token)

        @staticmethod
        def rpc(method, params):
            return get_plugin_manager()._plugin_rpc_methods[f"plugin.cedric.{method}"](params, session_id=None)

    yield Bots
    _reset_plugin_managers_for_tests()


def _write_file(path, session_id="s1"):
    """Hermes's own post_tool_call call site, as it runs after a write_file."""
    from tools.calls import _emit_post_tool_call_hook

    result = json.dumps({"bytes_written": 5, "resolved_path": str(path), "files_modified": [str(path)]})
    _emit_post_tool_call_hook(function_name="write_file", function_args={"path": str(path), "content": "hello"},
                              result=result, session_id=session_id, turn_id="t1")


def test_the_hooks_are_registered(hermes):
    from hermes_cli.lifecycle import has_hook

    assert has_hook("post_tool_call") and has_hook("post_llm_call")


def test_a_write_in_the_launch_profile_is_listed(hermes, tmp_path):
    target = tmp_path / "Leeds trip plan.pdf"
    target.write_text("hello")
    _write_file(target)
    listed = hermes.rpc("made.list", {})
    assert listed["recording"] is True and listed["cursor"] is None
    (item,) = listed["items"]
    assert item["name"] == "Leeds trip plan.pdf" and item["kind"] == "pdf"
    assert item["path"] == str(target) and item["size"] == 5 and item["session_id"] == "s1"
    assert hermes.rpc("made.list", {"profile": "default"})["items"] == listed["items"]


def test_a_failed_write_is_not_listed(hermes, tmp_path):
    from tools.calls import _emit_post_tool_call_hook

    _emit_post_tool_call_hook(function_name="write_file", function_args={"path": str(tmp_path / "x.md")},
                              result=json.dumps({"error": "refused"}), session_id="s1")
    assert hermes.rpc("made.list", {})["items"] == []


def test_files_under_hermes_own_folders_are_left_out(hermes):
    skill = hermes.home / "skills" / "trains" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("x")
    _write_file(skill)
    assert hermes.rpc("made.list", {})["items"] == []


def test_a_bots_turn_lands_in_its_own_list(hermes, tmp_path):
    target = tmp_path / "Packing list.md"
    target.write_text("socks")
    hermes.turn("scout", lambda: _write_file(target, "s-scout"))
    scout = hermes.rpc("made.list", {"profile": "scout"})
    assert [i["name"] for i in scout["items"]] == ["Packing list.md"] and scout["recording"] is True
    assert (hermes.homes["scout"] / "plugin-data" / "cedric" / "made.db").exists()
    assert hermes.rpc("made.list", {})["items"] == []


def test_a_bot_without_the_plugin_logs_nothing(hermes, tmp_path):
    """Plugins load per profile: Pip's turns never reach the hook."""
    target = tmp_path / "pip.md"
    target.write_text("x")
    hermes.turn("pip", lambda: _write_file(target, "s-pip"))
    pip = hermes.rpc("made.list", {"profile": "pip"})
    assert pip == {"items": [], "cursor": None, "recording": False}
    assert not (hermes.homes["pip"] / "plugin-data").exists()
    assert hermes.rpc("made.list", {})["items"] == []


def test_links_and_media_in_a_reply_are_listed(hermes, tmp_path):
    from hermes_cli.lifecycle import invoke_hook

    sent = tmp_path / "Malham walk map.png"
    sent.write_bytes(b"\x89PNG")
    invoke_hook("post_llm_call", session_id="s2", user_message="hotels?", model="m", platform="cli",
                assistant_response=f"[Hotels near Leeds station](https://www.booking.com/leeds)\nMEDIA:{sent}",
                conversation_history=[])
    items = hermes.rpc("made.list", {})["items"]
    assert sorted((i["kind"], i["name"]) for i in items) == [
        ("image", "Malham walk map.png"), ("link", "Hotels near Leeds station")]
    link = next(i for i in items if i["kind"] == "link")
    assert link["url"] == "https://www.booking.com/leeds" and link["path"] is None


def test_the_chat_title_comes_from_the_bots_sessions(hermes, tmp_path):
    from persistence_assembly import open_persistence, profile_scope

    store = open_persistence(profile_scope(home=hermes.homes["scout"]))
    try:
        store.sessions.create_exclusive("s-leeds", source="cli", title="Leeds on Friday")
    finally:
        store.close()
    target = tmp_path / "plan.pdf"
    target.write_text("x")
    hermes.turn("scout", lambda: _write_file(target, "s-leeds"))
    (item,) = hermes.rpc("made.list", {"profile": "scout"})["items"]
    assert item["chat"] == "Leeds on Friday"


def test_paging_and_remove(hermes, tmp_path):
    for n in range(3):
        target = tmp_path / f"f{n}.txt"
        target.write_text("x")
        _write_file(target)
    first = hermes.rpc("made.list", {"limit": 2})
    assert len(first["items"]) == 2 and first["cursor"]
    rest = hermes.rpc("made.list", {"limit": 2, "cursor": first["cursor"]})
    assert len(rest["items"]) == 1 and rest["cursor"] is None
    gone = first["items"][0]["id"]
    assert hermes.rpc("made.remove", {"id": gone}) == {"removed": True}
    assert hermes.rpc("made.remove", {"id": gone}) == {"removed": False}
    assert gone not in [i["id"] for i in hermes.rpc("made.list", {})["items"]]


@pytest.mark.parametrize("params", [{"profile": "../etc"}, {"profile": "nobody"}, {"profile": 3}])
def test_a_bad_profile_is_refused(hermes, params):
    with pytest.raises(ValueError):
        hermes.rpc("made.list", params)


def test_remove_needs_an_id(hermes):
    with pytest.raises(ValueError):
        hermes.rpc("made.remove", {})
    with pytest.raises(ValueError):
        hermes.rpc("made.remove", {"id": "1"})


# MARK: a call that names a bot is answered by that bot's own plugins (#203)
#
# The app calls ``plugin.cedric.made.list`` with ``{"profile": <bot>}``. On a multiplexed
# gateway the socket routes any request with ``params.profile`` to that profile's own connection
# (``gateway/session_controls.py``: ``_sibling_for``, then ``routed.dispatch``), which looks the
# method up with ``plugin_rpc_handler`` in that profile's scope and answers -32601 when it isn't
# there. So the launch profile's handler (what the tests above call) never sees another bot's
# request: a bot whose own profile lacks the plugin answers exactly like a server without it.

_OLD_PLUGIN = '''
def register(ctx):
    ctx.register_rpc("status", lambda params, *, session_id=None, **kw: {"version": "0.1.0"})
'''


def _handler(hermes, profile, method):
    """What the gateway serves for ``method`` once a request names ``profile``."""
    from hermes_cli.plugin_rpc import plugin_rpc_handler

    return hermes.turn(profile, lambda: plugin_rpc_handler(f"plugin.cedric.{method}"))


def test_a_bot_without_the_plugin_has_no_made_list_to_answer(hermes):
    """The Home Assistant bug: Pip's profile has no cedric, so `made.list` for Pip is -32601."""
    assert _handler(hermes, "default", "made.list") is not None
    assert _handler(hermes, "scout", "made.list") is not None
    assert _handler(hermes, "pip", "made.list") is None
    assert _handler(hermes, "pip", "status") is None


def test_a_bot_with_the_plugin_turned_off_has_none_either(hermes):
    from hermes_cli.plugins import _reset_plugin_managers_for_tests

    off = hermes.home / "profiles" / "home-assistant"
    _install(off, enabled=False)
    hermes.homes["home-assistant"] = off
    _reset_plugin_managers_for_tests()
    assert _handler(hermes, "home-assistant", "made.list") is None
    assert _handler(hermes, "default", "made.list") is not None


def test_a_bot_with_an_old_copy_answers_status_but_not_made_list(hermes):
    """`plugins update` runs per profile too: a bot can keep 0.1.0 after the server moves on.
    The app tells the two apart by asking that bot for `status`."""
    from hermes_cli.plugins import _reset_plugin_managers_for_tests

    old = hermes.home / "profiles" / "ledger"
    (old / "plugins" / "cedric").mkdir(parents=True)
    (old / "plugins" / "cedric" / "plugin.yaml").write_text("name: cedric\nversion: 0.1.0\n")
    (old / "plugins" / "cedric" / "__init__.py").write_text(_OLD_PLUGIN)
    (old / "config.yaml").write_text("plugins:\n  enabled: [cedric]\n")
    hermes.homes["ledger"] = old
    _reset_plugin_managers_for_tests()
    assert _handler(hermes, "ledger", "made.list") is None
    status = _handler(hermes, "ledger", "status")
    assert status is not None and status({}, session_id=None) == {"version": "0.1.0"}


def test_status_names_each_bot_and_its_fix(hermes):
    """`hermes cedric status` checks every profile the way Hermes loads plugins."""
    from conftest import plugin_module

    bots = plugin_module("bots")
    off = hermes.home / "profiles" / "home-assistant"
    _install(off, enabled=False)
    found = {b.profile: b for b in bots.report(hermes.home)}
    assert found["default"].state == "on" and found["scout"].state == "on"
    assert found["pip"].state == "missing" and found["pip"].needs_it
    assert found["home-assistant"].state == "off" and found["home-assistant"].needs_it
    assert not found["scout"].needs_it
