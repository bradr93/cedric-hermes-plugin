"""Pinned messages (#398): the app's pinned bar, kept per chat here, and told to the bot.

Hermes can't pin a single message, so the plugin keeps each chat's pins in the bot's own plugin
data folder (``pins.db``, beside ``made.db``) and adds them to the bot's context on every turn of
that chat (``pre_llm_call``), wherever the turn came from (Cedric, Telegram, a scheduled send).

Which chat: the app names the chat by its Hermes session. Pins are kept under the chat's **key**,
so they survive what Hermes does to a session over time:

- a compaction that rotates to a new segment: the key is the lineage root
  (``lineage.resume_lineage_ids(id)[0]``), the first segment of a compression chain;
- New topic (``session.mutate reset``): Hermes starts a child session marked ``_reset_from``
  its parent, and the chat keeps its id; the key follows ``reset_from`` back to the chat.

A branch or a delegate is its own chat: no pins carried over.

Which messages: a pin names a Hermes ``row_id``. A row a rewind took back (Edit & resend, Retry,
``/undo``: ``RowVisibility.REWOUND``) or one that no longer exists is gone: ``list`` drops it, and
the bot is never told about it. A row a compaction archived is still shown in the chat, so it
stays pinned.

What the bot is told: a short block, only when the chat's pins changed since the bot was last
told (or that copy left its context: a rewind, a compaction, a new topic). The block carries a
digest of the pins, and the hook looks for it in the turn's messages, so nothing is remembered in
memory and a gateway restart changes nothing.

Bounds: ``MAX_PINS`` per chat, ``MAX_SNIPPET`` characters per pin, so the block stays far below
Hermes's hook spill size.

Only stdlib and the public storage reader (``persistence_assembly.open_persistence_reader``).
"""
from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

logger = logging.getLogger(__name__)

#: Pins one chat can hold; the app says so before a 21st.
MAX_PINS = 20
#: Characters kept of a pinned message: the bar shows one line, the sheet two, the bot the start.
MAX_SNIPPET = 500
#: Characters of each pin the bot is told (the block rides a user message until compaction).
CONTEXT_SNIPPET = 140
#: The block's first words: the hook finds the copy the bot already has by them.
MARKER = "[Pinned messages in this chat"
CLEARED = "[Pinned messages in this chat: none now. Earlier pins were removed.]"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pins (
    chat_key    TEXT NOT NULL,
    row_id      INTEGER NOT NULL,
    role        TEXT NOT NULL,
    snippet     TEXT NOT NULL,
    pinned_at   REAL NOT NULL,
    PRIMARY KEY (chat_key, row_id)
);
CREATE INDEX IF NOT EXISTS pins_newest ON pins(chat_key, pinned_at DESC);
CREATE TABLE IF NOT EXISTS told (
    chat_key    TEXT PRIMARY KEY,
    digest      TEXT NOT NULL
);
"""


class PinError(ValueError):
    """A refusal the app shows as it is: plain words, no codes."""


@dataclass(frozen=True)
class Pin:
    row_id: int
    role: str
    snippet: str
    pinned_at: float

    def as_dict(self) -> dict:
        return {"row_id": self.row_id, "role": self.role, "snippet": self.snippet, "pinned_at": self.pinned_at}


def snippet_of(text: str) -> str:
    """The stored excerpt: whitespace folded, at most ``MAX_SNIPPET`` characters."""
    folded = " ".join(str(text or "").split())
    return folded if len(folded) <= MAX_SNIPPET else folded[: MAX_SNIPPET - 1].rstrip() + "…"


class PinStore:
    """One bot's pins (``<profile home>/plugin-data/cedric/pins.db``)."""

    _locks: dict[str, threading.Lock] = {}

    def __init__(self, folder: Path):
        self.path = Path(folder) / "pins.db"
        self._lock = PinStore._locks.setdefault(str(self.path), threading.Lock())

    @classmethod
    def open_existing(cls, folder: Path) -> Optional["PinStore"]:
        """The store if this bot ever pinned anything, else None (the hook's cheap exit)."""
        store = cls(folder)
        return store if store.path.is_file() else None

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
                conn.execute("PRAGMA busy_timeout=5000")
                conn.executescript(_SCHEMA)
                yield conn
                conn.commit()
            finally:
                conn.close()

    def pins(self, key: str) -> list[Pin]:
        with self._db() as db:
            rows = db.execute("SELECT row_id, role, snippet, pinned_at FROM pins WHERE chat_key = ? "
                              "ORDER BY pinned_at DESC, row_id DESC", (key,)).fetchall()
        return [Pin(int(r[0]), str(r[1]), str(r[2]), float(r[3])) for r in rows]

    def add(self, key: str, row_id: int, role: str, snippet: str, now: Optional[float] = None) -> Pin:
        """Pins the row; pinning it again keeps its first time. Refuses a 21st."""
        with self._db() as db:
            found = db.execute("SELECT row_id, role, snippet, pinned_at FROM pins WHERE chat_key = ? AND row_id = ?",
                               (key, row_id)).fetchone()
            if found:
                return Pin(int(found[0]), str(found[1]), str(found[2]), float(found[3]))
            count = db.execute("SELECT COUNT(*) FROM pins WHERE chat_key = ?", (key,)).fetchone()[0]
            if count >= MAX_PINS:
                raise PinError(f"This chat already has {MAX_PINS} pins. Unpin one first.")
            pin = Pin(row_id, role, snippet_of(snippet), time.time() if now is None else now)
            db.execute("INSERT INTO pins(chat_key, row_id, role, snippet, pinned_at) VALUES (?, ?, ?, ?, ?)",
                       (key, pin.row_id, pin.role, pin.snippet, pin.pinned_at))
            return pin

    def remove(self, key: str, row_ids: list[int]) -> int:
        if not row_ids:
            return 0
        with self._db() as db:
            removed = 0
            for row_id in row_ids:
                removed += db.execute("DELETE FROM pins WHERE chat_key = ? AND row_id = ?", (key, row_id)).rowcount
            return removed

    def count(self, key: str) -> int:
        with self._db() as db:
            return int(db.execute("SELECT COUNT(*) FROM pins WHERE chat_key = ?", (key,)).fetchone()[0])

    def told(self, key: str) -> Optional[str]:
        """The digest of the pins the bot was last told about in this chat (None: never)."""
        with self._db() as db:
            row = db.execute("SELECT digest FROM told WHERE chat_key = ?", (key,)).fetchone()
        return str(row[0]) if row else None

    def mark_told(self, key: str, digest: str) -> None:
        with self._db() as db:
            db.execute("INSERT INTO told(chat_key, digest) VALUES (?, ?) "
                       "ON CONFLICT(chat_key) DO UPDATE SET digest = excluded.digest", (key, digest))


