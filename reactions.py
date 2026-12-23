"""Bots react too (#559): a small reaction tool, and one note about the user's own reactions.

**The tool.** Hermes has its own ``react_to_message``, but only with ``display.message_reactions`` on,
which is off unless you turn it on in Hermes's desktop app. Without it, the plugin offers
``cedric_react``. It writes through Hermes's own store
(``messages.set_reaction``, ``author="agent"``), so the reaction is Hermes's: any client reads it back
in ``display_metadata.reactions``. The open app hears of it at once on ``plugin.cedric.message.reaction``,
which carries what Hermes's ``message.reaction`` carries.

Which chats: the ones Cedric is showing, meaning a chat that has had a turn sent by Cedric
(``turn_context.is_cedric_turn``) since this gateway started. Hermes builds a chat's tool list once,
without saying who will use it, so a ``check_fn`` can't tell chats apart. Three things do instead:

- the toolset is on for local chats only (``default_platforms``): never Telegram, Discord or cron;
- ``llm_request`` middleware takes the tool off the list the model reads in any chat it isn't for,
  and in any request that already offers ``react_to_message`` (Hermes's own always wins);
- the handler refuses in chats Cedric isn't showing, whatever the model was shown. It doesn't refuse
  over Hermes's own tool: a chat keeps the tool list it started with when the setting changes, so
  only the request says which one the bot has, and both write the same one reaction per message.

A group chat's members and delegated children never get it: Hermes keeps no reactions in groups.

**The note.** Hermes tells a bot about your reaction only from its old terminal sidecar. Here the
next turn of that chat, from any client, carries a short note (``pre_llm_call``). A reaction never
starts a turn. "Once" is Hermes's own ``seen`` flag (``messages.take_unseen_reactions``), so whoever
tells first, Hermes or the plugin, is the only one to. Taken off before the turn, there's nothing to tell;
changed after it was told, the new one is told once.

What was told is kept in ``reactions.db`` until it's certain the bot has it: a turn can fail before
its message is saved, or be rewound (Edit & resend, Retry, ``/undo``) with the note in it. Then the note
is told again, if the reaction is still there. The note carries an id, so the hook finds its copy in the
turn's messages and nothing depends on memory or on the gateway staying up.

``plugins.entries.cedric.settings.reactions: off`` turns both off. Only stdlib and Hermes's public
storage (``persistence_assembly``, ``persistence.conversation.messages``).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import turn_context

logger = logging.getLogger(__name__)

NAME = "cedric_react"
TOOLSET = "cedric_reactions"
#: Hermes's own tool: where it's offered, this one isn't.
NATIVE = "react_to_message"
#: The live event, ``plugin.cedric.message.reaction`` on the wire.
EVENT = "message.reaction"

#: Reactions one note lists; the rest are counted.
MAX_LISTED = 10
#: Characters of each message the note quotes.
SNIPPET = 140
#: Told reactions remembered per chat, and for how long.
MAX_TOLD = 100
KEEP_SECONDS = 30 * 86400
#: Chats remembered as Cedric's.
MAX_CHATS = 1000
#: How far back the tool looks for your message (rows, tool steps included).
MAX_ROWS = 500

#: The first sentence is all a bot reads until it wants the tool (Hermes lists plugin tools by
#: their first 80 characters), so "now and then" is in it.
SCHEMA = {
    "name": NAME,
    "description": (
        "Now and then, react to the user's message with one emoji, like a tapback. "
        "Use it the way a friend would: 😂 for something funny, ❤️ for warmth, 👍 for a plan you like. "
        "Most messages need no reaction, and two in a row is too many. "
        "It never replaces an answer: always write your reply too, even a short one, and if the user "
        "asked for something, do it. Never use it as a status or a receipt, and never mention or "
        "explain it. One reaction per message: another emoji replaces yours, an empty one takes it off."
    ),
    "parameters": {
        "type": "object", "required": ["emoji"], "additionalProperties": False,
        "properties": {
            "emoji": {"type": "string", "description": "One emoji, like ❤️ or 😂. Empty takes yours off."},
            "messages_back": {
                "type": "integer", "minimum": 0,
                "description": "Leave out for the user's latest message. 1 is the one before it, and so on.",
            },
        },
    },
}

#: User rows that are messages someone sent. Hermes also stores machinery as ``role=user``
#: (a finished background job, a hidden wake-up, a card), which the app doesn't draw as yours.
MESSAGE_KINDS = (None, "", "steer")

MARKER = "[Reactions in this chat (note "
_NOTE_ID = re.compile(re.escape(MARKER) + r"([0-9a-f]{8})\)")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS told (
    chat_key    TEXT NOT NULL,
    row_id      INTEGER NOT NULL,
    role        TEXT NOT NULL,
    emoji       TEXT NOT NULL,
    snippet     TEXT NOT NULL,
    note        TEXT NOT NULL,
    turn_id     TEXT NOT NULL,
    carrier     INTEGER,
    confirmed   INTEGER NOT NULL DEFAULT 0,
    told_at     REAL NOT NULL,
    PRIMARY KEY (chat_key, row_id)
);
"""


