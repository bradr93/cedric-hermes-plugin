"""Which bots load this plugin (#203), and turning it on for the rest (#209).

Hermes loads plugins per profile: each bot's home has its own ``plugins/`` folder and its own
``plugins.enabled`` in ``config.yaml``. The gateway answers a ``plugin.*`` call that names a
``profile`` with that profile's plugins (``gateway/session_controls.py`` routes the request to
the profile's own connection), so a bot without the plugin answers ``made.list`` with -32601,
exactly like a server without it. Installing the plugin once covers only the profile it ran in.

Turning it on for another bot (``turn_on``) does what ``hermes plugins install`` + ``enable`` do
there, with this copy as the source, all through Hermes's own code (checked against v0.23.6):

1. Copy this plugin's folder into a staging folder in the bot's ``plugins/`` (``.install-*``,
   which Hermes's discovery skips), leaving out what Hermes's own profile clone leaves out
   (bytecode, sockets and other special files: ``_ignore``, the rule of
   ``profiles._non_exportable_entries``, rebuilt here because it isn't in the plugin API).
2. Publish it with ``plugins_transaction.publish_plugin``: the transaction ``plugins install``
   ends in. It swaps the folder in and writes the bot's ``plugins/.install-metadata.json`` with
   this copy's own record (source, exact commit, pinned), so ``hermes plugins update`` and a
   later ``install --ref`` treat it as the same install. Hermes refuses a publication without a
   record, so a hand-copied plugin (no record) can't spread itself; it says how to reinstall.
3. Enable it with ``plugins_cmd.dashboard_set_agent_plugin_enabled``: what the dashboard's and
   the gateway's ``plugins.manage`` toggle call. It writes ``plugins.enabled`` through Hermes's
   selection lock and admission transaction (atomic, compare-and-swap on ``config.yaml``).

Each step runs with the bot's home bound (``set_hermes_home_override``) in a fresh thread, so
the gateway's own scope is never moved (``usage.py`` does the same). The source is always this
copy: nothing here takes a source, a URL or a path from a caller, only a bot's name, which must
be one Hermes lists.

Nothing here imports Hermes at module load, so the CLI tests can run without it.

Steps 2 and 3 import Hermes internals that 1.0's published plugin API doesn't cover (#238): no
public call installs or enables a plugin in another profile. They stay, each pinned by
``tests/test_private_imports.py``. If one disappears, ``turn_on`` fails with a reason and the
app and ``enable-all`` offer the install command (``install_line``) instead.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

PLUGIN_ID = "cedric"
#: The first version with the Made log (``made.list``).
MADE_SINCE = (0, 2, 0)
#: Where Hermes keeps each profile's install records (``plugins_cmd_git._install_metadata_path``).
METADATA = ".install-metadata.json"
#: This copy's folder: the one every bot gets.
OWN_DIR = Path(__file__).resolve().parent
#: Hermes's profile id shape (``hermes_constants.PROFILE_ID_RE``).
_PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
#: Hermes's ``--ref`` takes only a full commit (``plugins_cmd_git._EXACT_COMMIT_RE``).
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
#: Where an install with no record of its own came from (the default branch).
DEFAULT_SOURCE = "bradr93/cedric-bot-app/plugin"


@dataclass(frozen=True)
class Source:
    """Where this copy was installed from, as Hermes recorded it at install."""
    identifier: str
    #: The exact commit Hermes checked out (40 hex), or None when there's no record.
    revision: Optional[str] = None
    pinned: bool = False

    def install(self, profile: str) -> str:
        ref = f" --ref {self.revision}" if self.revision else ""
        return f"hermes -p {profile} plugins install {self.identifier}{ref} --force --enable"


def read_source(plugins_dir: Path = OWN_DIR.parent) -> Source:
    """This copy's install record (``<plugins>/.install-metadata.json``), else the default branch."""
    try:
        record = json.loads((plugins_dir / METADATA).read_text(encoding="utf-8-sig")).get(PLUGIN_ID)
    except (OSError, ValueError, AttributeError):
        record = None
    if not isinstance(record, dict) or not isinstance(record.get("source"), str) or not record["source"].strip():
        return Source(DEFAULT_SOURCE)
    revision = str(record.get("revision") or "").lower()
    return Source(record["source"].strip(), revision if _COMMIT_RE.match(revision) else None,
                  record.get("pinned") is True)


def own_record(plugins_dir: Path = OWN_DIR.parent) -> Optional[dict]:
    try:
        record = json.loads((plugins_dir / METADATA).read_text(encoding="utf-8-sig")).get(PLUGIN_ID)
    except (OSError, ValueError, AttributeError):
        return None
    return dict(record) if isinstance(record, dict) else None


@dataclass(frozen=True)
class Bot:
    profile: str
    #: ``on``, ``behind`` (on, older than this copy: #235), ``off`` (installed, not enabled),
    #: ``old`` (on, older than the Made log) or ``missing``.
    state: str
    version: Optional[str] = None
    #: This copy's version, when it's newer than the bot's (``behind``).
    latest: Optional[str] = None

    @property
    def needs_it(self) -> bool:
        return self.state != "on"

    @property
    def summary(self) -> str:
        return {
            "on": f"on ({self.version or '?'})",
            "behind": f"on ({self.version or '?'}), update to {self.latest or '?'}",
            "off": "installed but off",
            "old": f"on, but {self.version or '?'} has no Made list",
            "missing": "not installed",
        }[self.state]

    def as_dict(self) -> dict:
        return {"profile": self.profile, "state": self.state, "version": self.version}


