"""Bot-to-bot handoffs (#48): the ``hermes-bots`` marker in each bot's ``profile.yaml``.

Hermes gives a bot the ``message_agent`` tool (and the "Messaging other agents" roster in its
system prompt) only when some profile on the install carries ``ui_meta['hermes-bots']`` as a
mapping (Hermes v0.23.6 ``bots/roster_probe.py`` ``is_bot_mode_managed``, gated per session in
``tools/message_agent_tool.py`` ``message_agent_authorized``: the session must also be the bot's
"Bot Chat"). Hermes Desktop writes that key when you use Bot Mode. Without Desktop nothing
does, so this plugin adds an empty one: ``ui_meta: {hermes-bots: {}}``.

Rules, so Desktop and the app's face editor (#40) keep working:

- Only a missing key is added. An existing ``hermes-bots`` value (a dict with Desktop's title,
  shape and colour, or anything else) is never touched, and neither is any other ``ui_meta`` key.
- A ``profile.yaml`` that exists but doesn't read as a mapping is skipped, never rewritten.
- The write is the one Hermes's own ``profiles.configure`` makes (``tui_gateway/methods_profiles.py``
  ``_configure_ui_meta``): under the same lock, as an atomic YAML write (temp file, fsync, rename,
  the file's mode kept), and it bumps ``_ui_meta_revisions['hermes-bots']``, so a client holding
  the old revision gets a compare-and-swap conflict and reads again instead of writing over it.

Hermes's published plugin API (1.0's ``hermes_cli/data/plugin_api.json``, #238) covers the YAML
reader and writer (``hermes_yaml:safe_load`` / ``safe_dump``) and the profile helpers in
``hermes_constants``. The atomic write and the Bot Mode check are rebuilt here from those. Two
internals have no public stand-in and stay, each guarded and pinned by a test
(``tests/test_private_imports.py``): the ``profiles.configure`` lock and the roster cache refresh.
"""
from __future__ import annotations

import logging
import os
import stat
import tempfile
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

MARKER = "hermes-bots"
REVISIONS = "_ui_meta_revisions"

#: Used only when Hermes's own lock can't be imported (a Hermes without ``tui_gateway``, or one
#: that renamed it). Then a ``profiles.configure`` racing this write could lose its edit.
_fallback_lock = threading.Lock()
_warned_fallback = False


class Outcome:
    ADDED = "added"
    PRESENT = "present"
    #: ``profile.yaml`` or its ``ui_meta`` isn't a mapping, or ``hermes-bots`` holds a non-mapping
    #: value. Left alone: it's someone else's data.
    SKIPPED = "skipped"
    FAILED = "failed"


def _lock():
    """The lock Hermes's ``profiles.configure`` holds while it rewrites ``ui_meta``.

    PRIVATE HERMES IMPORT (#238): no public API shares it. Without it, a Desktop or app edit
    landing during our read-modify-write could be lost. ``tests/test_private_imports.py`` fails
    if Hermes renames it or stops using it. Upstream ask: a public ``profile.yaml`` ``ui_meta``
    writer (or the lock) for plugins."""
    global _warned_fallback
    try:
        from tui_gateway.server import _profile_ui_meta_lock

        return _profile_ui_meta_lock
    except Exception:
        if not _warned_fallback:
            _warned_fallback = True
            logger.warning("cedric: Hermes's profile.yaml lock wasn't found; handoff markers use the "
                           "plugin's own lock (a face edit at the same moment could be lost)")
        return _fallback_lock


def _load(path: Path):
    """The parsed file; ``{}`` when it doesn't exist. Raises when it can't be read or parsed."""
    if not path.is_file():
        return {}
    from hermes_yaml import safe_load

    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    loaded = safe_load(text)
    return {} if loaded is None else loaded


def _new_file_mode() -> int:
    """What ``open(path, "w")`` would give a new file: ``0o666`` less the umask."""
    current = os.umask(0o077)
    os.umask(current)
    return 0o666 & ~current