# MARK: Hermes's storage (read only)


def _session_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise PinError("session_id is required")
    return value.strip()


def _row_id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PinError("row_id must be a message's id")
    return value


def chat_key(store, session_id: str) -> str:
    """The chat a session belongs to: its compression lineage's root, then back through any New
    topic reset (``reset_from``) to the chat it restarted. Unknown ids are their own key."""
    seen: set[str] = set()
    current = session_id
    for _ in range(32):
        if current in seen:
            break
        seen.add(current)
        try:
            lineage = store.lineage.resume_lineage_ids(current)
        except Exception:
            lineage = ()
        root = str(lineage[0]) if lineage else current
        try:
            record = store.sessions.get(root)
        except Exception:
            record = None
        parent = getattr(record, "reset_from", None) if record is not None else None
        if not parent or parent == root:
            return root
        current = str(parent)
    return current


def _visible(store, key: str, row_id: int) -> Optional[str]:
    """The row's role while the chat still shows it, else None (rewound, gone, another chat's)."""
    try:
        state = store.messages.message_storage_state(row_id)
    except Exception:
        return None
    if state is None:
        return None
    visibility = getattr(getattr(state, "visibility", None), "value", "")
    if visibility == "rewound" or getattr(state, "superseded", False):
        return None
    owner = str(getattr(state, "session_id", "") or "")
    if not owner or chat_key(store, owner) != key:
        return None
    try:
        role = store.messages.message_role(owner, row_id)
    except Exception:
        return None
    return role if role in ("user", "assistant") else None


@contextmanager
def _reader(home: Path) -> Iterator[Any]:
    from persistence_assembly import open_persistence_reader

    with open_persistence_reader(home, patience_s=1.0) as store:
        yield store


def _pruned(store, pins: PinStore, key: str) -> list[Pin]:
    """The chat's pins whose messages it still shows; the rest are forgotten."""
    kept, gone = [], []
    for pin in pins.pins(key):
        (kept if _visible(store, key, pin.row_id) else gone).append(pin)
    if gone:
        pins.remove(key, [p.row_id for p in gone])
    return kept


# MARK: RPCs (``plugin.cedric.pins.*``)


def _folder(home: Path) -> Path:
    return home / "plugin-data" / "cedric"


def list_pins(home: Path, params: dict, reader: Callable = _reader) -> dict:
    """``{session_id}`` → ``{chat, pins: [{row_id, role, snippet, pinned_at}], max}``, newest first,
    without pins whose messages are gone (rewound or deleted)."""
    session_id = _session_id(params.get("session_id"))
    store = PinStore.open_existing(_folder(home))
    with reader(home) as hermes:
        key = chat_key(hermes, session_id)
        listed = _pruned(hermes, store, key) if store else []
    return {"chat": key, "pins": [p.as_dict() for p in listed], "max": MAX_PINS}