class Refused(ValueError):
    """Said to the bot as it is."""


# MARK: The tool


def one_emoji(value: Any) -> Optional[str]:
    """The emoji, None for "take it off", or a refusal: a chip holds one emoji, never words."""
    if value is not None and not isinstance(value, str):
        raise Refused("emoji must be one emoji")
    text = (value or "").strip()
    if not text:
        return None
    # What's left when the parts that only dress an emoji are gone: skin tones, "draw as emoji",
    # the keycap ring, flag tags, and whatever a joiner glues on. The joiner is written as an
    # escape: the bare character is invisible, and Hermes's install scan asks about it (#559).
    bare = re.sub("\u200D.", "", re.sub("[︎️⃣\U0001f3fb-\U0001f3ff\U000e0020-\U000e007f]", "", text))
    flag = len(bare) == 2 and all("\U0001f1e6" <= c <= "\U0001f1ff" for c in bare)
    keycap = "⃣" in text and len(bare) == 1
    symbol = len(bare) == 1 and ord(bare) >= 0x203C and not bare.isalnum()
    if len(text) > 16 or not (flag or keycap or symbol):
        raise Refused("emoji must be one emoji, like ❤️ or 😂")
    return text


def _as_wire(reaction) -> dict:
    """A stored reaction the way Hermes puts it on the wire."""
    return {"emoji": reaction.emoji, "author": reaction.author, "at": reaction.at,
            **({"seen": True} if reaction.seen else {})}


def _stored(metadata: Any) -> list[dict]:
    found = metadata.get("reactions") if isinstance(metadata, dict) else None
    return [r for r in found if isinstance(r, dict)] if isinstance(found, list) else []


@contextmanager
def _store(home: Path) -> Iterator[Any]:
    from persistence_assembly import open_persistence, profile_scope

    store = open_persistence(profile_scope(home=home))
    try:
        yield store
    finally:
        store.close()


def _your_message(store, session_id: str, back: int):
    """The user's message ``back`` steps from the newest, photo-only ones included."""
    from persistence.conversation.messages import TranscriptRead

    rows = store.messages.read_transcript(session_id, TranscriptRead(latest=True, limit=MAX_ROWS))
    yours = [r for r in rows if r.role == "user" and r.display_kind in MESSAGE_KINDS and not r.compressed_summary]
    return yours[-1 - back] if back < len(yours) else None


