"""Turning the plugin on for every bot (#209), inside real Hermes.

Hermes turns plugins on per profile. ``bots.turn_on`` copies this plugin into a bot through
Hermes's own install transaction and enable toggle, so these run them for real on a throwaway
root (``HERMES_HOME`` and ``HOME`` under tmp; nothing reaches ``~/.hermes``) and then ask Hermes,
not the files, whether that bot now serves the plugin's methods.
"""
from __future__ import annotations

import json
import shutil

import pytest

from conftest import PLUGIN_DIR, hermes_available, plugin_module

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")

REVISION = "0123456789abcdef0123456789abcdef01234567"
SOURCE = "https://github.com/bradr93/cedric-bot-app.git#plugin"


@pytest.fixture
def root(hermes_home, tmp_path, monkeypatch):
    """The root has the plugin as `hermes plugins install --ref` leaves it (tree, record, on);
    Scout is a fresh bot without it; Pip has it installed but off."""
    from hermes_cli.plugins import _reset_plugin_managers_for_tests
    from hermes_cli.profiles import create_profile

    monkeypatch.setenv("HOME", str(tmp_path / "u"))
    (tmp_path / "u").mkdir()
    (hermes_home / "plugins" / ".install-metadata.json").write_text(
        json.dumps({"cedric": {"pinned": True, "revision": REVISION, "source": SOURCE}}))
    create_profile("scout", no_alias=True)
    pip = create_profile("pip", no_alias=True)
    (pip / "plugins").mkdir(exist_ok=True)
    shutil.copytree(PLUGIN_DIR, pip / "plugins" / "cedric", ignore=shutil.ignore_patterns("tests", "__pycache__"))
    (pip / "config.yaml").write_text("plugins:\n  enabled: []\n")
    _reset_plugin_managers_for_tests()
    yield hermes_home
    _reset_plugin_managers_for_tests()


def _serves(home, method="made.list") -> bool:
    """Whether Hermes, scoped to ``home``, has the plugin's ``method`` (what the gateway looks up
    for a call that names that bot: ``plugin_rpc.plugin_rpc_handler``)."""
    from hermes_cli.plugin_rpc import plugin_rpc_handler
    from hermes_cli.plugins import _reset_plugin_managers_for_tests
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    _reset_plugin_managers_for_tests()
    token = set_hermes_home_override(str(home))
    try:
        return plugin_rpc_handler(f"plugin.cedric.{method}") is not None
    finally:
        reset_hermes_home_override(token)


def test_the_root_is_listed_once_even_with_a_profiles_default_folder(root):
    """Brad's server listed `default` twice: a `profiles/default` folder isn't a bot."""
    from hermes_cli.profiles import list_profile_names

    bots = plugin_module("bots")
    (root / "profiles" / "default").mkdir()
    (root / "profiles" / "default" / "config.yaml").write_text("model: x\n")
    names = [b.profile for b in bots.report(root)]
    assert names == list_profile_names() == ["default", "pip", "scout"]


def test_the_recorded_source_is_what_hermes_installs_from(root):
    """The fallback command pins the same source Hermes recorded, spelled so it resolves back."""
    from hermes_cli import plugins_cmd

    bots = plugin_module("bots")
    source = bots.read_source(root / "plugins")
    assert source == bots.Source(SOURCE, REVISION, True)
    git_url, subdir = plugins_cmd._resolve_git_url(source.identifier)
    assert plugins_cmd._canonical_source(git_url, subdir) == SOURCE
    assert source.install("scout") == f"hermes -p scout plugins install {SOURCE} --ref {REVISION} --force --enable"


