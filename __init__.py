"""Cedric: the Hermes plugin for the Cedric iPhone app.

First feature (#47): pair an iPhone with a QR code instead of a browser sign-in, list paired
devices and remove them. See ``auth.py`` for how a pairing code becomes a gateway sign-in.

Second (#123): log what each bot made (``made.py``), for the app's Made tab.

Third (#48): turn on bot-to-bot handoffs (``handoffs.py``) by adding Hermes's ``hermes-bots``
marker to each bot's ``profile.yaml``, so ``message_agent`` appears without Hermes Desktop.

Fourth (#54): the ``cedric:cards`` skill (``skills/cards/SKILL.md``) teaches bots to write card
blocks for the app. The block format is in ``README.md``.

Fifth (#64): ``plugin.cedric.usage.windows`` returns each plan's usage windows as numbers
(``usage.py``), so the app's usage bars stop depending on the wording of Hermes's text lines.

Sixth (#209): ``plugin.cedric.bots.list`` and ``plugin.cedric.bots.enable`` let the app turn this
plugin on for every bot (Hermes turns plugins on per profile), and ``hermes cedric enable-all``
does the same from a terminal. The plugin only ever copies itself (``bots.py``).

Seventh (#246): ``plugin.cedric.link.preview`` fetches a link's title, description and a small
copy of its image here on the server (``link_preview.py``), so the sites never see the iPhone.

Ninth (#340): let bots work in your inbox (``mail.py``): ``plugin.cedric.mail.*`` installs the
``himalaya`` CLI, adds and tests IMAP accounts with the app password kept as a Hermes secret, turns
the bundled ``himalaya`` skill on for the bots you choose, and a ``pre_tool_call`` gate blocks a
himalaya send unless the turn is your Send tap in Cedric (once), and any himalaya call from a bot
you didn't choose.

Tenth (#401): send later (``scheduled.py``): ``plugin.cedric.scheduled.*`` keeps each bot's
scheduled messages in its own queue, and one sender thread per gateway sends them at their time
through the gateway's own public client contract, so they go with the phone off.
Eleventh (#398): pinned messages (``pins.py``): ``plugin.cedric.pins.list | add | remove`` keep each
chat's pins in the bot's own plugin data, and a ``pre_llm_call`` hook tells the bot about them on
every turn of that chat (only when they changed, or its copy left the context).
Twelfth (#508): threads on a message (``threads.py``): ``plugin.cedric.threads.link | list | get``
keep which Hermes branch is the thread of which message, with a copy of the message, so every
device shows the same replies line.

Thirteenth (#559): bots react too (``reactions.py``): the ``cedric_react`` tool, offered only in chats
Cedric shows, and a note on the next turn about the reactions you left, once each.

Eighth (#311): a short hidden note on each turn sent from the Cedric app (``turn_context.py``):
reply for a phone, and which cards Cedric draws, so another plugin's own cards don't win.

What ``register`` adds:

- a sign-in provider named ``cedric`` (``ctx.register_dashboard_auth_provider``)
- ``hermes cedric pair | devices | revoke | status | enable-all`` (``ctx.register_cli_command``)
- ``plugin.cedric.status``, ``plugin.cedric.devices.list``, ``plugin.cedric.devices.revoke``,
  ``plugin.cedric.address.set``, ``plugin.cedric.made.list``, ``plugin.cedric.made.remove`` and
  ``plugin.cedric.handoffs.enable``, ``plugin.cedric.usage.windows``, ``plugin.cedric.bots.list``
  and ``plugin.cedric.bots.enable``, ``plugin.cedric.link.preview``, ``plugin.cedric.scheduled.*``
  (create, list, update, cancel, send_now) over the gateway socket (``ctx.register_rpc``, where the gateway lists ``plugin-rpc-v1``)
- ``post_tool_call`` and ``post_llm_call`` hooks that fill the Made log
- a ``pre_tool_call`` hook (#240) that asks you before a bot messages another bot
  (``handoffs.review_directive``); ``plugins.entries.cedric.settings.handoff_review: off`` stops it
- a sender thread for scheduled messages (#401), stopped on unload (``ctx.on_unload``)
- a ``pre_llm_call`` hook (#311) that adds ``turn_context.CONTEXT`` to Cedric's own turns only;
  ``plugins.entries.cedric.settings.turn_context: off`` stops it
- the ``cedric_react`` tool, ``llm_request`` middleware that hides it outside Cedric's chats, and
  hooks for the note about your reactions (#559); ``plugins.entries.cedric.settings.reactions: off``
  stops all three

No ``config_schema`` in ``plugin.yaml`` on purpose (#169): with one, ``hermes plugins install``
lists the settings and asks "Edit these now?", and Hermes 0.23.6 shows no description there.
The address fills itself (``address.py``); a hand-set
``plugins.entries.cedric.settings.address`` still wins. Handoffs are on unless
``plugins.entries.cedric.settings.handoffs`` is ``off``.
"""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path

