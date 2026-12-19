"""What each bot made (#123): files it wrote, files it sent and links it shared, per profile.

Hermes keeps no such list (STATES-AUDIT MF1), so the plugin records one from two hooks:

- ``post_tool_call``: ``write_file`` and ``patch`` (the paths they report in ``files_modified``),
  and any ``MEDIA:<path>`` line in any tool's result (MF2, MF3).
- ``post_llm_call``: ``MEDIA:<path>`` lines and links in the bot's final reply (a file built in
  the terminal and sent with ``MEDIA:`` never passes through ``write_file``).

Each profile keeps its own log in its own plugin data folder (``made.db``), because hooks run in
the profile that served the turn. One row per path or address: writing the same file again
moves it to the top instead of adding a row. ``MAX_ITEMS`` caps a profile's log; the oldest go.

Nothing here imports Hermes, so the tests can run it on its own.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any, Iterable, Iterator, Optional

#: Most rows a profile keeps. The app shows newest first, so the oldest go.
MAX_ITEMS = 2_000
#: Largest page `made.list` returns.
MAX_PAGE = 200
DEFAULT_PAGE = 100

FILE_TOOLS = frozenset({"write_file", "patch"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS made (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL UNIQUE,
    kind        TEXT NOT NULL,
    name        TEXT NOT NULL,
    path        TEXT,
    url         TEXT,
    size        INTEGER,
    session_id  TEXT NOT NULL DEFAULT '',
    tool        TEXT NOT NULL DEFAULT '',
    made_at     INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS made_newest ON made(updated_at DESC, id DESC);
"""

#: ``MEDIA:/path`` at the start of a line (Hermes's line-level delivery directive).
_MEDIA_RE = re.compile(r"^[ \t]*MEDIA:[ \t]*(\S[^\r\n]*?)[ \t]*$", re.MULTILINE)
#: V4A headers inside a ``patch`` body, as Hermes's own ``file_tools`` reads them.
_V4A_RE = re.compile(r"^\*\*\*\s*(Update|Add)\s+File:\s*(.+)$", re.MULTILINE)
_V4A_MOVE_RE = re.compile(r"^\*\*\*\s*Move\s+File:\s*(.+?)\s*->\s*(.+)$", re.MULTILINE)
_MD_LINK_RE = re.compile(r"(!?)\[([^\]\n]*)\]\((https?://[^)\s]+)\)")
_BARE_URL_RE = re.compile(r"https?://[^\s)\]>\"'<]+")

_KINDS = {
    "image": {".png", ".jpg", ".jpeg", ".gif", ".heic", ".heif", ".webp", ".bmp", ".tiff", ".svg"},
    "pdf": {".pdf"},
    "note": {".md", ".markdown", ".txt", ".rtf", ".org"},
    "table": {".csv", ".tsv", ".xlsx", ".xls", ".numbers", ".ods"},
    "document": {".doc", ".docx", ".pages", ".odt", ".key", ".pptx", ".ppt"},
    "audio": {".mp3", ".m4a", ".wav", ".ogg", ".opus", ".aac", ".flac"},
    "video": {".mp4", ".mov", ".m4v", ".webm"},
    "web": {".html", ".htm"},
    "code": {".py", ".js", ".ts", ".swift", ".json", ".yaml", ".yml", ".toml", ".sh", ".sql", ".css",
             ".go", ".rs", ".rb", ".java", ".kt", ".c", ".h", ".cpp", ".xml", ".ini", ".cfg", ".tsx", ".jsx"},
}


def kind_for(path: str) -> str:
    """``image``, ``pdf``, ``note``, ``table``, ``document``, ``audio``, ``video``, ``web``,
    ``code`` or ``file``, from the extension."""
    suffix = PurePath(path).suffix.lower()
    for kind, suffixes in _KINDS.items():
        if suffix in suffixes:
            return kind
    return "file"


@dataclass(frozen=True)
class Found:
    """One thing a hook saw: a file path or a link."""
    kind: str
    name: str
    path: Optional[str] = None
    url: Optional[str] = None

    @property
    def key(self) -> str:
        return ("file:" + self.path) if self.path else ("link:" + (self.url or ""))