def add_pin(home: Path, params: dict, reader: Callable = _reader) -> dict:
    """``{session_id, row_id, snippet}`` → ``{pin, count, chat}``. The row must be a message this
    chat still shows; its role comes from Hermes, not the app. ``snippet`` is the message's text as
    the app shows it (the bar's line, and what the bot is told)."""
    session_id = _session_id(params.get("session_id"))
    row_id = _row_id(params.get("row_id"))
    snippet = params.get("snippet")
    if not isinstance(snippet, str) or not snippet.strip():
        raise PinError("snippet must be the message's text")
    pins = PinStore(_folder(home))
    with reader(home) as hermes:
        key = chat_key(hermes, session_id)
        role = _visible(hermes, key, row_id)
        if role is None:
            raise PinError("That message isn't in this chat any more.")
        pin = pins.add(key, row_id, role, snippet)
    return {"pin": pin.as_dict(), "count": pins.count(key), "chat": key}


def remove_pin(home: Path, params: dict, reader: Callable = _reader) -> dict:
    """``{session_id, row_id}`` → ``{removed, count, chat}``. Unpinning one that isn't pinned is fine."""
    session_id = _session_id(params.get("session_id"))
    row_id = _row_id(params.get("row_id"))
    store = PinStore.open_existing(_folder(home))
    with reader(home) as hermes:
        key = chat_key(hermes, session_id)
    if store is None:
        return {"removed": False, "count": 0, "chat": key}
    removed = store.remove(key, [row_id]) > 0
    return {"removed": removed, "count": store.count(key), "chat": key}


# MARK: Context (``pre_llm_call``)


def digest(pins: list[Pin]) -> str:
    text = "\n".join(f"{p.row_id}:{p.role}:{p.snippet}" for p in sorted(pins, key=lambda p: p.row_id))
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def block(pins: list[Pin]) -> str:
    """What the bot is told: newest first, each pin's start."""
    lines = [f"{MARKER} (pins {digest(pins)}). The user pinned these to keep them in mind:"]
    for pin in pins:
        who = "you" if pin.role == "assistant" else "the user"
        text = pin.snippet if len(pin.snippet) <= CONTEXT_SNIPPET else pin.snippet[: CONTEXT_SNIPPET - 1].rstrip() + "…"
        lines.append(f"- from {who}: {text}")
    return "\n".join(lines) + "]"


def _text(message: Any) -> str:
    if not isinstance(message, dict):
        return ""
    parts = [message.get("api_content"), message.get("content")]
    out = []
    for part in parts:
        if isinstance(part, str):
            out.append(part)
        elif isinstance(part, list):
            out.extend(str(p.get("text", "")) for p in part if isinstance(p, dict))
    return "\n".join(out)


def _last_told(history: Any) -> Optional[str]:
    """The digest of the newest pin block still in the turn's messages ("" for the cleared note),
    None when none is left (never told, or rewound, compacted or reset away)."""
    if not isinstance(history, list):
        return None
    for message in reversed(history):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        text = _text(message)
        at = text.rfind(MARKER)
        if at < 0:
            continue
        if text.startswith(CLEARED, at):
            return ""
        tail = text[at + len(MARKER):]
        if tail.startswith(" (pins ") and len(tail) >= 19:
            return tail[7:19]
        return None
    return None


def context_for(home: Path, session_id: str, history: Any, reader: Callable = _reader) -> Optional[str]:
    """The block for this turn, or None. Cheap when the bot has never pinned anything."""
    if not session_id:
        return None
    store = PinStore.open_existing(_folder(home))
    if store is None:
        return None
    with reader(home) as hermes:
        key = chat_key(hermes, session_id)
        if not store.pins(key) and store.told(key) is None:
            return None
        pins = _pruned(hermes, store, key)
    current = digest(pins) if pins else ""
    previous = store.told(key)
    in_context = _last_told(history)
    if not pins:
        # Tell the bot once that the pins it saw are gone, while it still has them in context.
        if previous and in_context not in (None, ""):
            store.mark_told(key, "")
            return CLEARED
        return None
    if in_context == current:
        return None
    store.mark_told(key, current)
    return block(pins)


def pre_llm_call(home_fn: Callable[[], Path], session_id: str = "", conversation_history=None, **kwargs):
    try:
        text = context_for(home_fn(), session_id or "", conversation_history)
        return {"context": text} if text else None
    except Exception as e:  # never break a turn over pins
        logger.debug("cedric: pins context skipped: %s", e)
        return None