def react(home: Path, session_id: str, args: dict, emit: Callable[[str, dict], Any]) -> dict:
    """Saves the bot's reaction and tells the open chat. Asking for the emoji that's already there
    leaves it: Hermes's own write is a switch, and would take it off."""
    emoji = one_emoji(args.get("emoji"))
    back = args.get("messages_back") or 0
    if isinstance(back, bool) or not isinstance(back, int) or back < 0:
        raise Refused("messages_back must be 0 or more")
    with _store(home) as store:
        row = _your_message(store, session_id, back)
        if row is None:
            raise Refused("There's no message from the user that far back.")
        now = next((str(r.get("emoji") or "") for r in _stored(row.display_metadata) if r.get("author") == "agent"), None)
        if (now or None) == emoji:
            return {"success": True, "changed": False}
        saved = store.messages.set_reaction(session_id, row.id, emoji, author="agent")
    if saved is None:
        raise Refused("That message isn't in this chat any more.")
    emit(session_id, {"row_id": int(row.id), "reactions": [_as_wire(r) for r in saved], "role": "user"})
    return {"success": True, "changed": True}


# MARK: The note


def _parts(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return ""


def snippet_of(content: Any, metadata: Any = None) -> str:
    """What the message says, as the person sees it: a photo turn's stored text also holds the
    photo's path and other plugins' notes, and a card is a block of JSON."""
    asked = metadata.get("typed_ask") if isinstance(metadata, dict) else None
    text = asked if isinstance(asked, str) and asked.strip() else _parts(content)
    photo = re.search(r"\[(?:Image attached at:|screenshot\])", text)
    if photo:
        text = text[: photo.start()]
    text = re.sub(r"```cedric-card.*?(?:```|\Z)", " ", text, flags=re.S)
    folded = " ".join(text.split())
    return folded if len(folded) <= SNIPPET else folded[: SNIPPET - 1].rstrip() + "…"


@dataclass(frozen=True)
class Told:
    """One reaction of the user's: on which message, and the note that carried it."""
    row_id: int
    role: str
    emoji: str
    snippet: str
    note: str = ""
    turn_id: str = ""
    carrier: Optional[int] = None
    confirmed: bool = False


class Ledger:
    """What one bot was told (``<profile home>/plugin-data/cedric/reactions.db``)."""

    _locks: dict[str, threading.Lock] = {}

    def __init__(self, home: Path):
        self.path = Path(home) / "plugin-data" / "cedric" / "reactions.db"
        self._lock = Ledger._locks.setdefault(str(self.path), threading.Lock())

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            fresh = not self.path.exists()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, timeout=5.0)
            try:
                if fresh:
                    os.chmod(self.path, 0o600)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(_SCHEMA)
                yield conn
                conn.commit()
            finally:
                conn.close()

    def told(self, key: str) -> list[Told]:
        if not self.path.is_file():
            return []
        with self._db() as db:
            rows = db.execute("SELECT row_id, role, emoji, snippet, note, turn_id, carrier, confirmed FROM told "
                              "WHERE chat_key = ? ORDER BY row_id", (key,)).fetchall()
        return [Told(*row[:7], confirmed=bool(row[7])) for row in rows]

    def save(self, key: str, entries: list[Told]) -> None:
        now = time.time()
        with self._db() as db:
            db.executemany("INSERT OR REPLACE INTO told VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           [(key, e.row_id, e.role, e.emoji, e.snippet, e.note, e.turn_id, e.carrier,
                             int(e.confirmed), now) for e in entries])
            db.execute("DELETE FROM told WHERE told_at < ?", (now - KEEP_SECONDS,))
            db.execute("DELETE FROM told WHERE chat_key = ? AND rowid NOT IN (SELECT rowid FROM told "
                       "WHERE chat_key = ? ORDER BY told_at DESC, rowid DESC LIMIT ?)", (key, key, MAX_TOLD))

    def forget(self, key: str, row_ids: list[int]) -> None:
        with self._db() as db:
            db.executemany("DELETE FROM told WHERE chat_key = ? AND row_id = ?", [(key, r) for r in row_ids])

    def carried(self, key: str, note: str, carrier: Optional[int]) -> None:
        """The note is in a saved message (``carrier``, once Hermes has given it an id)."""
        with self._db() as db:
            db.execute("UPDATE told SET confirmed = 1, carrier = COALESCE(?, carrier) WHERE chat_key = ? AND note = ?",
                       (carrier, key, note))

    def confirm_turn(self, key: str, turn_id: str) -> None:
        with self._db() as db:
            db.execute("UPDATE told SET confirmed = 1 WHERE chat_key = ? AND turn_id = ?", (key, turn_id))