from . import handoffs
from . import made as made_log
from . import turn_context
from .store import DeviceStore

logger = logging.getLogger(__name__)

PLUGIN_ID = "cedric"
#: What this version can do, for the app to check before it calls (``plugin.cedric.status``).
FEATURES = ["pairing", "made", "push", "handoffs", "handoff-review", "cards", "usage", "bots", "link-preview",
            "turn-context", "inbox", "inbox-adopt", "mail-draft", "scheduled", "pins",
            "apple-reminders", "threads", "apple-reminder-lists", "reactions"]


def _version() -> str:
    try:
        for line in (Path(__file__).parent / "plugin.yaml").read_text().splitlines():
            if line.startswith("version:"):
                return line.split(":", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return "?"


VERSION = _version()


def _data_folder() -> Path:
    from plugins.plugin_storage import plugin_data_dir

    return plugin_data_dir(PLUGIN_ID)


def _config() -> dict:
    try:
        from hermes_cli.config import load_config_readonly

        return load_config_readonly() or {}
    except Exception:
        return {}


def _problems(config: dict) -> list[str]:
    """Settings that stop the gateway from loading the sign-in provider."""
    isolation = str(((config.get("plugins") or {}).get("isolation")) or "in_process")
    if isolation == "host":
        return ["plugins.isolation is 'host'. Hermes only accepts sign-in providers from plugins "
                "loaded in the gateway itself. Set it back with: hermes config set plugins.isolation in_process"]
    return []


def _setting_on(value: str) -> bool:
    """Settings default to on; ``off`` / ``false`` / ``no`` / ``0`` turn them off."""
    return value.strip().lower() not in ("off", "false", "no", "0")


def register(ctx) -> None:
    store_holder: dict[str, DeviceStore] = {}

    def store() -> DeviceStore:
        # Bound once, to the home this plugin loaded in (the launch profile), so a request that
        # runs in another profile's scope still reads the same devices.
        if "store" not in store_holder:
            store_holder["store"] = DeviceStore(_data_folder())
        return store_holder["store"]

    def setting(key: str) -> str:
        # #457: `hermes config set plugins.entries.cedric.settings.<key> off` saves YAML
        # `false` (and `on` saves `true`). A bool reads as "off"/"on", never as "" (unset),
        # or `off` would leave the feature on.
        try:
            value = ctx.get_config(key, default="")
        except Exception:
            return ""
        if isinstance(value, bool):
            return "on" if value else "off"
        return "" if value is None else str(value)

    from .cli import CedricCLI

    cli = CedricCLI(store=store, config=_config, setting=setting, version=VERSION,
                    problems=lambda: _problems(_config()))
    ctx.register_cli_command(name="cedric", help="Pair the Cedric iPhone app and manage its devices",
                             setup_fn=cli.setup, handler_fn=cli.run)

    try:
        from .auth import CedricDeviceProvider

        ctx.register_dashboard_auth_provider(CedricDeviceProvider(store()))
    except Exception as e:  # a store or import problem must not take the rest of Hermes down
        logger.warning("cedric: sign-in provider not registered: %s", e)

    if hasattr(ctx, "register_skill"):
        try:
            ctx.register_skill("cards", Path(__file__).parent / "skills" / "cards" / "SKILL.md",
                               "Show structured results as a Cedric card block the iPhone app can draw")
        except Exception as e:  # a name clash or a missing file must not stop the rest
            logger.warning("cedric: cards skill not registered: %s", e)

    if hasattr(ctx, "register_hook"):
        ctx.register_hook("post_tool_call", _on_post_tool_call)
        ctx.register_hook("post_llm_call", _on_post_llm_call)

        def review_handoff(tool_name, args=None, task_id="", **kwargs):
            # #240: Hermes's own approval gate asks before a handoff is sent.
            if tool_name != "message_agent" or not _setting_on(setting("handoff_review")):
                return None
            return handoffs.review_directive(tool_name, args, _active_profile_home())

        ctx.register_hook("pre_tool_call", review_handoff)

        def add_turn_context(**kwargs):
            # #311: only Cedric's turns (a Cedric connection's, or a room Cedric made). #364: the
            # turn's client and the session's source come from ctx, Hermes's client-of-turn API.
            kwargs.pop("ctx", None)
            return turn_context.pre_llm_call(lambda: _setting_on(setting("turn_context")),
                                             review=lambda: _setting_on(setting("handoff_review")), ctx=ctx,
                                             **kwargs)

        ctx.register_hook("pre_llm_call", add_turn_context)

        def note_mail_turn(session_id="", turn_id="", user_message=None, platform="", **kwargs):
            # #340: a Cedric Send tap grants that one turn one himalaya send.
            try:
                from . import mail

                # The plugin's own ctx (#364): without it the client of the turn can't be read, and
                # _is_room takes (ctx, platform), so the Send tap's grant was never armed.
                mail.note_turn(session_id or "", str(turn_id or ""), user_message,
                               cedric=turn_context.is_cedric_turn(ctx),
                               room=turn_context._is_room(ctx, platform or ""))
            except Exception as e:  # never break a turn over the gate's bookkeeping
                logger.debug("cedric: mail turn note skipped: %s", e)
            return None

        ctx.register_hook("pre_llm_call", note_mail_turn)

        def add_pins(session_id="", conversation_history=None, **kwargs):
            # #398: every turn of a chat with pins, from any client (not only Cedric's turns).
            from . import pins

            return pins.pre_llm_call(_active_profile_home, session_id=session_id or "",
                                     conversation_history=conversation_history)

        ctx.register_hook("pre_llm_call", add_pins)

        def gate_mail(tool_name, args=None, task_id="", session_id="", turn_id="", **kwargs):
            # #340: himalaya sends only on the person's Send tap; only chosen bots use it.
            if tool_name not in ("terminal", "execute_code"):
                return None
            from . import mail

            home = _active_profile_home()
            root = mail.install_root(home)
            profile = "default" if home == root else home.name
            try:
                return mail.gate(tool_name, args, profile=profile, session_id=session_id or "",
                                 turn_id=str(turn_id or ""),
                                 allowed=lambda: mail.allowed_bots(mail.Paths(root)))
            except Exception as e:  # fail closed for anything that looks like a send
                logger.warning("cedric: mail gate failed: %s", e)
                text = mail.tool_text(tool_name, args) or ""
                return {"action": "block", "message": mail.SEND_BLOCKED} if "himalaya" in text else None

        ctx.register_hook("pre_tool_call", gate_mail)

        def explain_mail(command="", output="", **kwargs):
            # #464: a sign-in that couldn't be renewed, in plain words for the bot to pass on.
            from . import mail

            return mail.explain_output(command, output)

        ctx.register_hook("transform_terminal_output", explain_mail)

    from . import apple_reminders

    apple_reminders.register(ctx, _active_profile_home)

    from . import reactions

    reactions.register(ctx, _active_profile_home, lambda: _setting_on(setting("reactions")))

    if hasattr(ctx, "register_rpc"):
        _register_rpc(ctx, store, setting)
        _start_scheduled(ctx)


# MARK: Made (#123)
#
# Hooks run in the profile that served the turn (Hermes binds its home), so each bot's log lands
# in that bot's own plugin data folder. They run on every tool call: they leave early, and never
# raise (Hermes would only log it, but a slow or noisy hook costs every turn).


def _active_profile_home() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home()


def _log_for_home(home: Path) -> made_log.MadeLog:
    """A profile's log. Writes skip that profile's own Hermes folders (skills, memories, config,
    logs, sessions): housekeeping, not things the bot made for you."""
    skip = [home / name for name in ("skills", "memories", "memory", "plugins", "plugin-data", "sessions",
                                     "logs", "cron", "config.yaml", ".env", "SOUL.md", "state.db")]
    return made_log.MadeLog(home / "plugin-data" / PLUGIN_ID, skip_under=skip)


def _on_post_tool_call(tool_name: str = "", args=None, result=None, session_id: str = "",
                       status=None, **kwargs) -> None:
    try:
        if tool_name not in made_log.FILE_TOOLS and not (isinstance(result, str) and "MEDIA:" in result):
            return
        found = made_log.from_tool(tool_name, args, result, status)
        if found:
            _log_for_home(_active_profile_home()).record(found, session_id=session_id or "", tool=tool_name)
    except Exception as e:
        logger.debug("cedric: made log skipped a %s call: %s", tool_name, e)


def _on_post_llm_call(session_id: str = "", assistant_response: str = "", **kwargs) -> None:
    try:
        found = made_log.from_reply(assistant_response)
        if found:
            _log_for_home(_active_profile_home()).record(found, session_id=session_id or "", tool="reply")
    except Exception as e:
        logger.debug("cedric: made log skipped a reply: %s", e)


#: Hermes's profile id shape (``hermes_cli/profiles.py`` ``_PROFILE_ID_RE``), checked here before
#: the name becomes a path, so a request can't reach outside the profiles folder.
_PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _profile_home(profile) -> Path:
    """The home of the bot the app asks about: ``default`` is the root, others live under
    ``profiles/``. Unknown or malformed names are refused."""
    if profile is None or profile == "":
        return _active_profile_home()
    if not isinstance(profile, str) or not _PROFILE_ID_RE.match(profile):
        raise ValueError("profile must be a bot's profile name")
    from persistence_assembly import profile_scope

    home = Path(profile_scope(profile).profile_dir)
    if not home.is_dir():
        raise ValueError(f"no bot named {profile!r}")
    return home


def _records_in(home: Path) -> bool:
    """Whether this plugin is installed and on in that profile, so its turns are logged.
    Plugins load per profile: a bot whose profile lacks the plugin logs nothing."""
    if not (home / "plugins" / PLUGIN_ID / "plugin.yaml").is_file():
        return False
    try:
        from hermes_yaml import safe_load  # Hermes ships its own YAML module, not PyYAML

        config = safe_load((home / "config.yaml").read_text()) or {}
    except Exception:
        return False
    plugins = config.get("plugins") or {}
    enabled = plugins.get("enabled") or []
    disabled = plugins.get("disabled") or []
    return PLUGIN_ID in enabled and PLUGIN_ID not in disabled


def _session_titles(home: Path, ids: set[str]) -> dict[str, str]:
    """Chat titles for the rows' sessions, best effort: an old store or a busy one leaves them out."""
    if not ids:
        return {}
    titles: dict[str, str] = {}
    try:
        from persistence_assembly import open_persistence_reader

        with open_persistence_reader(home, patience_s=1.0) as store:
            for session_id in ids:
                try:
                    record = store.sessions.get(session_id)
                except Exception:
                    continue
                title = getattr(record, "title", None) if record is not None else None
                if title:
                    titles[session_id] = title
    except Exception as e:
        logger.debug("cedric: no chat titles for the made list: %s", e)
    return titles


def made_list(params) -> dict:
    params = params or {}
    home = _profile_home(params.get("profile"))
    log = made_log.MadeLog.open_existing(home / "plugin-data" / PLUGIN_ID)
    items: list[dict] = []
    cursor = None
    if log is not None:
        items, cursor = log.page(cursor=params.get("cursor"), limit=params.get("limit") or made_log.DEFAULT_PAGE)
    titles = _session_titles(home, {i["session_id"] for i in items if i.get("session_id")})
    for item in items:
        item["chat"] = titles.get(item.get("session_id") or "")
    return {"items": items, "cursor": cursor, "recording": _records_in(home)}


def made_remove(params) -> dict:
    params = params or {}
    item_id = params.get("id")
    if isinstance(item_id, bool) or not isinstance(item_id, int):
        raise ValueError("id is required")
    home = _profile_home(params.get("profile"))
    log = made_log.MadeLog.open_existing(home / "plugin-data" / PLUGIN_ID)
    return {"removed": bool(log and log.remove(item_id))}


def _register_rpc(ctx, store, setting) -> None:
    """Any client the gateway signed in may call these (Hermes doesn't check callers per method,
    SECURITY.md §2.6), so they expose device names and dates only, never tokens."""

    from . import address as addresses

    def stored_address() -> tuple[str, str]:
        return addresses.stored(setting("address"), _config(), store().app_address())

    def handoffs_on() -> bool:
        return setting("handoffs").strip().lower() not in ("off", "false", "no", "0")

    def status(params, *, session_id=None, **kwargs):
        # ``address`` is "" when nothing is saved: the app then fills it with ``address.set``.
        address, source = stored_address()
        # The app asks for this on every connect, in the gateway: the place to add the handoffs
        # marker (#48) to bots made since. Idempotent: a bot that has it is only read.
        home = _active_profile_home()
        if handoffs_on():
            handoffs.mark_all(home)
        return {"version": VERSION, "devices": len(store().devices()), "address": address,
                "address_source": source, "features": FEATURES, "handoffs": handoffs.ready(home),
                "handoff_review": _setting_on(setting("handoff_review")),
                "turn_context": _setting_on(setting("turn_context"))}

    def handoffs_enable(params, *, session_id=None, **kwargs):
        """P1-4b's "Check again" (#48): add the marker now. ``profiles`` says what each bot got:
        added, present, skipped (its profile.yaml isn't ours to rewrite) or failed."""
        home = _active_profile_home()
        if not handoffs_on():
            return {"ready": handoffs.ready(home), "profiles": {}, "turned_off": True}
        outcomes = handoffs.mark_all(home)
        return {"ready": handoffs.ready(home), "profiles": outcomes}

    def address_set(params, *, session_id=None, **kwargs):
        """The app saves the address it connected with (#169). Only when none is saved: an
        address set by hand, in Hermes's config or by an earlier phone is never replaced."""
        address = addresses.phone_address(str((params or {}).get("address") or ""))
        if not address:
            raise ValueError("address must be an http(s) address a phone can reach")
        current, source = stored_address()
        if current:
            return {"saved": False, "address": current, "address_source": source}
        saved = store().save_app_address(address)
        current, source = stored_address()
        return {"saved": saved, "address": current, "address_source": source}

    def devices_list(params, *, session_id=None, **kwargs):
        return {"devices": [d.as_dict() for d in store().devices()]}

    def devices_revoke(params, *, session_id=None, **kwargs):
        device_id = (params or {}).get("device_id")
        if not isinstance(device_id, str) or not device_id:
            raise ValueError("device_id is required")
        return {"revoked": store().revoke(device_id)}

    ctx.register_rpc("status", status)
    ctx.register_rpc("devices.list", devices_list)
    ctx.register_rpc("devices.revoke", devices_revoke)
    ctx.register_rpc("address.set", address_set)
    ctx.register_rpc("handoffs.enable", handoffs_enable)

    def usage_windows(params, *, session_id=None, **kwargs):
        """#64: ``{profile?, providers?}`` → ``{providers: [...]}`` (see ``usage.py``), read with
        that bot's own logins. Percentages and reset times only, never a credential."""
        params = params or {}
        providers = params.get("providers")
        if providers is not None and not isinstance(providers, list):
            raise ValueError("providers must be a list of provider names")
        from . import usage

        return usage.windows(_profile_home(params.get("profile")), providers)

    ctx.register_rpc("usage.windows", usage_windows)

    def reminders_skip_occurrence(params, *, session_id=None, **kwargs):
        """#404: ``{bot?, job_id, expected_next_run_at?}`` → skips that one run of a repeating
        job (a tick in Apple Reminders before it's due). See ``reminders.py``. The job's bot is
        named in ``bot``, not ``profile``, as in ``bots.enable``: Hermes would route a ``profile``
        call to that bot's own copy of this plugin, which may be missing or older than the one the
        app read ``features`` from."""
        from . import reminders

        params = params or {}
        job_id = params.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            raise ValueError("job_id is required")
        expected = params.get("expected_next_run_at")
        return reminders.skip_occurrence(_profile_home(params.get("bot")), job_id,
                                         expected if isinstance(expected, str) else None)

    ctx.register_rpc("reminders.skip_occurrence", reminders_skip_occurrence)

    def bots_list(params, *, session_id=None, **kwargs):
        """#209: every bot and whether it loads this plugin, as ``hermes cedric status`` says."""
        from . import bots

        return {"bots": [b.as_dict() for b in bots.report()], "version": VERSION}

    def strays_list(params, *, session_id=None, **kwargs):
        """#465: broken copies of this plugin an earlier install left in this server's
        ``plugins/`` (``strays.py``) → ``{strays: [{name, folder, reason, source}]}``. Read only:
        the app removes each through Hermes's own ``DELETE /api/dashboard/agent-plugins/<name>``."""
        from . import bots, strays

        own = Path(__file__).resolve().parent
        found = strays.find(own.parent, bots.read_source(own.parent).identifier)
        return {"strays": [s.as_dict() for s in found if Path(s.folder).resolve() != own]}

    ctx.register_rpc("strays.list", strays_list)

    def bots_enable(params, *, session_id=None, **kwargs):
        """#209: ``{bot}`` → turns this plugin on for that bot, from this copy (``bots.turn_on``).
        The bot is named in ``bot``, not ``profile``: Hermes would route a ``profile`` call to that
        bot's own plugins, which is what's missing. Takes no source: the plugin copies only itself.
        Hermes loads it there on its next restart."""
        from . import bots

        bot = (params or {}).get("bot")
        if not isinstance(bot, str) or not bot:
            raise ValueError("bot is required")
        return bots.turn_on(bot).as_dict()

    def link_preview(params, *, session_id=None, **kwargs):
        """#246: ``{url}`` → the page's title, description, site name and a small inline image,
        fetched here so the site never sees the phone. Failures come back as ``ok: false`` with a
        coarse ``reason`` (see ``link_preview.py``); only a missing ``url`` is an error."""
        from . import link_preview as previews

        url = (params or {}).get("url")
        if not isinstance(url, str) or not url:
            raise ValueError("url is required")
        return previews.PREVIEWER.preview(url)

    ctx.register_rpc("link.preview", link_preview)

    def mail_rpc(body):
        """#340: ``mail.*`` run against the Hermes root (one himalaya config for the whole server).
        A refusal comes back as ``{error: "<sentence>"}`` for the app to show; the app password is
        never echoed (``mail.py``)."""
        def handler(params, *, session_id=None, **kwargs):
            from . import mail

            paths = mail.Paths(mail.install_root(_active_profile_home()))
            try:
                return body(mail, paths, params or {})
            except mail.MailError as e:
                return e.body()
        return handler

    ctx.register_rpc("mail.draft.check", mail_rpc(lambda m, p, params: m.draft(p, params, check=True)))
    ctx.register_rpc("mail.draft", mail_rpc(lambda m, p, params: m.draft(p, params)))
    ctx.register_rpc("mail.status", mail_rpc(lambda m, p, params: m.status(p)))
    ctx.register_rpc("mail.add", mail_rpc(lambda m, p, params: m.add(p, params)))
    ctx.register_rpc("mail.test", mail_rpc(lambda m, p, params: m.test(p, params)))
    ctx.register_rpc("mail.bots.set", mail_rpc(lambda m, p, params: m.set_bots(p, params)))
    ctx.register_rpc("mail.remove", mail_rpc(lambda m, p, params: m.remove(p, params)))
    ctx.register_rpc("mail.adopt", mail_rpc(lambda m, p, params: m.adopt(p, params)))
    def pins_rpc(body, event: bool = False):
        """#398: ``pins.*`` in the bot named by ``profile`` (its own pins.db). A refusal comes back as
        ``{error: "<sentence>"}`` for the app to show. A change tells the chat's other viewers."""
        def handler(params, *, session_id=None, **kwargs):
            from . import pins

            params = params or {}
            try:
                result = body(pins, _profile_home(params.get("profile")), params)
            except pins.PinError as e:
                return {"error": str(e)}
            if event and hasattr(ctx, "emit_to_session"):
                try:
                    ctx.emit_to_session(str(params.get("session_id")), "pins.changed",
                                        {"chat": result.get("chat"), "count": result.get("count")})
                except Exception as e:  # the caller already has the answer
                    logger.debug("cedric: pins.changed not sent: %s", e)
            return result
        return handler

    ctx.register_rpc("pins.list", pins_rpc(lambda m, home, params: m.list_pins(home, params)))
    ctx.register_rpc("pins.add", pins_rpc(lambda m, home, params: m.add_pin(home, params), event=True))
    ctx.register_rpc("pins.remove", pins_rpc(lambda m, home, params: m.remove_pin(home, params), event=True))
    def threads_rpc(body, event: bool = False):
        """#508: ``threads.*`` in the bot named by ``profile`` (its own threads.db). A refusal comes
        back as ``{error: "<sentence>"}``. A new link tells the chat's other viewers."""
        def handler(params, *, session_id=None, **kwargs):
            from . import threads

            params = params or {}
            try:
                result = body(threads, _profile_home(params.get("profile")), params)
            except threads.ThreadError as e:
                return {"error": str(e)}
            if event and hasattr(ctx, "emit_to_session"):
                try:
                    ctx.emit_to_session(str(params.get("session_id")), "threads.changed", {"chat": result.get("chat")})
                except Exception as e:  # the caller already has the answer
                    logger.debug("cedric: threads.changed not sent: %s", e)
            return result
        return handler

    ctx.register_rpc("threads.list", threads_rpc(lambda m, home, params: m.list_threads(home, params)))
    ctx.register_rpc("threads.get", threads_rpc(lambda m, home, params: m.get_thread(home, params)))
    ctx.register_rpc("threads.link", threads_rpc(lambda m, home, params: m.link_thread(home, params), event=True))
    ctx.register_rpc("bots.list", bots_list)
    ctx.register_rpc("bots.enable", bots_enable)
    # Made (#123). Any signed-in client may read any bot's list, like the rest of the socket:
    # names, paths and links the bot already showed in its chats, never file contents.
    ctx.register_rpc("made.list", lambda params, *, session_id=None, **kwargs: made_list(params))
    ctx.register_rpc("made.remove", lambda params, *, session_id=None, **kwargs: made_remove(params))


# MARK: Send later (#401)


def _start_scheduled(ctx) -> None:
    """The ``scheduled.*`` RPCs and the sender. RPCs run in the scope of the bot the app names, so
    each bot's queue is in its own plugin folder; the sender (``scheduled.Scheduler``) sends for every
    bot of this Hermes."""
    from . import mail, scheduled

    try:
        home = _active_profile_home()
    except Exception as e:
        logger.warning("cedric: send later off: no Hermes home (%s)", e)
        return
    root = scheduled.root_home(home)
    # Each copy of the plugin (one per bot) can tell its own bot's viewers that a row changed.
    emitters: dict[str, object] = _SCHEDULED_EMITTERS
    if hasattr(ctx, "emit_to_session"):
        emitters[str(home)] = ctx.emit_to_session

    def notify(item_home: Path, item: dict) -> None:
        emit = emitters.get(str(item_home))
        if emit is not None and item.get("session_id"):
            emit(item["session_id"], "scheduled.changed", scheduled.event_payload(item))

    # #464: the sender runs once per gateway, so it's also what brings Cedric's own himalaya up to
    # this plugin's pin after an update.
    himalaya = mail.Paths(mail.install_root(home))
    sender = scheduled.Scheduler(root, notify=notify, on_lead=lambda: mail.refresh_himalaya(himalaya))

    def store_here():
        return scheduled.ScheduledStore(scheduled.queue_path(_active_profile_home()))

    def owned(store, params) -> dict:
        """The row the app names, if it belongs to the chat the call names (Hermes checked the
        caller may use that chat: ``session_id`` is on every call)."""
        item_id = params.get("id")
        if not isinstance(item_id, str) or not item_id:
            raise scheduled.ScheduleError("invalid", "id is required")
        item = store.get(item_id)
        chat = {params.get("session_id"), params.get("chat_id")} - {None, ""}
        if item is None or not ({item.get("session_id"), item.get("chat_id")} & chat):
            raise scheduled.ScheduleError("not_found", "That scheduled message is gone")
        return item

    def answer(body):
        def handler(params, *, session_id=None, **kwargs):
            params = dict(params or {})
            if session_id and not params.get("session_id"):
                params["session_id"] = session_id
            try:
                return body(params)
            except scheduled.ScheduleError as e:
                return e.body()
        return handler

    def create(params):
        store = store_here()
        item = store.create(session_id=params.get("session_id"), text=params.get("text"),
                            send_at=params.get("send_at"), profile=str(params.get("profile") or ""),
                            chat_id=str(params.get("chat_id") or ""), now=time.time())
        sender.wake()
        return {"item": item}

    def list_(params):
        path = scheduled.queue_path(_active_profile_home())
        store = scheduled.ScheduledStore.open_existing(path)
        if store is None:
            return {"items": []}
        chat = params.get("chat_id") or params.get("session_id")
        if not isinstance(chat, str) or not chat:
            raise scheduled.ScheduleError("invalid", "session_id is required")
        return {"items": store.list(chat=chat, include_recent_sent=params.get("include_recent_sent", True) is not False,
                                    now=time.time())}

    def update(params):
        store = store_here()
        item = owned(store, params)
        updated = store.update(item["id"], text=params.get("text"), send_at=params.get("send_at"), now=time.time())
        sender.wake()
        return {"item": updated}

    def cancel(params):
        store = store_here()
        item = owned(store, params)
        cancelled, now_item = store.cancel(item["id"], now=time.time())
        return {"cancelled": cancelled, "item": now_item}

    def send_now(params):
        """Send now and Try again: sends in this call and answers with the row afterwards."""
        store = store_here()
        item = owned(store, params)
        store.retime_now(item["id"], now=time.time())
        home = _active_profile_home()
        sent = scheduled.send_one(store, item["id"], home=home, root=root, clock=time.time,
                                  deliver_fn=scheduled.deliver, late_ok=True)
        result = sent or store.get(item["id"])
        if result is not None:
            notify(home, result)
        return {"item": result}

    ctx.register_rpc("scheduled.create", answer(create))
    ctx.register_rpc("scheduled.list", answer(list_))
    ctx.register_rpc("scheduled.update", answer(update))
    ctx.register_rpc("scheduled.cancel", answer(cancel))
    ctx.register_rpc("scheduled.send_now", answer(send_now))

    sender.start()
    if hasattr(ctx, "on_unload"):
        ctx.on_unload(sender.stop)


#: This copy's way to reach each bot's viewers, by bot home (``ctx.emit_to_session``).
_SCHEDULED_EMITTERS: dict[str, object] = {}
