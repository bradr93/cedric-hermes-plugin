"""Hermes internals the plugin still uses, and the ones it rebuilt (#238).

Hermes 1.0 publishes what a plugin may import (``hermes_cli/data/plugin_api.json``) and
``hermes plugins validate`` warns about anything else. The plugin now imports only public names,
except four with no public stand-in. These tests:

- pin that list, so a new private import (or a fixed one) shows up here first;
- fail loudly when one of the four moves, by using it the way the plugin does, not just by
  importing it;
- check each rebuilt helper still agrees with the Hermes internal it replaced.

Tests may import private names: ``hermes plugins validate`` skips ``tests/``.
"""
from __future__ import annotations

import inspect
import os
import socket
import stat
import threading

import pytest

from conftest import PLUGIN_DIR, hermes_available, plugin_module

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")

#: The private imports left, and why. Upstream asks for each are in the PR for #238.
UNAVOIDABLE = {
    # The lock Hermes's profiles.configure holds while it rewrites ui_meta (handoffs._lock).
    "tui_gateway.server._profile_ui_meta_lock",
    # Rebuilds a bot's cached roster section after the marker lands (handoffs._refresh_prompts).
    "bots.roster_probe.get_bot_mode_protocol_section",
    # Installs this copy into another bot (bots._publish): what `hermes plugins install` ends in.
    "hermes_cli.plugins_transaction.publish_plugin",
    # Turns it on there (bots._enable): what plugins.manage and the dashboard switch call.
    "hermes_cli.plugins_cmd.dashboard_set_agent_plugin_enabled",
    # Adds Hermes's bundled himalaya skill to a chosen bot that lacks it (mail.ensure_skill, #458):
    # what `hermes skills install himalaya` runs (hermes_cli.skills_hub._install_bundled).
    "tools.skills_sync_bundled_ops.ensure_bundled_skill",
    # Skips one run of a repeating reminder ticked in Apple Reminders (reminders.skip_occurrence,
    # #404): cron.plugin_api only creates jobs, and cron.manage can't move next_run_at. Uses
    # use_cron_store, get_job, update_job, remove_job and compute_next_run; test_reminders.py
    # runs them for real on both pins.
    "cron.jobs",
}


def test_only_the_listed_private_imports_are_left():
    from hermes_cli.plugin_validate_private_imports import private_import_findings

    targets = {finding.split(" ", 1)[1] for finding in private_import_findings(PLUGIN_DIR)}
    assert targets == UNAVOIDABLE


def test_hermes_installs_it_without_asking():
    """Hermes scans a plugin before it installs or updates it, and stops to ask on a caution (0.12.0
    did, over an invisible character in reactions.py)."""
    from hermes_cli.plugins_install_scan import format_scan_report, scan_plugin, should_allow_plugin_install

    result = scan_plugin(PLUGIN_DIR)
    assert should_allow_plugin_install(result)[0] is True, format_scan_report(result)


# MARK: The four that stay

@pytest.fixture
def install(hermes_home):
    from bots.roster_probe import _reset_cache_for_tests

    for name in ("scout", "pip"):
        bot = hermes_home / "profiles" / name
        bot.mkdir(parents=True)
        (bot / "config.yaml").write_text("model: x\n")
    _reset_cache_for_tests()
    yield hermes_home
    _reset_cache_for_tests()


def test_the_marker_write_shares_hermess_profile_lock(install):
    """While the plugin holds its lock, Hermes's own profiles.configure must wait."""
    import tui_gateway.server as srv

    handoffs = plugin_module("handoffs")
    lock = handoffs._lock()
    assert lock is srv._profile_ui_meta_lock, "Hermes renamed or moved its ui_meta lock"
    done = threading.Event()

    def configure():
        srv._methods["profiles.configure"]("configure", {"name": "scout", "ui_meta": {"x": 1}})
        done.set()

    with lock:
        worker = threading.Thread(target=configure, daemon=True)
        worker.start()
        assert not done.wait(0.5), "profiles.configure no longer takes the lock the plugin holds"
    assert done.wait(10)
    worker.join()