def notes_in(history: Any) -> dict[str, Optional[int]]:
    """The notes in the turn's messages, each with the row that carries it when Hermes says."""
    found: dict[str, Optional[int]] = {}
    for message in history if isinstance(history, list) else []:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        row_id = message.get("_row_id")
        row_id = row_id if isinstance(row_id, int) and not isinstance(row_id, bool) else None
        for part in (message.get("api_content"), message.get("content")):
            for note in _NOTE_ID.findall(_parts(part)):
                found[note] = row_id or found.get(note)
    return found


def _visibility(store, row_id: int) -> str:
    state = store.messages.message_storage_state(row_id)
    return "gone" if state is None else str(getattr(state.visibility, "value", state.visibility))


def _row(store, row_id: int):
    """One stored message by id, or None."""
    from persistence.conversation.messages import TranscriptRead, TranscriptView

    state = store.messages.message_storage_state(row_id)
    if state is None:
        return None
    rows = store.messages.read_transcript(state.session_id, TranscriptRead(
        view=TranscriptView.ALL, after_id=row_id - 1, limit=1))
    return rows[0] if rows and int(rows[0].id) == row_id else None


def _stands(store, entry: Told) -> bool:
    """Whether the reaction the bot was told about is still on a message the chat shows."""
    if _visibility(store, entry.row_id) in ("gone", "rewound"):
        return False
    row = _row(store, entry.row_id)
    return row is not None and any(r.get("author") == "user" and r.get("emoji") == entry.emoji
                                   for r in _stored(row.display_metadata))


def _lost(store, ledger: Ledger, key: str, history: Any) -> list[Told]:
    """Told reactions whose note never reached the chat, or was rewound out of it."""
    entries = ledger.told(key)
    if not entries:
        return []
    present = notes_in(history)
    for note in {e.note for e in entries} & present.keys():
        ledger.carried(key, note, present[note])
    lost, done = [], []
    for entry in entries:
        if entry.note in present:
            continue
        if entry.carrier is not None:
            # Not in the messages: rewound away, or summed up by a compaction (the bot had it).
            taken_back = _visibility(store, entry.carrier) in ("gone", "rewound")
        else:
            taken_back = not entry.confirmed
        (lost if taken_back and _stands(store, entry) else done).append(entry)
    if done:
        ledger.forget(key, [e.row_id for e in done])
    return lost


def note_text(note: str, entries: list[Told]) -> str:
    lines = [f"{MARKER}{note}). Since you last heard, the user reacted:"]
    for entry in entries[-MAX_LISTED:]:
        whose = "your message" if entry.role == "assistant" else "their own message"
        lines.append(f"- {entry.emoji} to {whose}" + (f': "{entry.snippet}"' if entry.snippet else " (no text, such as a photo)"))
    if len(entries) > MAX_LISTED:
        lines.append(f"- and {len(entries) - MAX_LISTED} earlier")
    return "\n".join(lines) + "\nJust so you know: answer the message above, and don't bring these up unless they matter to it.]"


def chat_key(store, session_id: str) -> str:
    """The chat, across the sessions a compaction splits it into."""
    lineage = store.lineage.resume_lineage_ids(session_id)
    return str(lineage[0]) if lineage else session_id


