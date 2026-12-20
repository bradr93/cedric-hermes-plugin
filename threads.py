"""Threads on a message (#508): which Hermes branch is the thread of which message.

Hermes branches a chat (``session.mutate {operation: "branch"}``) but has no "thread on message
X": the link is Cedric's, kept here per bot (``threads.db``, beside ``pins.db``), so every device
shows the same replies line under the same message. The thread itself is an ordinary Hermes
session: its messages, runs and compactions are Hermes's.

What a link holds:

- the chat (``pins.chat_key``: lineage root, back through New topic) and the source message's
  ``row_id`` there;
- the thread's session (its own lineage root) and its **boundary**: the thread's newest row when
  it was linked. A branch copies the chat into new rows (all above the parent's newest), so rows
  after the boundary are the thread's replies;
- a copy of the source's text (``MAX_SOURCE``), so a thread whose message a Retry or Edit & resend
  replaced still shows what it was about (TH8).

The replies line counts messages, like Slack (#508): your messages and the bot's answers after
the boundary. Not the bot's lines before a tool (step lines), tool calls, tool results, hidden or
failed-turn rows, or a compaction's summary. Hermes's ``display_count`` counts every shown row,
tools included (a 4-tool turn is 8 of them), so it isn't used; ``base_count`` (``display_count``
at link time) is still written for older plugins reading the same ``threads.db``. Each thread
also carries its newest such message as ``last_reply: {role, snippet}`` (null with no replies):
the card under the source previews it (0.9.2; an older plugin's card shows the count alone).

The app links a thread right after Hermes branches it and before its first message goes. Linking the same thread again answers the link it
already has (a retried Send). One thread per message: a second one is refused.

Checked on both pins with ``Tools/e2e/capture-threads.py``; see ``docs/research/threads.md``.

Only stdlib, the public storage reader and ``pins`` helpers.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import pins as _pins

#: Characters kept of the source message (the sheet shows 3 lines; TH8 shows the saved copy).
MAX_SOURCE = 2000
#: Threads one chat can hold (bounds ``list``'s work: one reply read and one record read each).
MAX_THREADS = 200

_SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    thread_key  TEXT PRIMARY KEY,
    chat_key    TEXT NOT NULL,
    row_id      INTEGER NOT NULL,
    role        TEXT NOT NULL,
    snippet     TEXT NOT NULL,
    boundary    INTEGER NOT NULL,
    base_count  INTEGER NOT NULL,
    created_at  REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS threads_source ON threads(chat_key, row_id);
"""


class ThreadError(ValueError):
    """A refusal the app shows as it is: plain words, no codes."""


@dataclass(frozen=True)
class Link:
    thread_key: str
    chat_key: str
    row_id: int
    role: str
    snippet: str
    boundary: int
    base_count: int
    created_at: float


def source_of(text: str) -> str:
    """The saved copy: line breaks kept (the sheet shows lines), at most ``MAX_SOURCE`` characters."""
    kept = str(text or "").strip()
    return kept if len(kept) <= MAX_SOURCE else kept[: MAX_SOURCE - 1].rstrip() + "…"


class ThreadStore:
    """One bot's links (``<profile home>/plugin-data/cedric/threads.db``)."""

    _locks: dict[str, threading.Lock] = {}

    def __init__(self, folder: Path):
        self.path = Path(folder) / "threads.db"
        self._lock = ThreadStore._locks.setdefault(str(self.path), threading.Lock())

    @classmethod
    def open_existing(cls, folder: Path) -> Optional["ThreadStore"]:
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

    _COLUMNS = "thread_key, chat_key, row_id, role, snippet, boundary, base_count, created_at"

    @staticmethod
    def _link(row) -> Link:
        return Link(str(row[0]), str(row[1]), int(row[2]), str(row[3]), str(row[4]), int(row[5]), int(row[6]),
                    float(row[7]))

    def links(self, chat_key: str) -> list[Link]:
        with self._db() as db:
            rows = db.execute(f"SELECT {self._COLUMNS} FROM threads WHERE chat_key = ? ORDER BY created_at, row_id",
                              (chat_key,)).fetchall()
        return [self._link(r) for r in rows]

    def get(self, thread_key: str) -> Optional[Link]:
        with self._db() as db:
            row = db.execute(f"SELECT {self._COLUMNS} FROM threads WHERE thread_key = ?", (thread_key,)).fetchone()
        return self._link(row) if row else None

    def add(self, link: Link) -> Link:
        """Stores the link. The same thread again answers the stored one; another thread on the
        same message, or a chat already holding ``MAX_THREADS``, is refused."""
        with self._db() as db:
            found = db.execute(f"SELECT {self._COLUMNS} FROM threads WHERE thread_key = ?",
                               (link.thread_key,)).fetchone()
            if found:
                return self._link(found)
            taken = db.execute("SELECT thread_key FROM threads WHERE chat_key = ? AND row_id = ?",
                               (link.chat_key, link.row_id)).fetchone()
            if taken:
                raise ThreadError("That message already has a thread.")
            count = db.execute("SELECT COUNT(*) FROM threads WHERE chat_key = ?", (link.chat_key,)).fetchone()[0]
            if count >= MAX_THREADS:
                raise ThreadError(f"This chat already has {MAX_THREADS} threads.")
            db.execute(f"INSERT INTO threads({self._COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (link.thread_key, link.chat_key, link.row_id, link.role, link.snippet, link.boundary,
                        link.base_count, link.created_at))
            return link

    def remove(self, thread_keys: list[str]) -> int:
        if not thread_keys:
            return 0
        with self._db() as db:
            return sum(db.execute("DELETE FROM threads WHERE thread_key = ?", (k,)).rowcount for k in thread_keys)