def test_a_new_marker_reaches_a_roster_hermes_already_cached(install):
    """Hermes caches the roster text per bot. After mark_all, a plain (cached) read shows it."""
    from bots.roster_probe import get_bot_mode_protocol_section

    scout = install / "profiles" / "scout"
    assert get_bot_mode_protocol_section(scout) == ""  # cached while nobody is marked
    plugin_module("handoffs").mark_all(install)
    section = get_bot_mode_protocol_section(scout)
    assert "message_agent" in section and "`@pip`" in section


def test_the_installer_calls_keep_their_shape():
    """``bots.turn_on`` calls these two; the end-to-end tests are in ``test_bots_hermes.py``."""
    from hermes_cli.plugins_cmd import dashboard_set_agent_plugin_enabled
    from hermes_cli.plugins_transaction import publish_plugin

    params = list(inspect.signature(publish_plugin).parameters)
    assert params[:4] == ["staged", "target", "old_metadata", "new_metadata"]
    enable = inspect.signature(dashboard_set_agent_plugin_enabled).parameters
    assert list(enable)[0] == "name" and enable["enabled"].kind is inspect.Parameter.KEYWORD_ONLY


# MARK: Rebuilt from public pieces: still the same as Hermes's

def test_the_copy_leaves_out_what_hermess_clone_leaves_out(tmp_path):
    from hermes_cli.profiles import _non_exportable_entries

    (tmp_path / "plain.py").write_text("x")
    (tmp_path / "folder").mkdir()
    (tmp_path / "__pycache__").mkdir()
    for name in ("a.pyc", "b.pyo", "c.tmp", "d.sock"):
        (tmp_path / name).write_text("x")
    (tmp_path / "link").symlink_to(tmp_path / "plain.py")
    os.mkfifo(tmp_path / "pipe")
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(str(tmp_path / "live"))  # a socket without a .sock name
    except OSError:  # path too long for AF_UNIX on this host: the FIFO still covers special files
        pass
    finally:
        server.close()
    names = sorted(os.listdir(tmp_path)) + ["vanished"]
    ours = plugin_module("bots")._ignore(str(tmp_path), names)
    assert ours == set(_non_exportable_entries(str(tmp_path), names))
    assert {"pipe", "vanished", "__pycache__", "d.sock"} <= ours
    assert not ours & {"plain.py", "folder", "link"}


@pytest.mark.parametrize("existing_mode", [None, 0o640, 0o600])
def test_the_marker_write_matches_hermess_atomic_yaml_write(tmp_path, existing_mode):
    from utils import atomic_yaml_write

    data = {"name": "Scout", "ui_meta": {"hermes-bots": {}, "cedric": {"face": "ü"}}, "_ui_meta_revisions": {"x": 1}}
    ours, theirs = tmp_path / "ours" / "profile.yaml", tmp_path / "theirs" / "profile.yaml"
    for path in (ours, theirs):
        path.parent.mkdir()
        if existing_mode is not None:
            path.write_text("old: 1\n")
            path.chmod(existing_mode)
    plugin_module("handoffs")._write(ours, data)
    atomic_yaml_write(theirs, data, sort_keys=False)
    assert ours.read_bytes() == theirs.read_bytes()
    assert stat.S_IMODE(ours.stat().st_mode) == stat.S_IMODE(theirs.stat().st_mode)
    assert not [p for p in ours.parent.iterdir() if p.name != "profile.yaml"], "temp file left behind"


def test_the_marker_write_never_brings_back_a_deleted_profile(tmp_path):
    with pytest.raises(OSError):
        plugin_module("handoffs")._write(tmp_path / "gone" / "profile.yaml", {"a": 1})
    assert not (tmp_path / "gone").exists()


