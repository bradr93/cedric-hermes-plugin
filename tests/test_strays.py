"""Broken copies of the plugin an earlier install left beside it (#465), without Hermes."""
from __future__ import annotations

import json

from conftest import plugin_module

strays = plugin_module("strays")

OLD = "https://github.com/bradr93/cedric-bot-app.git#plugin"
NEW = "https://github.com/bradr93/cedric-hermes-plugin.git"
SHA = "64fe032218fbdba67895c177e48f40f81bb846f3"


def _record(plugins, **records):
    (plugins / ".install-metadata.json").write_text(json.dumps(
        {name: {"pinned": True, "revision": SHA, "source": source} for name, source in records.items()}))


def _folder(plugins, name, *, manifest=None, dirs=("dashboard", "skills", "tests")):
    folder = plugins / name
    for d in dirs:
        (folder / d).mkdir(parents=True)
    if manifest is not None:
        (folder / "plugin.yaml").write_text(f"name: {manifest}\nversion: 0.8.0\n")
    return folder


def test_brads_server_the_folder_with_only_subfolders_is_a_stray(tmp_path):
    """Hermes 1.0.3, 19 Dec 2026: ``plugins/plugin`` with only dashboard/, skills/ and tests/, and a
    pinned record from the app's old source; ``plugins/cedric`` still the old install."""
    _folder(tmp_path, "cedric", manifest="cedric")
    _folder(tmp_path, "plugin")
    _record(tmp_path, cedric="file:///tmp/cedric-063#plugin", plugin=OLD)
    found = strays.find(tmp_path)
    assert [s.as_dict() for s in found] == [
        {"name": "plugin", "folder": str(tmp_path / "plugin"), "reason": "no manifest", "source": OLD}]


def test_a_second_copy_that_says_cedric_is_a_stray(tmp_path):
    _folder(tmp_path, "cedric-hermes-plugin", manifest="cedric")
    _record(tmp_path, **{"cedric-hermes-plugin": NEW})
    assert [s.reason for s in strays.find(tmp_path)] == ["a second copy of cedric"]


def test_the_users_own_plugins_are_never_strays(tmp_path):
    """Their own plugin called ``plugin``, a hand copy of Cedric with no record from our source,
    another plugin from our old source with a manifest of its own, and the real ``cedric``."""
    _folder(tmp_path, "plugin")
    _folder(tmp_path, "cedric-dev", manifest="cedric")
    _folder(tmp_path, "notes", manifest="notes")
    _folder(tmp_path, "cedric", manifest="cedric")
    _record(tmp_path, plugin="https://github.com/someone/tools.git#plugin", notes=OLD, cedric=NEW)
    assert strays.find(tmp_path) == []


def test_this_copys_own_source_counts(tmp_path):
    """The e2e rig installs from a local git copy; its own record's source counts as Cedric's."""
    _folder(tmp_path, "plugin")
    _record(tmp_path, plugin="file:///tmp/rig/plugin-src")
    assert strays.find(tmp_path) == []
    assert [s.name for s in strays.find(tmp_path, "file:///tmp/rig/plugin-src")] == ["plugin"]


def test_no_record_or_a_broken_one_means_no_strays(tmp_path):
    _folder(tmp_path, "plugin")
    assert strays.find(tmp_path) == []
    (tmp_path / ".install-metadata.json").write_text("{not json")
    assert strays.find(tmp_path) == []
    (tmp_path / ".install-metadata.json").write_text("[]")
    assert strays.find(tmp_path) == []


def test_a_record_without_its_folder_or_a_link_is_skipped(tmp_path):
    (tmp_path / "target").mkdir()
    (tmp_path / "linked").symlink_to(tmp_path / "target")
    _record(tmp_path, gone=OLD, linked=OLD)
    assert strays.find(tmp_path) == []