# MARK: reading tool results and replies


def _as_dict(result: Any) -> Optional[dict]:
    if isinstance(result, dict):
        return result
    if isinstance(result, str) and result.lstrip().startswith("{"):
        try:
            parsed = json.loads(result)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _clean_path(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    text = raw.strip().strip("`'\"")
    if text.startswith("file://"):
        text = text[len("file://"):]
    # Only absolute paths: a relative one depends on a working folder the app can't see.
    if not text or not (text.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", text)):
        return None
    return text


def _file(path: str) -> Found:
    return Found(kind=kind_for(path), name=PurePath(path).name or path, path=path)


def media_paths(text: Any) -> list[str]:
    if not isinstance(text, str) or "MEDIA:" not in text:
        return []
    return [p for p in (_clean_path(m.group(1)) for m in _MEDIA_RE.finditer(text)) if p]


def from_tool(tool_name: str, args: Any, result: Any, status: Optional[str] = None) -> list[Found]:
    """What a finished tool call made. Failed calls make nothing."""
    found: list[Found] = []
    if status and status != "ok":
        return found
    text = result if isinstance(result, str) else None
    if tool_name in FILE_TOOLS:
        body = _as_dict(result)
        if body is not None and body.get("error"):
            return found
        paths: list[str] = []
        if body is not None:
            for raw in body.get("files_modified") or []:
                paths.append(raw)
            if not paths and body.get("resolved_path"):
                paths.append(body["resolved_path"])
        if not paths and isinstance(args, dict):
            if isinstance(args.get("path"), str):
                paths.append(args["path"])
            patch = args.get("patch")
            if isinstance(patch, str):
                paths += [m.group(2) for m in _V4A_RE.finditer(patch)]
                paths += [m.group(2) for m in _V4A_MOVE_RE.finditer(patch)]
        for raw in paths:
            path = _clean_path(raw)
            if path:
                found.append(_file(path))
    for path in media_paths(text):
        found.append(_file(path))
    return _unique(found)


def from_reply(text: Any) -> list[Found]:
    """``MEDIA:`` files and links in the bot's final reply."""
    if not isinstance(text, str) or not text:
        return []
    found = [_file(path) for path in media_paths(text)]
    covered: list[tuple[int, int]] = []
    for match in _MD_LINK_RE.finditer(text):
        covered.append(match.span())
        url = match.group(3)
        label = _plain(match.group(2)) or _short(url)
        found.append(Found(kind="image" if match.group(1) else "link", name=label, url=url))
    for match in _BARE_URL_RE.finditer(text):
        if any(start <= match.start() < end for start, end in covered):
            continue
        url = match.group(0).rstrip(".,;:!?")
        found.append(Found(kind="link", name=_short(url), url=url))
    return _unique(found)


def _plain(text: str) -> str:
    return text.replace("**", "").replace("__", "").replace("`", "").strip()


def _short(url: str) -> str:
    """``https://www.booking.com/hotels/leeds`` → ``booking.com/hotels/leeds``."""
    rest = url.split("://", 1)[-1]
    host, _, path = rest.partition("/")
    if host.startswith("www."):
        host = host[4:]
    path = path.split("?", 1)[0].split("#", 1)[0].strip("/")
    return f"{host}/{path}" if path else host


def _unique(found: Iterable[Found]) -> list[Found]:
    seen: set[str] = set()
    out: list[Found] = []
    for item in found:
        if item.key not in seen:
            seen.add(item.key)
            out.append(item)
    return out


# MARK: the log


class MadeLog:
    """One profile's log. Thread- and process-safe: every call opens its own short connection."""

    def __init__(self, folder: Path, *, clock=time.time, max_items: int = MAX_ITEMS,
                 skip_under: Iterable[Path] = ()) -> None:
        self.folder = Path(folder)
        self.path = self.folder / "made.db"
        self._clock = clock
        self._max_items = max_items
        self._lock = threading.Lock()
        #: Hermes's own folders (skills, memory, config): the bot's housekeeping, not things it made.
        self._skip_under = [str(Path(p)) for p in skip_under]
        self.folder.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(_SCHEMA)

    @classmethod
    def open_existing(cls, folder: Path) -> Optional["MadeLog"]:
        """The log in ``folder``, or None when that profile never logged anything (no file made)."""
        return cls(folder) if (Path(folder) / "made.db").exists() else None

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA busy_timeout=5000")
            yield db
        finally:
            db.close()

    def _skipped(self, path: str) -> bool:
        return any(path == root or path.startswith(root.rstrip("/") + "/") for root in self._skip_under)

    def record(self, found: Iterable[Found], *, session_id: str = "", tool: str = "") -> int:
        """Adds or moves to the top each item. Returns how many were written."""
        items = [f for f in found if not (f.path and self._skipped(f.path))]
        if not items:
            return 0
        now = int(self._clock())
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                for item in items:
                    size = _size(item.path) if item.path else None
                    db.execute(
                        "INSERT INTO made (key, kind, name, path, url, size, session_id, tool, made_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET kind = excluded.kind, name = excluded.name, "
                        "size = excluded.size, session_id = CASE WHEN excluded.session_id != '' "
                        "THEN excluded.session_id ELSE made.session_id END, tool = excluded.tool, "
                        "updated_at = excluded.updated_at",
                        (item.key, item.kind, item.name[:256], item.path, item.url, size, session_id or "",
                         tool, now, now))
                self._prune(db)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return len(items)

    def _prune(self, db: sqlite3.Connection) -> None:
        (count,) = db.execute("SELECT COUNT(*) FROM made").fetchone()
        if count > self._max_items:
            db.execute("DELETE FROM made WHERE id IN (SELECT id FROM made ORDER BY updated_at ASC, id ASC LIMIT ?)",
                       (count - self._max_items,))

    def page(self, *, cursor: Optional[str] = None, limit: int = DEFAULT_PAGE) -> tuple[list[dict], Optional[str]]:
        """Newest first. ``cursor`` is the last page's, opaque to the app: ``<updated_at>:<id>``,
        so a row moving to the top between pages neither repeats nor drops the rest."""
        limit = max(1, min(int(limit or DEFAULT_PAGE), MAX_PAGE))
        query = "SELECT id, kind, name, path, url, size, session_id, made_at, updated_at FROM made"
        params: list[Any] = []
        if cursor:
            at, row_id = _parse_cursor(cursor)
            query += " WHERE updated_at < ? OR (updated_at = ? AND id < ?)"
            params += [at, at, row_id]
        query += " ORDER BY updated_at DESC, id DESC LIMIT ?"
        params.append(limit + 1)
        with self._connect() as db:
            rows = db.execute(query, params).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        items = [_row(r) for r in rows]
        next_cursor = f"{rows[-1][8]}:{rows[-1][0]}" if more and rows else None
        return items, next_cursor

    def remove(self, item_id: int) -> bool:
        with self._lock, self._connect() as db:
            return db.execute("DELETE FROM made WHERE id = ?", (int(item_id),)).rowcount > 0

    def count(self) -> int:
        with self._connect() as db:
            return db.execute("SELECT COUNT(*) FROM made").fetchone()[0]


def _parse_cursor(cursor: str) -> tuple[int, int]:
    try:
        at, row_id = str(cursor).split(":", 1)
        return int(at), int(row_id)
    except ValueError as e:
        raise ValueError("cursor is not one this plugin gave out") from e


def _row(r: tuple) -> dict:
    row_id, kind, name, path, url, size, session_id, made_at, updated_at = r
    return {"id": row_id, "kind": kind, "name": name, "path": path, "url": url, "size": size,
            "session_id": session_id or None, "made_at": made_at, "updated_at": updated_at}


def _size(path: Optional[str]) -> Optional[int]:
    try:
        return os.stat(path).st_size if path else None
    except OSError:
        return None