def test_a_bot_without_it_gets_this_copy_and_serves_it(root):
    bots = plugin_module("bots")
    scout = root / "profiles" / "scout"
    assert not _serves(scout)
    outcome = bots.turn_on("scout", root=root, own=root / "plugins" / "cedric")
    assert outcome.result == "turned_on", outcome.reason
    assert outcome.version == bots._own_version(PLUGIN_DIR)
    # Laid out the way `plugins install` leaves it: the tree, this copy's record, and on.
    assert (scout / "plugins" / "cedric" / "plugin.yaml").is_file()
    record = json.loads((scout / "plugins" / ".install-metadata.json").read_text())["cedric"]
    assert record == {"pinned": True, "revision": REVISION, "source": SOURCE}
    assert not [p for p in (scout / "plugins").iterdir() if p.name.startswith(".install-") and p.is_dir()]
    assert bots.check("scout", scout).state == "on"
    assert _serves(scout) and _serves(scout, "status")
    # The root's own copy and config are untouched.
    assert (root / "config.yaml").read_text() == "plugins:\n  enabled: [cedric]\n"


def test_turning_it_on_twice_changes_nothing(root):
    bots = plugin_module("bots")
    own = root / "plugins" / "cedric"
    assert bots.turn_on("scout", root=root, own=own).result == "turned_on"
    config = (root / "profiles" / "scout" / "config.yaml").read_text()
    again = bots.turn_on("scout", root=root, own=own)
    assert again.result == "already"
    assert (root / "profiles" / "scout" / "config.yaml").read_text() == config
    assert bots.turn_on("default", root=root, own=own).result == "already"


def test_a_bot_with_it_off_is_only_turned_on(root):
    bots = plugin_module("bots")
    pip = root / "profiles" / "pip"
    marker = pip / "plugins" / "cedric" / "kept.txt"
    marker.write_text("the bot's own copy, left in place")
    outcome = bots.turn_on("pip", root=root, own=root / "plugins" / "cedric")
    assert outcome.result == "turned_on", outcome.reason
    assert marker.is_file()  # same version: enabled, never reinstalled
    assert _serves(pip)


def test_an_older_copy_is_replaced_with_this_one(root):
    bots = plugin_module("bots")
    pip = root / "profiles" / "pip"
    manifest = pip / "plugins" / "cedric" / "plugin.yaml"
    manifest.write_text(manifest.read_text().replace(f"version: {bots._own_version(PLUGIN_DIR)}", "version: 0.1.0"))
    (pip / "config.yaml").write_text("plugins:\n  enabled: [cedric]\n")
    assert bots.check("pip", pip).state == "old"
    outcome = bots.turn_on("pip", root=root, own=root / "plugins" / "cedric")
    assert outcome.result == "turned_on", outcome.reason
    assert outcome.version == bots._own_version(PLUGIN_DIR)


def test_a_bot_on_an_earlier_release_is_behind_and_gets_updated(root):
    """#235: Brad's bots stayed on 0.4.0 after the root moved to 0.4.1; enable-all skipped them."""
    bots = plugin_module("bots")
    own = root / "plugins" / "cedric"
    pip = root / "profiles" / "pip"
    manifest = pip / "plugins" / "cedric" / "plugin.yaml"
    manifest.write_text(manifest.read_text().replace(f"version: {bots._own_version(PLUGIN_DIR)}", "version: 0.4.0"))
    (pip / "config.yaml").write_text("plugins:\n  enabled: [cedric]\n")
    pip_row = next(b for b in bots.report(root, own=own) if b.profile == "pip")
    assert pip_row.state == "behind" and pip_row.needs_it
    assert pip_row.summary == f"on (0.4.0), update to {bots._own_version(PLUGIN_DIR)}"
    assert pip_row.as_dict()["state"] == "behind"  # the app's Made card offers the button
    outcome = bots.turn_on("pip", root=root, own=own)
    assert outcome.result == "turned_on", outcome.reason
    assert outcome.version == bots._own_version(PLUGIN_DIR)
    assert bots.turn_on("pip", root=root, own=own).result == "already"
    assert _serves(pip)


def test_a_newer_copy_is_left_alone(root):
    bots = plugin_module("bots")
    pip = root / "profiles" / "pip"
    manifest = pip / "plugins" / "cedric" / "plugin.yaml"
    manifest.write_text(manifest.read_text().replace(f"version: {bots._own_version(PLUGIN_DIR)}", "version: 9.0.0"))
    (pip / "config.yaml").write_text("plugins:\n  enabled: [cedric]\n")
    assert bots.check("pip", pip, bots._own_version(PLUGIN_DIR)).state == "on"
    assert bots.turn_on("pip", root=root, own=root / "plugins" / "cedric").result == "already"