PROFILE_YAML = {
    "none": None,
    "empty": "",
    "marker": "ui_meta:\n  hermes-bots: {}\n",
    "marker with Desktop's fields": "ui_meta:\n  hermes-bots:\n    title: Scout\n    shape: orb:3\n",
    "marker with a BOM": "﻿ui_meta:\n  hermes-bots: {}\n",
    "marker not a mapping": "ui_meta:\n  hermes-bots: yes\n",
    "ui_meta not a mapping": "ui_meta: [hermes-bots]\n",
    "only mentioned": "description: uses hermes-bots\n",
    "broken YAML": "ui_meta: {hermes-bots: {\n",
    "not a mapping": "- hermes-bots\n",
}


@pytest.mark.parametrize("where", ["default", "scout"])
@pytest.mark.parametrize("case", list(PROFILE_YAML))
def test_ready_agrees_with_hermess_bot_mode_gate(install, case, where):
    from bots.roster_probe import is_bot_mode_managed

    home = install if where == "default" else install / "profiles" / where
    text = PROFILE_YAML[case]
    if text is not None:
        (home / "profile.yaml").write_text(text, encoding="utf-8")
    handoffs = plugin_module("handoffs")
    for asked_from in (install, install / "profiles" / "pip"):
        assert handoffs.ready(asked_from) == is_bot_mode_managed(asked_from), (case, where, asked_from)


def test_ready_ignores_a_folder_hermes_doesnt_count_as_a_bot(install):
    from bots.roster_probe import is_bot_mode_managed

    backup = install / "profiles" / "Scout.bak"  # not a profile id
    backup.mkdir()
    (backup / "config.yaml").write_text("model: x\n")
    (backup / "profile.yaml").write_text("ui_meta:\n  hermes-bots: {}\n")
    assert not is_bot_mode_managed(install)
    assert not plugin_module("handoffs").ready(install)


# MARK: The handoff card's names (#240), rebuilt from public pieces

NAMED = {
    "scout": "ui_meta:\n  hermes-bots:\n    title: Scout\n",
    "pip": "display_name: Dr. Pip\n",
    "ledger": "display_name: Ledger\nui_meta:\n  hermes-bots:\n    title: The Ledger\n",
    "twin": "display_name: Scout\n",  # shares a friendly name with scout: ambiguous
    "hermes": "display_name: Hermes\n",  # a real profile holding @hermes
}


@pytest.mark.parametrize("with_hermes_profile", [False, True])
def test_handoff_names_agree_with_hermess_message_agent(install, with_hermes_profile):
    from bots.dm_delivery import _resolve_local_name
    from bots.roster_probe import _display_name, _roster

    for name, text in NAMED.items():
        if name == "hermes" and not with_hermes_profile:
            continue
        bot = install / "profiles" / name
        bot.mkdir(parents=True, exist_ok=True)
        (bot / "config.yaml").write_text("model: x\n")
        (bot / "profile.yaml").write_text(text, encoding="utf-8")
    (install / "profile.yaml").write_text("display_name: Maia\n")
    (install / "profiles" / "Scout.bak").mkdir()  # not a profile id: never a bot

    handoffs = plugin_module("handoffs")
    ours = handoffs.roster(install)
    theirs = _roster(install)
    assert [n for n, _ in ours] == [n for n, _ in theirs]
    names = [n for n, _ in theirs]
    for name, home in theirs:
        assert handoffs.display_name(name, home, names) == _display_name(name, home, names), name
    for target in ("scout", "SCOUT", "@scout", "Scout", "the-ledger", "theledger", "Ledger", "ledger",
                   "Dr. Pip", "dr-pip", "drpip", "pip", "hermes", "default", "Maia", "maia", "twin",
                   "nobody", "", "Scout.bak", "all", "everyone"):
        want = target.lstrip("@")
        assert handoffs.resolve_local_name(want, ours) == _resolve_local_name(want, names, install), target