# MARK: Hermes's storage (read only)


def _session_id(value: Any, name: str = "session_id") -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ThreadError(f"{name} is required")
    return value.strip()


def _row_id(value: Any, name: str = "row_id") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ThreadError(f"{name} must be a message's id")
    return value


def _lineage(store, session_id: str) -> tuple[str, str]:
    """(root, tip) of the session's compression chain: the key, and where its rows are now."""
    try:
        ids = tuple(store.lineage.resume_lineage_ids(session_id))
    except Exception:
        ids = ()
    if not ids:
        return session_id, session_id
    return str(ids[0]), str(ids[-1])


def _record(store, session_id: str):
    try:
        return store.sessions.get(session_id)
    except Exception:
        return None


def _owner(store, row_id: int) -> Optional[str]:
    try:
        state = store.messages.message_storage_state(row_id)
    except Exception:
        return None
    if state is None:
        return None
    return str(getattr(state, "session_id", "") or "") or None


def _count(store, session_id: str) -> int:
    """``display_count`` at link time: kept in ``base_count`` for older plugins, never shown."""
    try:
        return int(store.messages.display_count(session_id))
    except Exception:
        return 0


#: Rows the app never draws (``Transcript.hiddenKinds``).
HIDDEN_KINDS = frozenset({"hidden", "failed_turn"})
#: Rows per display page read back from the thread's newest end.
REPLY_PAGE = 200


def _has_text(content: Any) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):  # a photo or file turn's parts
        return any(isinstance(p, dict) and (p.get("type") not in (None, "text") or str(p.get("text") or "").strip())
                   for p in content)
    return content is not None and content != {}


def _transcript_read(**fields):
    from persistence.conversation.messages import TranscriptRead, TranscriptView

    return TranscriptRead(view=TranscriptView.DISPLAY, **fields)


def _rows_after(store, session_id: str, boundary: int, lineage: bool) -> list:
    """The thread's display rows after ``boundary``, oldest first, read back from the newest end a
    page at a time, so the read grows with the replies, not with the copied chat. A display read
    keeps a compaction's archived originals under their own ids, so a compacted thread's copied
    chat still sits at or below the boundary and its replies above it."""
    rows: list = []
    offset = 0
    while True:
        page = list(store.messages.read_transcript(
            session_id, _transcript_read(latest=True, limit=REPLY_PAGE, offset=offset, include_lineage=lineage)))
        rows[:0] = [row for row in page if int(row.id) > boundary]
        if len(page) < REPLY_PAGE or any(int(row.id) <= boundary for row in page):
            return rows
        offset += REPLY_PAGE


def is_reply(row, following) -> bool:
    """A message the thread shows (the app's ``Transcript.record`` and ``stepLines``): yours, or the
    bot's answer. Not a tool row, a tool call, the bot's line before a tool, or a summary."""
    role = getattr(row, "role", None)
    if role not in ("user", "assistant") or getattr(row, "compressed_summary", False):
        return False
    if getattr(row, "display_kind", None) in HIDDEN_KINDS or not _has_text(getattr(row, "content", None)):
        return False
    if role == "assistant" and (getattr(row, "tool_calls", None)
                                or getattr(following, "role", None) == "tool"):
        return False
    return True