def test_only_bots_hermes_lists_are_touched(root):
    bots = plugin_module("bots")
    own = root / "plugins" / "cedric"
    assert bots.turn_on("ghost", root=root, own=own).result == "failed"
    assert not (root / "profiles" / "ghost").exists()
    assert bots.turn_on("../etc", root=root, own=own).result == "failed"
    (root / "profiles" / "default").mkdir()
    assert bots.turn_on("default", root=root, own=own).result == "already"  # the root, never the folder
    assert not (root / "profiles" / "default" / "plugins").exists()


def test_without_an_install_record_it_says_how_to_reinstall(root):
    """Hermes won't publish a plugin without its install record (a hand-copied root)."""
    bots = plugin_module("bots")
    (root / "plugins" / ".install-metadata.json").unlink()
    assert bots.read_source(root / "plugins") == bots.Source("bradr93/cedric-bot-app/plugin")
    outcome = bots.turn_on("scout", root=root, own=root / "plugins" / "cedric")
    assert outcome.result == "failed" and "hermes -p default plugins install" in outcome.reason
    assert not (root / "profiles" / "scout" / "plugins" / "cedric").exists()
    # A same-version copy that's only off needs no publication, so it still works.
    assert bots.turn_on("pip", root=root, own=root / "plugins" / "cedric").result == "turned_on"


def test_every_bot_in_one_go(root):
    bots = plugin_module("bots")
    seen = []
    outcomes = bots.turn_on_all(root, own=root / "plugins" / "cedric", each=seen.append)
    assert {o.profile: o.result for o in outcomes} == {"pip": "turned_on", "scout": "turned_on"}
    assert seen == outcomes
    assert all(b.state == "on" for b in bots.report(root))
    assert bots.turn_on_all(root, own=root / "plugins" / "cedric") == []


def test_the_rpcs_name_bots_and_turn_one_on(root):
    """`plugin.cedric.bots.*` through the root's own plugin manager, as the gateway calls them."""
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins, get_plugin_manager

    _reset_plugin_managers_for_tests()
    discover_plugins(force=True)
    methods = get_plugin_manager()._plugin_rpc_methods
    listed = methods["plugin.cedric.bots.list"]({}, session_id=None)
    assert {b["profile"]: b["state"] for b in listed["bots"]} == {"default": "on", "pip": "off", "scout": "missing"}
    status = methods["plugin.cedric.status"]({}, session_id=None)
    assert "bots" in status["features"]
    with pytest.raises(ValueError):
        methods["plugin.cedric.bots.enable"]({}, session_id=None)
    result = methods["plugin.cedric.bots.enable"]({"bot": "scout"}, session_id=None)
    assert result["result"] == "turned_on", result
    assert _serves(root / "profiles" / "scout")


def test_enable_all_from_the_cli(root, tmp_path):
    from hermes_cli.plugins import _reset_plugin_managers_for_tests

    cli_mod, store_mod = plugin_module("cli"), plugin_module("store")
    bots = plugin_module("bots")
    _reset_plugin_managers_for_tests()
    cli = cli_mod.CedricCLI(store=lambda: store_mod.DeviceStore(tmp_path / "d"), config=dict, setting=lambda k: "",
                            version="0.4.1", problems=list, bots=lambda: bots.report(root),
                            turn_on=lambda p: bots.turn_on(p, root=root, own=root / "plugins" / "cedric"))
    lines: list[str] = []
    assert cli.enable_all(lines.append) == 0
    out = "\n".join(lines)
    assert "default  already on" in out and "pip      turned on" in out and "scout    turned on" in out
    assert out.endswith("hermes gateway restart")
    lines.clear()
    assert cli.enable_all(lines.append) == 0
    assert lines[-1] == "Every bot has it. Nothing to do."