def context_for(home: Path, session_id: str, turn_id: str, history: Any) -> Optional[str]:
    """This turn's note, or None when there's nothing new."""
    if not session_id:
        return None
    ledger = Ledger(home)
    with _store(home) as store:
        key = chat_key(store, session_id)
        fresh = []
        lost = _lost(store, ledger, key, history)
        for r in store.messages.take_unseen_reactions(session_id):
            if r.emoji:
                row = _row(store, int(r.row_id))
                fresh.append(Told(int(r.row_id), r.role, r.emoji,
                                  snippet_of(row.content if row else r.text, row.display_metadata if row else None)))
    entries = {e.row_id: e for e in [*lost, *fresh]}
    if not entries:
        return None
    note = uuid.uuid4().hex[:8]
    telling = [Told(e.row_id, e.role, e.emoji, e.snippet, note, turn_id) for _, e in sorted(entries.items())]
    try:
        ledger.save(key, telling)
    except (OSError, sqlite3.Error) as e:  # Hermes already counts them as seen: tell them all the same
        logger.warning("cedric: reactions told but not logged: %s", e)
    return note_text(note, telling)


def confirm(home: Path, session_id: str, turn_id: str, history: Any) -> None:
    """The turn finished: the bot has its note, and usually the row that carries it has an id."""
    ledger = Ledger(home)
    if not session_id or not ledger.path.is_file():
        return
    with _store(home) as store:
        key = chat_key(store, session_id)
    open_notes = {e.note for e in ledger.told(key) if e.carrier is None or not e.confirmed}
    if not open_notes:
        return
    if turn_id:
        ledger.confirm_turn(key, turn_id)
    for note, carrier in notes_in(history).items():
        if note in open_notes:
            ledger.carried(key, note, carrier)


# MARK: What the model is shown

_LISTED = re.compile(rf"^- {NAME}(?::[^\n]*)?(?:\n|\Z)", re.M)


def _spec(tool: Any) -> dict:
    """The part of a tool entry with its name and description: Chat Completions and Bedrock nest it."""
    if not isinstance(tool, dict):
        return {}
    for key in ("function", "toolSpec"):
        if isinstance(tool.get(key), dict):
            return tool[key]
    return tool


def _without(tools: list) -> Optional[list]:
    """The tool list without this plugin's tool, or None when it wasn't there. Hermes names plugin
    tools in the text of its search tool; with that search off, each is an entry of its own."""
    kept, changed = [], False
    for tool in tools:
        spec = _spec(tool)
        text = spec.get("description")
        if spec.get("name") == NAME:
            changed = True
            continue
        if isinstance(text, str) and _LISTED.search(text):
            changed = True
            shorter = {**spec, "description": _LISTED.sub("", text)}
            nested = next((k for k in ("function", "toolSpec") if spec is tool.get(k)), None)
            tool = {**tool, nested: shorter} if nested else shorter
        kept.append(tool)
    return kept if changed else None


def _has_native(tools: list) -> bool:
    return any(_spec(t).get("name") == NATIVE
               or re.search(rf"^- {NATIVE}\b", str(_spec(t).get("description") or ""), re.M) for t in tools)


def filtered(request: Any, offered: Callable[[], bool]) -> Optional[dict]:
    """The request without the tool, when this chat isn't offered it. None leaves it as it is."""
    if not isinstance(request, dict):
        return None
    nested = request.get("toolConfig") if isinstance(request.get("toolConfig"), dict) else None  # Bedrock
    tools = nested.get("tools") if nested else request.get("tools")
    if not isinstance(tools, list):
        return None
    kept = _without(tools)
    if kept is None or (offered() and not _has_native(tools)):
        return None
    if nested:
        return {**request, "toolConfig": {**nested, "tools": kept}}
    if kept:
        return {**request, "tools": kept}
    # Providers refuse an empty list, and a tool_choice with no tools.
    return {k: v for k, v in request.items() if k not in ("tools", "tool_choice", "parallel_tool_calls")}


# MARK: Hooks