def _text_of(content: Any) -> str:
    """A reply's words: the text, or a photo or file turn's text parts ("" when it has none)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content
                         if isinstance(p, dict) and p.get("type") in (None, "text")).strip()
    return ""


def _replies(store, link: Link, root: str, tip: str) -> tuple[int, Optional[dict]]:
    """The reply count and the newest reply (``{role, snippet}``, the card's preview), from one
    read. The newest is the last row ``is_reply`` counts, so the preview never shows a tool row or
    a step line; its snippet is trimmed like the source's (``source_of``), "" for a photo alone."""
    try:
        rows = _rows_after(store, tip, link.boundary, lineage=tip != root)
    except Exception:
        return 0, None
    shown = [row for row, following in zip(rows, rows[1:] + [None]) if is_reply(row, following)]
    if not shown:
        return 0, None
    newest = shown[-1]
    return len(shown), {"role": str(newest.role), "snippet": source_of(_text_of(getattr(newest, "content", None)))}


def _state(store, link: Link) -> Optional[dict]:
    """What the app shows for a link, or None when the thread's session is gone."""
    root, tip = _lineage(store, link.thread_key)
    record = _record(store, tip) or _record(store, root)
    if record is None:
        return None
    replies, last_reply = _replies(store, link, root, tip)
    last = getattr(record, "last_activity_at", None)
    return {
        "thread_session_id": tip,
        "row_id": link.row_id,
        "role": link.role,
        "snippet": link.snippet,
        "boundary_row_id": link.boundary,
        "created_at": link.created_at,
        "replies": replies,
        "last_reply_at": float(last) if replies and last else None,
        "last_reply": last_reply,
        "source_gone": _pins._visible(store, link.chat_key, link.row_id) is None,
    }


# MARK: RPCs (``plugin.cedric.threads.*``)


def _folder(home: Path) -> Path:
    return home / "plugin-data" / "cedric"


def link_thread(home: Path, params: dict, reader: Callable = _pins._reader, now: Optional[float] = None) -> dict:
    """``{session_id, thread_session_id, row_id, snippet, boundary_row_id}`` → ``{thread, chat}``.

    ``session_id`` is the chat the thread was branched from, ``row_id`` the message it's on (a
    message that chat still shows; its role comes from Hermes), ``boundary_row_id`` the thread's
    newest row before its first reply. The thread must be a Hermes branch of that chat."""
    session_id = _session_id(params.get("session_id"))
    thread_id = _session_id(params.get("thread_session_id"), "thread_session_id")
    row_id = _row_id(params.get("row_id"))
    boundary = _row_id(params.get("boundary_row_id"), "boundary_row_id")
    snippet = params.get("snippet")
    if not isinstance(snippet, str) or not snippet.strip():
        raise ThreadError("snippet must be the message's text")
    threads = ThreadStore(_folder(home))
    with reader(home) as hermes:
        key = _pins.chat_key(hermes, session_id)
        thread_key, _ = _lineage(hermes, thread_id)
        existing = threads.get(thread_key)
        if existing is None:
            record = _record(hermes, thread_key)
            parent = getattr(record, "branched_from", None) if record is not None else None
            if not parent or _pins.chat_key(hermes, str(parent)) != key:
                raise ThreadError("That thread isn't a branch of this chat.")
            if _owner(hermes, boundary) != thread_key:
                raise ThreadError("boundary_row_id must be the thread's own message")
            role = _pins._visible(hermes, key, row_id)
            if role is None:
                raise ThreadError("That message isn't in this chat any more.")
            existing = threads.add(Link(thread_key, key, row_id, role, source_of(snippet), boundary,
                                        _count(hermes, thread_key), time.time() if now is None else now))
        elif existing.chat_key != key:
            raise ThreadError("That thread belongs to another chat.")
        state = _state(hermes, existing)
    return {"thread": state, "chat": key}


def list_threads(home: Path, params: dict, reader: Callable = _pins._reader) -> dict:
    """``{session_id}`` → ``{chat, threads: [...]}`` oldest first. A thread whose session Hermes
    no longer has is forgotten; one whose message is gone stays, marked ``source_gone``."""
    session_id = _session_id(params.get("session_id"))
    store = ThreadStore.open_existing(_folder(home))
    out: list[dict] = []
    with reader(home) as hermes:
        key = _pins.chat_key(hermes, session_id)
        if store is not None:
            gone = []
            for link in store.links(key):
                state = _state(hermes, link)
                (out.append(state) if state else gone.append(link.thread_key))
            store.remove(gone)
    return {"chat": key, "threads": out}


def get_thread(home: Path, params: dict, reader: Callable = _pins._reader) -> dict:
    """``{thread_session_id}`` → ``{thread, chat}``, or ``{thread: null}`` for a session that isn't
    a linked thread (an ordinary chat or a ``/branch`` from another app)."""
    thread_id = _session_id(params.get("thread_session_id"), "thread_session_id")
    store = ThreadStore.open_existing(_folder(home))
    with reader(home) as hermes:
        thread_key, _ = _lineage(hermes, thread_id)
        link = store.get(thread_key) if store is not None else None
        if link is None:
            return {"thread": None, "chat": None}
        return {"thread": _state(hermes, link), "chat": link.chat_key}