def _write(path: Path, data: dict) -> None:
    """Atomic YAML write, as Hermes's ``utils.atomic_yaml_write`` does it (#238: that helper isn't
    in the plugin API): ``hermes_yaml.safe_dump`` into a temp file beside the real file, fsync,
    then rename over it. An existing file keeps its mode and owner; a new one gets the umask default
    (``mkstemp`` alone would make it 0600). The folder must exist: a deleted profile is never
    brought back."""
    from hermes_yaml import safe_dump

    target = Path(path).resolve()  # a symlinked profile.yaml: replace what it points at
    try:
        st = target.stat()
        mode, owner = stat.S_IMODE(st.st_mode), (st.st_uid, st.st_gid)
    except FileNotFoundError:
        mode, owner = _new_file_mode(), None
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.stem}_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if hasattr(os, "fchmod"):
                os.fchmod(f.fileno(), mode)
            if owner is not None and hasattr(os, "fchown"):
                try:  # keep the owner, as Hermes does; only root can give a file away
                    os.fchown(f.fileno(), *owner)
                except OSError:
                    pass
            safe_dump(data, f, default_flow_style=False, sort_keys=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def mark(profile_dir: Path) -> str:
    """Adds ``ui_meta['hermes-bots'] = {}`` to one profile when it's missing. Never raises."""
    path = Path(profile_dir) / "profile.yaml"
    try:
        with _lock():
            data = _load(path)
            if not isinstance(data, dict):
                return Outcome.SKIPPED
            ui_meta = data.get("ui_meta")
            if ui_meta is None:
                ui_meta = {}
            if not isinstance(ui_meta, dict):
                return Outcome.SKIPPED
            if MARKER in ui_meta:
                return Outcome.PRESENT if isinstance(ui_meta[MARKER], dict) else Outcome.SKIPPED
            raw = data.get(REVISIONS)
            revisions = dict(raw) if isinstance(raw, dict) else {}
            current = revisions.get(MARKER)
            if not isinstance(current, int) or isinstance(current, bool) or current < 0:
                current = 0
            ui_meta[MARKER] = {}
            data["ui_meta"] = ui_meta
            revisions[MARKER] = current + 1
            data[REVISIONS] = revisions
            _write(path, data)
            return Outcome.ADDED
    except Exception as e:
        logger.warning("cedric: couldn't add the handoffs marker to %s: %s", path, e)
        return Outcome.FAILED


def install_root(home: Path) -> Path:
    """The Hermes root (``~/.hermes``) from any profile's home."""
    home = Path(home)
    return home.parent.parent if home.parent.name == "profiles" else home


def roster(root: Path) -> list[tuple[str, Path]]:
    """``(name, home)`` for the default profile and every live named one, the way Hermes's
    ``bots/roster_probe.py`` ``_roster`` lists teammates (so a backup folder never becomes a bot)."""
    from hermes_constants import PROFILE_ID_RE, named_profile_is_live

    bots = [("default", root)]
    profiles = root / "profiles"
    if profiles.is_dir():
        for child in sorted(profiles.iterdir()):
            try:
                if child.name != "default" and PROFILE_ID_RE.match(child.name) and named_profile_is_live(child):
                    bots.append((child.name, child))
            except Exception:
                continue
    return bots


def mark_all(home: Path) -> dict[str, str]:
    """Marks every bot on the install. ``{profile: outcome}``. Never raises."""
    try:
        bots = roster(install_root(home))
    except Exception as e:
        logger.warning("cedric: couldn't list the bots for handoffs: %s", e)
        return {}
    outcomes = {name: mark(bot_home) for name, bot_home in bots}
    if Outcome.ADDED in outcomes.values():
        _refresh_prompts(bots)
    return outcomes


def _refresh_prompts(bots: list[tuple[str, Path]]) -> None:
    """Hermes caches each bot's roster section per process. A marker added after the gateway
    started would give the tool without the roster text until a restart, so rebuild it now.

    PRIVATE HERMES IMPORT (#238): nothing public refreshes that cache (Hermes's own callers never
    pass ``force_refresh``). If it goes, bots get ``message_agent`` but not the roster text until
    the gateway restarts; ``tests/test_private_imports.py`` fails first. Upstream ask: a public
    way to tell Hermes the Bot Mode roster changed."""
    try:
        from bots.roster_probe import get_bot_mode_protocol_section
    except Exception:
        logger.warning("cedric: couldn't refresh Hermes's bot roster; it shows after a restart")
        return
    for _name, bot_home in bots:
        try:
            get_bot_mode_protocol_section(bot_home, force_refresh=True)
        except Exception:
            continue


def _managed(profile_dir: Path) -> bool:
    """Whether one profile carries ``ui_meta['hermes-bots']`` as a mapping. Reads the file the way
    Hermes's ``bots/roster_probe.py`` does (``utf-8-sig``, bad bytes replaced); unreadable or
    not a mapping is "no"."""
    from hermes_yaml import safe_load

    path = profile_dir / "profile.yaml"
    try:
        if not path.is_file():
            return False
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
        if MARKER not in raw:
            return False
        data = safe_load(raw)
    except Exception:
        return False
    ui_meta = data.get("ui_meta") if isinstance(data, dict) else None
    return isinstance(ui_meta, dict) and isinstance(ui_meta.get(MARKER), dict)


def ready(home: Path) -> bool:
    """Is Bot Mode on for this install? True when any bot carries the marker: the rule Hermes's
    ``bots.roster_probe.is_bot_mode_managed`` applies (#238: that isn't in the plugin API, so it's
    rebuilt here; a test checks both agree). False when it can't say."""
    try:
        root = install_root(home)
        try:
            bots = roster(root)
        except Exception:  # Hermes lists just the root when it can't read profiles/
            bots = [("default", root)]
        return any(_managed(bot_home) for _name, bot_home in bots)
    except Exception:
        return False


# --- Review before sending (#240) -----------------------------------------------------------------
#
# Hermes has no review step for ``message_agent``: the tool delivers the moment the model calls it
# (v0.23.6 and v1.0.0, ``tools/message_agent_tool.py``, "FIRE-AND-FORGET"). This adds one through
# Hermes's own plugin gate: a ``pre_tool_call`` hook that returns ``{"action": "approve"}`` sends
# the call to the same human-approval gate as a dangerous command (``approval/gate.py``
# ``request_tool_approval``). Every client shows it as an ordinary approval: Cedric draws it as a
# handoff card, Desktop and Telegram as an approval with this description. Allow sends it, Deny
# or the gate's timeout (``approvals.timeout``, 300 s) means nothing is sent and the model is told.
# ``approvals.mode: off`` skips the gate (nothing asks), ``smart`` lets Hermes's guardian decide.

#: The ``command`` Hermes shows for a plugin-gated call (``approval/gate.py``,
#: ``display_target=f"<{tool_name}> (plugin approval rule)"``). The app spots a handoff by it.
REVIEW_COMMAND = "<message_agent> (plugin approval rule)"
#: One allowlist grain for every handoff, so "Always" means "never ask before a handoff".
REVIEW_RULE = "cedric:handoff"
#: The description's first line, which the app reads back: ``Message for Scout (@scout):``.
#: Several targets: ``Message for Scout (@scout), Ledger (@ledger):``. A target this install
#: can't name (a peer gateway, a typo) shows as written, with no ``(@id)``.
REVIEW_HEADER = "Message for {targets}:"


# Naming a handoff's target the way Hermes's ``message_agent`` resolves it. Hermes's own helpers
# (``bots/roster_probe.py`` ``_display_name`` / ``alias_forms`` / ``local_alias_map``,
# ``bots/dm_delivery.py`` ``_resolve_local_name``) aren't in the plugin API (#238), so they're
# rebuilt here from ``roster`` and ``hermes_yaml``; ``tests/test_handoffs_hermes.py`` checks both
# give the same answers.

#: Mention tokens Hermes reserves, so a bot titled "Hermes" never takes @hermes.
_RESERVED_ALIASES = frozenset({"all", "everyone", "user", "default", "hermes"})


def _handle(name: str, names) -> str:
    """The @handle a bot answers to: the default profile is @hermes unless a real ``hermes`` exists."""
    return "hermes" if name == "default" and "hermes" not in names else name


def _profile_for_handle(handle: str, names) -> str:
    return "default" if handle == "hermes" and "hermes" not in names else handle


def _friendly_names(profile_dir: Path) -> tuple[str, str]:
    """(Bot Mode title, profile.yaml ``display_name``), "" when unset. Never raises."""
    from hermes_yaml import safe_load

    try:
        path = profile_dir / "profile.yaml"
        if not path.is_file():
            return "", ""
        data = safe_load(path.read_text(encoding="utf-8-sig", errors="replace"))
        data = data if isinstance(data, dict) else {}
        ui_meta = data.get("ui_meta")
        bot = ui_meta.get(MARKER) if isinstance(ui_meta, dict) else None
        bot = bot if isinstance(bot, dict) else {}
        return str(bot.get("title") or "").strip(), str(data.get("display_name") or "").strip()
    except Exception:
        return "", ""


def display_name(name: str, profile_dir: Path, names) -> str:
    """Title, then ``display_name``, else the @handle (Hermes's sender-name order)."""
    return next((n for n in _friendly_names(profile_dir) if n), None) or _handle(name, names)


def alias_forms(value: str) -> set[str]:
    """Lower-cased mention forms of a friendly name: slugified (``Dr. Foo`` → ``dr-foo``) and
    collapsed (``drfoo``), minus reserved tokens."""
    import re

    name = str(value or "").strip().lower()
    slug = re.sub(r"[^a-z0-9_-]+", "-", name).strip("-")
    collapsed = re.sub(r"[^a-z0-9_-]+", "", name)
    return {f for f in (slug, collapsed)
            if f and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", f) and f not in _RESERVED_ALIASES}


def _alias_map(bots: list[tuple[str, Path]]) -> dict[str, set[str]]:
    aliases: dict[str, set[str]] = {}
    for name, profile_dir in bots:
        for form in set().union(*(alias_forms(f) for f in _friendly_names(profile_dir))):
            aliases.setdefault(form, set()).add(name)
    return aliases


def resolve_local_name(target: str, bots: list[tuple[str, Path]]) -> "str | None":
    """The bot folder id ``target`` names: an exact id (case-insensitive, @hermes → default), else
    a friendly name or its slug when exactly one bot has it. Ambiguous or unknown → None."""
    names = [name for name, _home in bots]
    want = str(target or "").strip().lower()
    if not want:
        return None
    want = _profile_for_handle(want, names)
    exact = next((name for name in names if name.lower() == want), None)
    if exact is not None:
        return exact
    aliases = _alias_map(bots)
    hits = set().union(*(aliases.get(form, set()) for form in alias_forms(want) | {want}))
    return next(iter(hits)) if len(hits) == 1 else None


def _labels(target: str, home: Path) -> list[str]:
    """``Scout (@scout)`` for each local bot ``target`` names, the raw name for the rest."""
    bots = roster(install_root(home))
    homes = dict(bots)
    names = list(homes)
    raw = str(target or "").strip()
    parts = [raw] if "," not in raw or resolve_local_name(raw.lstrip("@"), bots) else raw.split(",")
    labels = []
    for part in parts:
        name = part.strip().lstrip("@")
        if not name:
            continue
        profile = resolve_local_name(name, bots)
        if profile is None:
            labels.append(name)
        else:
            labels.append(f"{display_name(profile, homes[profile], names)} (@{profile})")
    return labels


def review_description(args: dict, home: Path) -> str:
    """What the person reads: who it's for, then the message exactly as the teammate will get it
    (Hermes adds its "Message from 🤖 …" signature on delivery)."""
    target = str(args.get("target") or "")
    try:
        labels = _labels(target, home)
    except Exception:  # unreadable profiles: say it as the model wrote it
        labels = [part.strip().lstrip("@") for part in target.split(",") if part.strip()]
    body = str(args.get("message") or "").strip()
    typed = [f"{label}: {str(value).strip()}" for label, value in
             (("Constraints", args.get("constraints")), ("Reply needed", args.get("expecting")))
             if str(value or "").strip()]
    if typed:
        body = "\n\n".join([body, "\n".join(typed)])
    if str(args.get("expects_reply", True)).strip().lower() in ("false", "0", "no"):
        body += "\n\n(No reply needed.)"
    return REVIEW_HEADER.format(targets=", ".join(labels) or "another bot") + "\n\n" + body


def review_directive(tool_name: str, args, home: Path):
    """The ``pre_tool_call`` answer: ask before a ``message_agent`` that sends something. Withdrawing
    your own request (``cancel``) and malformed calls (Hermes refuses those itself) aren't asked."""
    if tool_name != "message_agent" or not isinstance(args, dict):
        return None
    if str(args.get("cancel") or "").strip() or not str(args.get("message") or "").strip():
        return None
    return {"action": "approve", "message": review_description(args, home), "rule_key": REVIEW_RULE}