class Chats:
    """The chats Cedric is showing, by the first session of each (kept through a compaction)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cedric: OrderedDict[tuple[str, str], None] = OrderedDict()

    def add(self, home: Path, key: str) -> None:
        with self._lock:
            self._cedric[(str(home), key)] = None
            self._cedric.move_to_end((str(home), key))
            while len(self._cedric) > MAX_CHATS:
                self._cedric.popitem(last=False)

    def __contains__(self, item: tuple[Path, str]) -> bool:
        with self._lock:
            return (str(item[0]), item[1]) in self._cedric


def register(ctx, home: Callable[[], Path], on: Callable[[], bool]) -> None:
    """The tool, its middleware and the note. *on()*: the ``reactions`` setting."""
    chats = Chats()

    def delegated() -> bool:
        check = getattr(ctx, "in_delegated_child", None)
        return bool(check()) if check else False

    def shown_in_cedric(session_id: str) -> bool:
        here = home()
        if (here, session_id) in chats:
            return True
        with _store(here) as store:  # a compaction moved the chat to a new session mid-turn
            return (here, chat_key(store, session_id)) in chats

    def emit(session_id: str, payload: dict) -> None:
        try:
            ctx.emit_to_session(session_id, EVENT, payload)
        except Exception as e:  # saved: the app reads it with the chat's history
            logger.debug("cedric: reaction not shown live: %s", e)

    def handle(args, session_id="", **kwargs):
        try:
            if not on():
                raise Refused("Reactions are turned off.")
            if not session_id or delegated() or not shown_in_cedric(session_id):
                raise Refused("Reactions only work in a chat open in Cedric.")
            result = react(home(), session_id, args if isinstance(args, dict) else {}, emit)
        except Refused as e:
            result = {"error": str(e)}
        except Exception as e:
            logger.warning("cedric: reaction not saved: %s", e)
            result = {"error": "Couldn't save the reaction. Carry on with your reply."}
        return json.dumps(result, ensure_ascii=False)

    def note_reactions(session_id="", turn_id="", conversation_history=None, platform="", **kwargs):
        try:
            if platform in ("cron", "subagent") or delegated() or turn_context._is_room(ctx, platform or "") or not on():
                return None
            here = home()
            if session_id and turn_context.is_cedric_turn(ctx):
                with _store(here) as store:
                    chats.add(here, chat_key(store, session_id))
            text = context_for(here, session_id or "", str(turn_id or ""), conversation_history)
            return {"context": text} if text else None
        except Exception as e:  # never break a turn over a reaction
            logger.debug("cedric: reactions note skipped: %s", e)
            return None

    def confirm_note(session_id="", turn_id="", conversation_history=None, **kwargs):
        try:
            if not delegated():
                confirm(home(), session_id or "", str(turn_id or ""), conversation_history)
        except Exception as e:
            logger.debug("cedric: reactions note not confirmed: %s", e)

    def hide_tool(request=None, session_id="", **kwargs):
        def offered() -> bool:
            return bool(session_id) and on() and not delegated() and shown_in_cedric(session_id)

        try:
            changed = filtered(request, offered)
        except Exception as e:  # the handler still refuses where it isn't offered
            logger.debug("cedric: tool list left as it was: %s", e)
            return None
        return {"request": changed, "source": "cedric"} if changed is not None else None

    if hasattr(ctx, "register_hook"):
        ctx.register_hook("pre_llm_call", note_reactions)
        ctx.register_hook("post_llm_call", confirm_note)
    # Without the middleware every local chat would be offered the tool: no middleware, no tool.
    if hasattr(ctx, "register_tool") and hasattr(ctx, "register_middleware") and hasattr(ctx, "emit_to_session"):
        ctx.register_middleware("llm_request", hide_tool)
        ctx.register_tool(name=NAME, toolset=TOOLSET, schema=SCHEMA, handler=handle, emoji="💛",
                          default_platforms=("cli",))
