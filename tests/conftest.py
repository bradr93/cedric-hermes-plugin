"""Test setup.

Two kinds of test live here:

- ``test_store.py`` and ``test_cli.py`` need no Hermes.
- ``test_hermes.py`` loads the plugin through Hermes's own plugin manager into Hermes's own web
  app and drives the real sign-in routes. It needs a Hermes checkout on ``PYTHONPATH`` at the
  pinned tag (``plugin/HERMES_VERSION``); ``Tools/plugin-tests.sh`` sets that up. Without
  Hermes those tests are skipped, never faked.

Each test gets its own ``HERMES_HOME`` with the plugin installed the way
``hermes plugins install`` leaves it: ``<home>/plugins/cedric`` plus ``plugins.enabled``.
"""
from __future__ import annotations

import importlib
import shutil
import sys
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]

# The plugin is a package named after its folder when Hermes loads it; tests import it the same
# way through a parent folder on sys.path, so relative imports (``from .store import …``) work.
_PACKAGE_PARENT = PLUGIN_DIR.parent
if str(_PACKAGE_PARENT) not in sys.path:
    sys.path.insert(0, str(_PACKAGE_PARENT))


def plugin_module(name: str):
    """``plugin.store`` and friends, imported as the package Hermes would see."""
    return importlib.import_module(f"{PLUGIN_DIR.name}.{name}")


def hermes_available() -> bool:
    try:
        import hermes_cli.dashboard_auth  # noqa: F401
    except Exception:
        return False
    return True


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "plugins").mkdir(parents=True)
    shutil.copytree(PLUGIN_DIR, home / "plugins" / "cedric",
                    ignore=shutil.ignore_patterns("tests", "__pycache__", ".pytest_cache"))
    (home / "config.yaml").write_text("plugins:\n  enabled: [cedric]\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home