def loop_command(bots: list[str], source: Source) -> str:
    """One line that installs this copy's source into every bot in ``bots`` with Hermes's own
    installer, then restarts: the fallback when ``enable-all`` can't do it."""
    if not bots:
        return ""
    one = source.install('"$b"')
    return f"for b in {' '.join(bots)}; do {one}; done && hermes gateway restart"


def _yaml(path: Path) -> dict:
    try:
        from hermes_yaml import safe_load  # Hermes ships its own YAML module, not PyYAML
    except ImportError:  # pragma: no cover - only outside Hermes
        from yaml import safe_load
    try:
        return safe_load(path.read_text()) or {}
    except Exception:  # unreadable or broken: no plugins on, which is how Hermes reads it too
        return {}


def _version_tuple(text: Optional[str]) -> tuple[int, ...]:
    parts = re.findall(r"\d+", text or "")[:3]
    return tuple(int(p) for p in parts) if parts else (0,)


def check(profile: str, home: Path, latest: Optional[str] = None) -> Bot:
    """Whether ``home`` (one bot's profile) loads this plugin, the way Hermes decides it.
    With ``latest`` (this copy's version), an enabled copy older than it is ``behind`` (#235)."""
    manifest = home / "plugins" / PLUGIN_ID / "plugin.yaml"
    if not manifest.is_file():
        return Bot(profile, "missing")
    version = str((_yaml(manifest) or {}).get("version") or "") or None
    plugins = (_yaml(home / "config.yaml").get("plugins") or {})
    enabled = plugins.get("enabled") or []
    disabled = plugins.get("disabled") or []
    if PLUGIN_ID not in enabled or PLUGIN_ID in disabled:
        return Bot(profile, "off", version)
    if _version_tuple(version) < MADE_SINCE:
        return Bot(profile, "old", version)
    if latest and _version_tuple(version) < _version_tuple(latest):
        return Bot(profile, "behind", version, latest)
    return Bot(profile, "on", version)


def default_root() -> Path:
    from hermes_constants import get_default_hermes_root

    return Path(get_default_hermes_root())


def _live(entry: Path) -> bool:
    """Hermes's own test for a profile folder that's really a bot (not a deleted one's leftovers)."""
    try:
        from hermes_constants import named_profile_is_live
    except Exception:  # pragma: no cover - only outside Hermes
        return True
    try:
        return bool(named_profile_is_live(entry))
    except Exception:
        return False


def homes(root: Optional[Path] = None) -> dict[str, Path]:
    """Every bot on this machine and its home, as ``hermes profile list`` names them: ``default``
    is the root itself, then each live ``profiles/<id>``. A ``profiles/default`` folder is not a
    bot (Hermes skips it: ``profiles._iter_named_profile_dirs``, and ``-p default`` is the root),
    so it's never listed twice."""
    root = Path(root) if root is not None else default_root()
    found: dict[str, Path] = {"default": root} if root.is_dir() else {}
    profiles = root / "profiles"
    try:
        entries = sorted(profiles.iterdir(), key=lambda p: p.name) if profiles.is_dir() else []
    except OSError:
        entries = []
    for entry in entries:
        if entry.name != "default" and entry.is_dir() and _PROFILE_ID_RE.match(entry.name) and _live(entry):
            found[entry.name] = entry
    return found


def report(root: Optional[Path] = None, *, own: Path = OWN_DIR) -> list[Bot]:
    """Every bot on this machine: ``default`` (the root home), then each ``profiles/<id>``.
    A bot on an older copy than this one is ``behind`` (#235)."""
    latest = _own_version(own)
    return [check(profile, home, latest) for profile, home in homes(root).items()]


# MARK: Turning it on (#209)

@dataclass(frozen=True)
class Outcome:
    profile: str
    #: ``turned_on``, ``already`` (it was on) or ``failed``.
    result: str
    version: Optional[str] = None
    reason: Optional[str] = None

    def as_dict(self) -> dict:
        return {"profile": self.profile, "result": self.result, "version": self.version, "reason": self.reason}


#: One bot at a time: two taps, or the CLI and the app, never publish into one folder at once.
_turn_on_lock = threading.Lock()


def _in_home(home: Path, fn: Callable[[], object]) -> object:
    """``fn()`` with ``home`` bound, in a fresh thread: context variables don't cross threads, so
    the caller's own scope (the gateway's, in an RPC) is never moved."""
    box: dict[str, object] = {}

    def run() -> None:
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override

        token = set_hermes_home_override(str(home))
        try:
            box["value"] = fn()
        except BaseException as e:  # carried back to the caller
            box["error"] = e
        finally:
            reset_hermes_home_override(token)

    worker = threading.Thread(target=run, name="cedric-turn-on", daemon=True)
    worker.start()
    worker.join()
    if "error" in box:
        raise box["error"]  # type: ignore[misc]
    return box.get("value")


