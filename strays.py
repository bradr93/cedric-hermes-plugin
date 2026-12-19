"""Broken copies of this plugin that an earlier install left beside it (#465).

Until 0.8.2 the app installed the plugin from the app's own repo as a subfolder
(``https://github.com/bradr93/cedric-bot-app.git#plugin``). Hermes names a new plugin folder after
its manifest's ``name``, and only falls back to the subfolder's name when the cloned folder has no
manifest. On Brad's server (Hermes 1.0.3, 19 Dec 2026) one such install came out without the
plugin's top-level files, so Hermes published it as ``plugins/plugin`` (only ``dashboard/``,
``skills/`` and ``tests/``) with a pinned install record, and left ``plugins/cedric`` as it was.

A stray is a folder in this home's ``plugins/`` that

- has an install record (``plugins/.install-metadata.json``) under a name other than ``cedric``,
- whose ``source`` is one this plugin is published from (``CEDRIC_SOURCES``, or this copy's own
  recorded source), and
- holds either no manifest at all, or a manifest that says ``name: cedric``.

Anything else is the user's own and is never reported: a plugin of theirs that happens to be called
``plugin``, or a copy of Cedric they put there by hand (no install record from our source). The app
removes each stray through Hermes's own ``DELETE /api/dashboard/agent-plugins/<name>``; this module
only reads.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

PLUGIN_ID = "cedric"
METADATA = ".install-metadata.json"
#: Where Cedric's plugin has been published from, as Hermes records a source
#: (``plugins_cmd_git._canonical_source``: scheme, host, path, then ``#subdir``).
CEDRIC_SOURCES = frozenset({
    "https://github.com/bradr93/cedric-bot-app.git#plugin",
    "https://github.com/bradr93/cedric-hermes-plugin.git",
})
_NAME_RE = re.compile(r"^name:\s*['\"]?([^'\"#\s]+)", re.M)


@dataclass(frozen=True)
class Stray:
    name: str
    folder: str
    #: "no manifest" or "a second copy of cedric"
    reason: str
    source: str

    def as_dict(self) -> dict:
        return {"name": self.name, "folder": self.folder, "reason": self.reason, "source": self.source}


def _manifest_name(folder: Path) -> Optional[str]:
    for file in ("plugin.yaml", "plugin.yml"):
        path = folder / file
        if path.is_file():
            try:
                match = _NAME_RE.search(path.read_text(encoding="utf-8-sig"))
            except OSError:
                return ""
            return match.group(1) if match else ""
    return None


def find(plugins_dir: Path, own_source: Optional[str] = None) -> list[Stray]:
    """The strays in *plugins_dir* (see the module docstring), sorted by name. Never raises on a
    missing or unreadable record: no record, no strays."""
    try:
        records = json.loads((plugins_dir / METADATA).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    if not isinstance(records, dict):
        return []
    sources = set(CEDRIC_SOURCES)
    if own_source:
        sources.add(own_source.strip())
    found = []
    for name, record in sorted(records.items()):
        if name == PLUGIN_ID or not isinstance(record, dict) or "/" in name or name.startswith("."):
            continue
        source = record.get("source")
        if not isinstance(source, str) or source.strip() not in sources:
            continue
        folder = plugins_dir / name
        if folder.is_symlink() or not folder.is_dir():
            continue
        manifest = _manifest_name(folder)
        if manifest is None and not (folder / "plugin.json").exists() and not (folder / "__init__.py").exists():
            found.append(Stray(name, str(folder), "no manifest", source.strip()))
        elif manifest == PLUGIN_ID:
            found.append(Stray(name, str(folder), "a second copy of cedric", source.strip()))
    return found
