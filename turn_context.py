"""Hidden per-turn context for turns sent from the Cedric app (#311).

Hermes's ``pre_llm_call`` hook may return ``{"context": "..."}``. Hermes adds it to the user's
message for the model only (``agent/turn_context.py`` ``_collect_pre_llm_call_context``): a text
turn keeps it in the ``api_content`` sidecar, so the stored row and ``session.transcript`` stay
what the person typed. Other plugins' notes come in the same message, joined in the order the
plugins registered, so this note says plainly that it wins inside Cedric.

Which turns: only those whose submitting connection announced itself as Cedric. The app sends
``client.capabilities {client: {name: "cedric", kind: "mobile"}}`` on connect, and Hermes stamps
that label on each turn the connection submits; ``hermes_cli.plugin_session.turn_client()`` (public
plugin API on 0.23.6 and 1.0.0) reads it back. Telegram, Discord, cron, webhooks, the Desktop and
other clients' turns have no label or another one, so they never get this note. The label is a
name the client chose, not a sign-in: it only decides whether to add a hint, never grants anything.

Read through the plugin's own context (``ctx.turn_client()``, ``ctx.session_source()``, on
``PluginContext`` in 0.23.6 and 1.0.0, #364), not the module functions: the same answer in the
gateway, and under ``plugins.isolation: host`` the context asks the gateway, where the module
functions always answer ``None``. A context without them (a stand-in) falls back to the module.

Group chats: a room member's turn is run by Hermes's room driver, so it has no client label. Its
session is Hermes's own room plumbing: source ``bot_room`` (the hook's ``platform``, and the public
``session_source()``), titled ``Group: <room_id>`` (``tui_gateway/hosted_room_driver.py``
``room_session_title``, 0.23.6 and 1.0.0). Cedric mints every room it makes as ``cedric-<uuid>``
(CedricKit ``GroupCreateRequest.newRoomID``), so a ``bot_room`` session titled
``Group: cedric-…`` is a room Cedric made. Those turns get ``GROUP_CONTEXT``: Cedric's group
screen draws card blocks as Bot Chat does (#316), so it allows them with the same short rule. The
title is read once per session through Hermes's public storage reader and remembered.

``plugins.entries.cedric.settings.turn_context: off`` turns it off.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: Hermes's source for a room member's session, and the title prefix of a room Cedric made.
ROOM_SOURCE = "bot_room"
CEDRIC_ROOM_TITLE = "Group: cedric-"

#: The name the app announces on ``client.capabilities`` (CedricKit ``GatewayClient.clientLabel``).
CLIENT_NAME = "cedric"

#: The card types the ``cards`` feature draws (``skills/cards/SKILL.md``, the app's ``CardKind``).
CARD_TYPES = ("weather", "link", "event", "email", "checklist", "shipment", "choice", "place")

#: What the model gets on a Cedric turn. Kept short: it rides every Cedric turn, and each turn's
#: copy stays in the history Hermes replays until the chat is compacted.
#: Said only while handoff review is on (``settings.handoff_review``): Cedric's card is the
#: review step, so it isn't there when review is off.
REVIEW_CLAUSE = " (Cedric shows its own review card)"

CONTEXT = (
    "[Cedric: you're replying in Cedric, the user's iPhone app. Keep replies short. "
    f"Cedric draws cards ({', '.join(CARD_TYPES)}): after a sentence, add a ```cedric-card``` block, "
    'one JSON line like {"type":"email","v":1,"title":"…","text":"…","data":{"to":"…","subject":"…","body":"…"}}. '
    "An email draft is always an email card; send only after they tap Send or say so. Other apps' cards and reviews don't show here. "
    f"To message another bot, call message_agent{REVIEW_CLAUSE}; never say a card "
    "shows before that call. Details: cedric:cards skill.]"
)

#: A group turn's note (#316): the group screen draws cards too, so the chat note's card rule,
#: without its handoff and email lines (a room has no ``message_agent`` review card).
GROUP_CONTEXT = (
    "[Cedric: you're in a group chat in Cedric, the user's iPhone app. Keep replies short. "
    f"Cedric draws cards ({', '.join(CARD_TYPES)}): after a sentence, add a ```cedric-card``` block, "
    'one JSON line like {"type":"weather","v":1,"title":"…","text":"…","data":{…}}. '
    "Other apps' cards and reviews don't show here. Details: cedric:cards skill.]"
)


def _ask(ctx, name: str):
    """``ctx.<name>()``, else ``hermes_cli.plugin_session.<name>()``. Raises when neither answers."""
    reader = getattr(ctx, name, None)
    if reader is None:  # the published names only (1.0's plugin_api.json), not the whole module
        from hermes_cli.plugin_session import session_source, turn_client

        reader = {"turn_client": turn_client, "session_source": session_source}[name]
    return reader()


def is_cedric_turn(ctx=None) -> bool:
    """Whether the running turn was sent by a Cedric connection (see the module docstring)."""
    try:
        client = _ask(ctx, "turn_client")
    except Exception as e:  # no gateway in this process
        logger.debug("cedric: no turn client: %s", e)
        return False
    return isinstance(client, dict) and client.get("name") == CLIENT_NAME


def _is_room(ctx, platform: str) -> bool:
    """Room plumbing: the hook's ``platform``, else the session's launch label."""
    if platform == ROOM_SOURCE:
        return True
    try:
        return _ask(ctx, "session_source") == ROOM_SOURCE
    except Exception:
        return False


_room_titles: dict[str, bool] = {}


def _session_title(session_id: str) -> str:
    from hermes_constants import get_hermes_home
    from persistence_assembly import open_persistence_reader

    with open_persistence_reader(get_hermes_home(), patience_s=1.0) as store:
        record = store.sessions.get(session_id)
    return str(getattr(record, "title", "") or "") if record is not None else ""


def is_cedric_room(session_id: str) -> bool:
    """Whether a room session (``_is_room``) is one Cedric made (see the module docstring)."""
    if not session_id:
        return False
    if session_id not in _room_titles:
        try:
            title = _session_title(session_id)
        except Exception as e:  # a busy store: try again next turn
            logger.debug("cedric: no title for room session %s: %s", session_id, e)
            return False
        if not title:  # no row yet: ask again next turn, don't remember a "no"
            return False
        _room_titles[session_id] = title.startswith(CEDRIC_ROOM_TITLE)
    return _room_titles[session_id]


def context_for(session_id: str = "", platform: str = "", review=lambda: True, ctx=None) -> str | None:
    """The note for this turn: ``GROUP_CONTEXT`` for a member turn in a room Cedric made (a room
    turn never gets the chat note: no ``message_agent`` review card in a room), ``CONTEXT`` for a
    Cedric chat, else ``None``. *review()*: whether handoff review is on. *ctx*: the plugin's
    context, for the turn's client and the session's source."""
    if _is_room(ctx, platform):
        return GROUP_CONTEXT if is_cedric_room(session_id) else None
    if is_cedric_turn(ctx):
        return CONTEXT if review() else CONTEXT.replace(REVIEW_CLAUSE, "")
    return None


def pre_llm_call(on, session_id: str = "", platform: str = "", review=lambda: True, ctx=None, **kwargs):
    """The hook body: the note for a Cedric turn when ``on()`` says the setting allows it."""
    try:
        # Settings are read only for Cedric's turns: other clients' turns cost a contextvar read.
        context = context_for(session_id or "", platform or "", review, ctx)
        return {"context": context} if context and on() else None
    except Exception as e:  # never break a turn over a hint
        logger.debug("cedric: turn context skipped: %s", e)
        return None