def _ignore(directory: str, names: list[str]) -> set:
    """What a copy leaves out: bytecode caches, ``*.sock``/``*.tmp`` names, and anything that isn't
    a regular file, folder or symlink (``copytree`` can't copy a live socket or a FIFO). The rule of
    Hermes's ``profiles._non_exportable_entries``, rebuilt here (#238: it's private); a test checks
    both agree."""
    ignored = set()
    for name in names:
        if name == "__pycache__" or name.endswith((".sock", ".tmp", ".pyc", ".pyo")):
            ignored.add(name)
            continue
        try:
            mode = os.lstat(os.path.join(directory, name)).st_mode
        except OSError:
            ignored.add(name)  # gone mid-walk: copytree would fail on it anyway
            continue
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
            ignored.add(name)
    return ignored


def _publish(home: Path, own: Path, record: Optional[dict]) -> None:
    """Steps 1 and 2: this copy into ``home``'s ``plugins/cedric``, with this copy's record.

    PRIVATE HERMES IMPORT (#238): ``publish_plugin`` is the transaction ``hermes plugins install``
    ends in, and nothing public does it for another profile. Upstream ask: a public "install this
    plugin into profile X" call."""
    from hermes_cli.plugins_transaction import publish_plugin

    plugins = home / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    try:
        old = json.loads((plugins / METADATA).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        old = {}
    if not isinstance(old, dict):
        raise ValueError(f"{plugins / METADATA} isn't a JSON object")
    if record is None:
        raise RuntimeError("this server's copy wasn't installed with `hermes plugins install`, so it has no "
                           "install record and Hermes won't copy it. Reinstall it: "
                           f"hermes -p default plugins install {DEFAULT_SOURCE} --force --enable")
    new = {**old, PLUGIN_ID: record}
    with tempfile.TemporaryDirectory(prefix=".install-", dir=plugins) as tmp:
        staged = Path(tmp) / PLUGIN_ID
        shutil.copytree(own, staged, ignore=_ignore, symlinks=True)
        publish_plugin(staged, plugins / PLUGIN_ID, old, new)


def _enable() -> None:
    """Step 3, in the bound home: Hermes's own toggle.

    PRIVATE HERMES IMPORT (#238): the function behind ``plugins.manage`` and the dashboard switch.
    Writing ``plugins.enabled`` by hand would skip Hermes's selection lock and admission checks.
    Upstream ask: a public "enable this plugin in profile X" call."""
    from hermes_cli.plugins_cmd import dashboard_set_agent_plugin_enabled

    result = dashboard_set_agent_plugin_enabled(PLUGIN_ID, enabled=True)
    if not result.get("ok"):
        raise RuntimeError(str(result.get("error") or "Hermes wouldn't turn it on"))


def turn_on(profile: str, *, root: Optional[Path] = None, own: Path = OWN_DIR) -> Outcome:
    """Turns this plugin on for one bot, from this copy. Idempotent: a bot that has it on is left
    alone. Never raises; a failure says why in ``reason``."""
    if not isinstance(profile, str) or not _PROFILE_ID_RE.match(profile):
        return Outcome(str(profile), "failed", reason="not a bot's profile name")
    try:
        bots = homes(root)
    except Exception as e:
        return Outcome(profile, "failed", reason=f"couldn't list the bots ({e})")
    home = bots.get(profile)
    if home is None:
        return Outcome(profile, "failed", reason=f"Hermes has no bot named {profile!r}")
    with _turn_on_lock:
        before = check(profile, home, _own_version(own))
        if before.state == "on":
            return Outcome(profile, "already", before.version)
        try:
            if home.resolve() == own.resolve().parent.parent:
                raise RuntimeError("that's the copy this runs from")
            if before.state != "off" or _version_tuple(before.version) < _version_tuple(_own_version(own)):
                _in_home(home, lambda: _publish(home, own, own_record(own.parent)))
            _in_home(home, _enable)
        except Exception as e:
            return Outcome(profile, "failed", before.version, reason=_short(e))
        after = check(profile, home)
        if after.state != "on":
            return Outcome(profile, "failed", after.version, reason=f"it's still {after.summary}")
        return Outcome(profile, "turned_on", after.version)


def turn_on_all(root: Optional[Path] = None, *, own: Path = OWN_DIR,
                each: Callable[[Outcome], None] = lambda _: None) -> list[Outcome]:
    """``turn_on`` for every bot that needs it, one at a time, reporting each as it finishes."""
    outcomes = []
    for bot in report(root, own=own):
        if not bot.needs_it:
            continue
        outcome = turn_on(bot.profile, root=root, own=own)
        each(outcome)
        outcomes.append(outcome)
    return outcomes


def _own_version(own: Path) -> Optional[str]:
    return str((_yaml(own / "plugin.yaml") or {}).get("version") or "") or None


def _short(e: BaseException) -> str:
    text = " ".join(str(e).split()) or type(e).__name__
    return text if len(text) <= 300 else text[:297] + "..."
