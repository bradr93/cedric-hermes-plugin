"""Send later (#401): messages the app schedules, sent by Hermes at their time, phone on or off.

Why not Hermes cron or ``ctx.inject_message`` (spike #389, checked on 0.23.6 and 1.0.0): cron
runs its own ``source: "cron"`` session and delivers the cron agent's reply, never your words into
your chat; ``inject_message`` needs ``allow_gateway_injection`` per profile and refuses a local
chat that isn't live, which after a restart with the phone off is every chat.

What this does instead:

- **A queue per bot**: ``<profile home>/plugin-data/cedric/scheduled.db``. Plugin RPCs run in the
  scope of the bot the app names (``profile``), so each bot's rows sit in its own folder.
- **One sender per gateway** (``Scheduler``): a thread that holds ``scheduler.lock`` in the root's
  plugin folder (every copy of the plugin starts one; only the lock holder works). It reads every
  bot's queue, sleeps until the next row is due (at most ``POLL_S``), and claims a due row with an
  atomic ``pending -> sending`` update, so a row goes once even if two senders or a Send now race.
- **Delivery** (``deliver``) through the gateway's own public client contract (Hermes's
  ``gateway-internals.md``, "Local control socket", the same on 0.23.6 and 1.0.0): the bot's
  control socket answers ``resolve-profile`` and mints a one-use ``session-ticket``; the sender
  dials ``/api/ws`` with it, names itself as Cedric (``client.capabilities``, so the turn gets the
  app's turn context), ``session.resume`` (which revives a chat that went cold in a restart) and
  ``prompt.submit`` with ``submission_id: "cedric-sched-<id>"``. Hermes keeps that id on your
  message, which is how the app shows "Scheduled · sent 09:00". Then it hangs up, so the turn's
  questions (approvals, clarify) wait for the phone like any other turn with no one attached.
- **Late rows** (Hermes was down at the time): up to ``GRACE_S`` late they still go (a restart);
  later than that they fail as ``server_offline`` ("Hermes was offline"), and the app offers Try
  again or Don't send. A gateway that can't be reached while within the grace window is tried
  again every ``RETRY_S``.
- **Races**: cancel and edit only touch ``pending`` and ``failed`` rows; once a row is ``sending``
  or ``sent`` they answer with the row as it is, and the app shows it as sent.
- **A crash mid-send** leaves a row ``sending``. After ``STUCK_S`` it fails as ``interrupted``:
  whether Hermes took it is unknown, so the app checks the chat for the message's id before it
  shows the failure (it never sends twice on its own).

Times are UTC epoch seconds. The phone turns the wheels into one (time zones and DST are its
business: it knows the zone the person picked a time in); the server only compares numbers.

Nothing here imports Hermes, so the tests can run it on their own.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import secrets
import socket
import sqlite3
import stat
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

try:
    import fcntl
except ImportError:  # Windows: one sender per plugin copy, kept apart by the atomic claim
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

PLUGIN_ID = "cedric"
FEATURE = "scheduled"
#: How late a row may still go (a restart); later, it fails as "Hermes was offline".
GRACE_S = 10 * 60
#: Longest the sender sleeps, so a row made by another copy of the plugin is seen in time.
POLL_S = 15.0
#: While within the grace window, how soon an unreachable gateway is tried again.
RETRY_S = 30.0
#: A row left ``sending`` this long was cut off mid-send (a crash or a restart).
STUCK_S = 120.0
#: Sent rows stay this long, so the app can match them to your message.
KEEP_SENT_S = 7 * 24 * 3600
#: Failed and cancelled rows go after this long.
KEEP_DONE_S = 30 * 24 * 3600
#: Clock difference between phone and server that still counts as "now", not "in the past".
SKEW_S = 120.0
#: Furthest ahead a message can be scheduled.
MAX_AHEAD_S = 366 * 24 * 3600
MAX_TEXT = 20_000
#: The prefix of every scheduled message's ``submission_id`` (the app matches on it).
SUBMISSION_PREFIX = "cedric-sched-"

PENDING, SENDING, SENT, FAILED, CANCELLED = "pending", "sending", "sent", "failed", "cancelled"

#: Plain words for each failure, shown after "Didn't send at 09:00 · " (SL6).
FAILURE_TEXT = {
    "server_offline": "Hermes was offline",
    "session_not_found": "the chat isn't on Hermes any more",
    "submit_failed": "Hermes didn't take it",
    "interrupted": "Hermes restarted while sending it",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduled_messages (
    id            TEXT PRIMARY KEY,
    profile       TEXT NOT NULL DEFAULT '',
    target_kind   TEXT NOT NULL DEFAULT 'session',
    session_id    TEXT NOT NULL,
    chat_id       TEXT NOT NULL DEFAULT '',
    text          TEXT NOT NULL,
    send_at       REAL NOT NULL,
    status        TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    sent_at       REAL,
    claimed_at    REAL,
    retry_at      REAL,
    error_code    TEXT,
    error_text    TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sched_due ON scheduled_messages(status, send_at);
CREATE INDEX IF NOT EXISTS sched_session ON scheduled_messages(session_id, status);
CREATE INDEX IF NOT EXISTS sched_chat ON scheduled_messages(chat_id, status);
"""


class ScheduleError(Exception):
    """A request the queue refuses: ``code`` for the app, ``message`` in plain words."""

    def __init__(self, code: str, message: str, item: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.item = item

    def body(self) -> dict:
        body: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.item is not None:
            body["item"] = self.item
        return body


def queue_path(home: Path) -> Path:
    return Path(home) / "plugin-data" / PLUGIN_ID / "scheduled.db"


class ScheduledStore:
    """One bot's queue. Every write is one statement or one ``BEGIN IMMEDIATE`` transaction, so the
    sender, Send now and the app's edits can't interleave half-way."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(_SCHEMA)

    @classmethod
    def open_existing(cls, path: Path) -> Optional["ScheduledStore"]:
        return cls(path) if Path(path).is_file() else None

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            yield db
        finally:
            db.close()

    # MARK: The app's calls

    def create(self, *, session_id: str, text: str, send_at: float, profile: str = "",
               chat_id: str = "", target_kind: str = "session", now: float) -> dict:
        """``session_id``: the chat's live tip, which Hermes resumes at send time. ``chat_id``: the
        chat's first session, which stays the same when the tip moves on (a summary, a new topic),
        so the app still finds its rows."""
        text = _checked_text(text)
        send_at = _checked_time(send_at, now)
        if not isinstance(session_id, str) or not session_id:
            raise ScheduleError("invalid", "session_id is required")
        if target_kind != "session":
            raise ScheduleError("invalid", "only chats can have scheduled messages")
        item_id = "sched_" + secrets.token_hex(8)
        with self._connect() as db:
            db.execute(
                "INSERT INTO scheduled_messages (id, profile, target_kind, session_id, chat_id, text, send_at, status,"
                " submission_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (item_id, profile or "", target_kind, session_id, chat_id or session_id, text, max(send_at, now), PENDING,
                 SUBMISSION_PREFIX + item_id, now, now))
        return self.get(item_id)  # type: ignore[return-value]

    def get(self, item_id: str) -> Optional[dict]:
        with self._connect() as db:
            row = db.execute("SELECT * FROM scheduled_messages WHERE id = ?", (item_id,)).fetchone()
        return _item(row) if row else None

    def list(self, *, chat: Optional[str] = None, include_recent_sent: bool = True,
             now: float) -> list[dict]:
        """Waiting, sending and failed rows (soonest first), plus sent rows from the last week."""
        statuses = [PENDING, SENDING, FAILED] + ([SENT] if include_recent_sent else [])
        query = (f"SELECT * FROM scheduled_messages WHERE status IN ({','.join('?' * len(statuses))})"
                 " AND (status != ? OR sent_at >= ?)")
        args: list[Any] = [*statuses, SENT, now - KEEP_SENT_S]
        if chat:
            query += " AND (chat_id = ? OR session_id = ?)"
            args += [chat, chat]
        with self._connect() as db:
            rows = db.execute(query + " ORDER BY send_at, created_at", args).fetchall()
        return [_item(row) for row in rows]

    def update(self, item_id: str, *, text: Optional[str] = None, send_at: Optional[float] = None,
               now: float) -> dict:
        """New words or a new time. A failed row goes back to waiting. A row that is already
        sending or sent is left alone (``already_sent``, with the row)."""
        fields: dict[str, Any] = {}
        if text is not None:
            fields["text"] = _checked_text(text)
        if send_at is not None:
            fields["send_at"] = max(_checked_time(send_at, now), now)
        if not fields:
            raise ScheduleError("invalid", "nothing to change")
        sets = ", ".join(f"{key} = ?" for key in fields)
        with self._connect() as db:
            changed = db.execute(
                f"UPDATE scheduled_messages SET {sets}, status = ?, error_code = NULL, error_text = NULL,"
                " retry_at = NULL, updated_at = ? WHERE id = ? AND status IN (?, ?)",
                (*fields.values(), PENDING, now, item_id, PENDING, FAILED)).rowcount
        return self._changed_or_refused(item_id, changed)

    def cancel(self, item_id: str, *, now: float) -> tuple[bool, Optional[dict]]:
        """Don't send. True when it was still waiting (or had failed); False with the row when it
        already went (or is going), or None when there's no such row."""
        with self._connect() as db:
            changed = db.execute(
                "UPDATE scheduled_messages SET status = ?, updated_at = ? WHERE id = ? AND status IN (?, ?)",
                (CANCELLED, now, item_id, PENDING, FAILED)).rowcount
        return bool(changed), self.get(item_id)

    def retime_now(self, item_id: str, *, now: float) -> dict:
        """Send now and Try again: the row becomes due now (the caller then claims and sends it)."""
        with self._connect() as db:
            changed = db.execute(
                "UPDATE scheduled_messages SET send_at = ?, status = ?, error_code = NULL, error_text = NULL,"
                " retry_at = NULL, updated_at = ? WHERE id = ? AND status IN (?, ?)",
                (now, PENDING, now, item_id, PENDING, FAILED)).rowcount
        return self._changed_or_refused(item_id, changed)

    def _changed_or_refused(self, item_id: str, changed: int) -> dict:
        item = self.get(item_id)
        if item is None:
            raise ScheduleError("not_found", "That scheduled message is gone")
        if not changed:
            if item["status"] in (SENDING, SENT):
                raise ScheduleError("already_sent", "It has already been sent", item)
            raise ScheduleError("cancelled", "That scheduled message was cancelled", item)
        return item

    # MARK: The sender's calls

    def due(self, now: float) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM scheduled_messages WHERE status = ? AND send_at <= ?"
                " AND (retry_at IS NULL OR retry_at <= ?) ORDER BY send_at, created_at",
                (PENDING, now, now)).fetchall()
        return [_item(row) for row in rows]

    def next_wake(self) -> Optional[float]:
        """When the next row is due (or its retry is), if any is waiting."""
        with self._connect() as db:
            row = db.execute(
                "SELECT MIN(MAX(send_at, COALESCE(retry_at, 0))) FROM scheduled_messages WHERE status = ?",
                (PENDING,)).fetchone()
        return row[0] if row and row[0] is not None else None

    def claim(self, item_id: str, *, now: float) -> Optional[dict]:
        """``pending -> sending``, atomically: only one caller ever gets the row."""
        with self._connect() as db:
            changed = db.execute(
                "UPDATE scheduled_messages SET status = ?, claimed_at = ?, updated_at = ?"
                " WHERE id = ? AND status = ?", (SENDING, now, now, item_id, PENDING)).rowcount
        return self.get(item_id) if changed else None

    def mark_sent(self, item_id: str, *, now: float) -> Optional[dict]:
        with self._connect() as db:
            db.execute("UPDATE scheduled_messages SET status = ?, sent_at = ?, error_code = NULL, error_text = NULL,"
                       " updated_at = ? WHERE id = ? AND status = ?", (SENT, now, now, item_id, SENDING))
        return self.get(item_id)

    def mark_failed(self, item_id: str, code: str, *, now: float) -> Optional[dict]:
        with self._connect() as db:
            db.execute("UPDATE scheduled_messages SET status = ?, error_code = ?, error_text = ?, updated_at = ?"
                       " WHERE id = ? AND status = ?",
                       (FAILED, code, FAILURE_TEXT.get(code, FAILURE_TEXT["submit_failed"]), now, item_id, SENDING))
        return self.get(item_id)

    def release(self, item_id: str, *, retry_at: float, now: float) -> None:
        """Back to waiting after an unreachable gateway, to try again at ``retry_at``."""
        with self._connect() as db:
            db.execute("UPDATE scheduled_messages SET status = ?, retry_at = ?, updated_at = ?"
                       " WHERE id = ? AND status = ?", (PENDING, retry_at, now, item_id, SENDING))

    def recover_stuck(self, *, now: float) -> list[dict]:
        """Rows cut off mid-send: failed as ``interrupted`` (whether Hermes took it is unknown)."""
        with self._connect() as db:
            rows = db.execute("SELECT id FROM scheduled_messages WHERE status = ? AND claimed_at < ?",
                              (SENDING, now - STUCK_S)).fetchall()
        return [item for (item_id,) in rows if (item := self.mark_failed(item_id, "interrupted", now=now))]

    def prune(self, *, now: float) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM scheduled_messages WHERE (status = ? AND sent_at < ?)"
                       " OR (status IN (?, ?) AND updated_at < ?)",
                       (SENT, now - KEEP_SENT_S, FAILED, CANCELLED, now - KEEP_DONE_S))


def _item(row: sqlite3.Row) -> dict:
    item = {key: row[key] for key in ("id", "profile", "target_kind", "session_id", "chat_id", "text", "send_at", "status",
                                      "submission_id", "sent_at", "error_code", "error_text", "created_at")}
    return item


def _checked_text(text: Any) -> str:
    if not isinstance(text, str) or not text.strip():
        raise ScheduleError("invalid", "There's nothing to send")
    if len(text) > MAX_TEXT:
        raise ScheduleError("invalid", "That message is too long to schedule")
    return text


def _checked_time(send_at: Any, now: float) -> float:
    if isinstance(send_at, bool) or not isinstance(send_at, (int, float)) or send_at != send_at:
        raise ScheduleError("invalid", "send_at must be a time")
    if send_at < now - SKEW_S:
        raise ScheduleError("in_the_past", "That time has already passed")
    if send_at > now + MAX_AHEAD_S:
        raise ScheduleError("too_far", "Pick a time within a year")
    return float(send_at)


# MARK: Delivery through the gateway's public client contract


class DeliveryError(Exception):
    """``code``: a ``FAILURE_TEXT`` key. ``transient``: worth trying again within the grace window."""

    def __init__(self, code: str, detail: str = "", *, transient: bool = False):
        super().__init__(detail or code)
        self.code = code
        self.transient = transient


def _owned(info: os.stat_result) -> bool:
    return info.st_uid == os.getuid()


def _control_socket(candidate: Path) -> Optional[Path]:
    """The rendezvous in one home (``gateway-internals.md``, "Rendezvous", POSIX): its own
    ``gateway.sock``, else the ``gateway.sock.path`` pointer's target. None when neither is there."""
    try:
        home = candidate.resolve()
        info = home.stat()
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode) or not _owned(info) or info.st_mode & stat.S_IWOTH:
        return None
    direct = home / "gateway.sock"
    try:
        sock_info = direct.lstat()
        if stat.S_ISSOCK(sock_info.st_mode) and _owned(sock_info) and not sock_info.st_mode & 0o077:
            return direct
    except OSError:
        pass
    pointer = home / "gateway.sock.path"
    try:
        fd = os.open(pointer, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        pinfo = os.fstat(fd)
        if not stat.S_ISREG(pinfo.st_mode) or not _owned(pinfo) or pinfo.st_mode & 0o077 or pinfo.st_size > 4096:
            return None
        target = Path(os.read(fd, 4096).decode("utf-8").strip())
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        os.close(fd)
    if not target.is_absolute() or target.name != "control.sock" or not target.parent.name.startswith("hermes-gw-"):
        return None
    try:
        tinfo = target.lstat()
        dinfo = target.parent.lstat()
    except OSError:
        return None
    if not (stat.S_ISSOCK(tinfo.st_mode) and _owned(tinfo) and _owned(dinfo) and not dinfo.st_mode & 0o077):
        return None
    return target


def _control_query(path: Path, verb: str, params: dict, timeout: float = 5.0) -> dict:
    """One request line, one reply line (the control socket's envelope)."""
    request = json.dumps({"protocol": 1, "id": 1, "verb": verb, "params": params}).encode() + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(timeout)
        peer.connect(str(path))
        peer.sendall(request)
        data = bytearray()
        while b"\n" not in data:
            chunk = peer.recv(65536)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > 512 * 1024:
                raise DeliveryError("submit_failed", "control reply too long")
    try:
        answer = json.loads(bytes(data).split(b"\n", 1)[0] or b"{}")
    except ValueError as e:
        raise DeliveryError("submit_failed", f"control reply unreadable: {e}") from e
    if not isinstance(answer, dict):
        raise DeliveryError("submit_failed", "control reply unreadable")
    return answer


def _candidates(home: Path, root: Path) -> list[Path]:
    home, root = Path(home), Path(root)
    found = [home]
    if home.parent.name == "profiles" and home.parent.parent == root and home != root:
        found.append(root)
    return found


def resolve(home: Path, root: Path) -> tuple[Path, dict]:
    """The socket that serves ``home``'s bot and its ``resolve-profile`` verdict."""
    for candidate in _candidates(home, root):
        path = _control_socket(candidate)
        if path is None:
            continue
        try:
            answer = _control_query(path, "resolve-profile", {"home": str(Path(home).resolve())})
        except ConnectionRefusedError:
            continue  # a crashed gateway's leftover: try the next one
        except OSError as e:
            if e.errno in (errno.ECONNREFUSED, errno.ENOENT):
                continue
            raise DeliveryError("server_offline", f"control socket: {e}", transient=True) from e
        if not answer.get("ok"):
            raise DeliveryError("server_offline", str(answer.get("error") or "refused"), transient=True)
        verdict = answer.get("result") or {}
        if verdict.get("reason_code") == "profile_mismatch":
            continue
        return path, verdict
    raise DeliveryError("server_offline", "no gateway answers for this bot", transient=True)


def _ticket(path: Path, endpoint: dict) -> str:
    params = {"profile_id": endpoint.get("profile_id"), "instance_id": endpoint.get("instance_id"),
              "purpose": "interactive"}
    answer = _control_query(path, "session-ticket", params)
    grant = answer.get("result") or {}
    if (not answer.get("ok") or grant.get("profile_id") != params["profile_id"]
            or grant.get("instance_id") != params["instance_id"] or grant.get("runtime_protocol") != 1
            or not isinstance(grant.get("ticket"), str) or not grant["ticket"]):
        raise DeliveryError("server_offline", str(answer.get("error") or "no ticket"), transient=True)
    return grant["ticket"]


class _Socket:
    """A minimal JSON-RPC client over one ``/api/ws`` connection: requests by id, events skipped."""

    def __init__(self, ws, timeout: float):
        self.ws = ws
        self.timeout = timeout
        self.next_id = 0

    def call(self, method: str, params: dict) -> dict:
        self.next_id += 1
        rid = f"cedric-sched-{self.next_id}"
        self.ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}))
        deadline = time.monotonic() + self.timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"{method}: no answer")
            frame = json.loads(self.ws.recv(timeout=left))
            if isinstance(frame, dict) and frame.get("id") == rid:
                if "error" in frame:
                    raise _RPCError(method, frame.get("error") or {})
                return frame.get("result") or {}


class _RPCError(Exception):
    def __init__(self, method: str, error: dict):
        self.method = method
        self.code = error.get("code") if isinstance(error, dict) else None
        data = error.get("data") if isinstance(error, dict) else None
        self.reason = str((data or {}).get("reason") or (error or {}).get("message") or "") if isinstance(
            data, (dict, type(None))) else str(error)
        super().__init__(f"{method}: {self.code} {self.reason}")


#: ``session.resume`` refusals that mean the chat itself is gone.
_GONE = ("not_found", "session_not_found", "unknown_session", "no_such_session")


def deliver(item: dict, *, home: Path, root: Path, timeout: float = 30.0) -> dict:
    """Sends one row as your message in its chat. Returns what ``prompt.submit`` answered;
    raises ``DeliveryError``."""
    path, verdict = resolve(home, root)
    endpoint = verdict.get("endpoint") or {}
    if not verdict.get("attachable") or not endpoint.get("ws_url"):
        raise DeliveryError("server_offline", str(verdict.get("message") or verdict.get("state")), transient=True)
    ticket = _ticket(path, endpoint)
    from websockets.sync.client import connect  # Hermes's own dependency, in its virtualenv

    protocol = endpoint.get("ws_protocol") or "hermes-gateway-v1"
    prefix = endpoint.get("ticket_protocol_prefix") or "hermes-gateway-ticket."
    try:
        options: dict[str, Any] = {"subprotocols": [protocol, prefix + ticket], "open_timeout": 10,
                                   "max_size": 16 * 1024 * 1024, "origin": None}
        try:
            ws = connect(endpoint["ws_url"], proxy=None, **options)
        except TypeError:  # a websockets without proxy support never used one
            ws = connect(endpoint["ws_url"], **options)
    except Exception as e:
        raise DeliveryError("server_offline", f"dial: {e}", transient=True) from e
    with ws:
        if ws.subprotocol != protocol:
            raise DeliveryError("server_offline", "protocol mismatch", transient=True)
        rpc = _Socket(ws, timeout)
        session_id = item["session_id"]
        profile = item.get("profile") or ""
        scoped = {"profile": profile} if profile else {}
        try:
            # Named as Cedric, so the turn gets the app's turn context (turn_context.py). It
            # doesn't offer server_requests: it hangs up before the turn could ask anything.
            rpc.call("client.capabilities", {"client": {"name": "cedric", "kind": "mobile"}})
        except Exception as e:
            logger.debug("cedric: scheduled send: client.capabilities refused: %s", e)
        try:
            resumed = rpc.call("session.resume", {**scoped, "session_id": session_id, "omit_messages": True})
        except _RPCError as e:
            gone = any(word in e.reason for word in _GONE)
            raise DeliveryError("session_not_found" if gone else "submit_failed", str(e)) from e
        except Exception as e:
            raise DeliveryError("server_offline", f"resume: {e}", transient=True) from e
        # A chat whose tip moved on (a summary, a new topic) answers with the live one.
        target = resumed.get("session_id") if isinstance(resumed.get("session_id"), str) else session_id
        try:
            receipt = rpc.call("prompt.submit", {**scoped, "session_id": target or session_id, "text": item["text"],
                                                 "submission_id": item["submission_id"]})
        except _RPCError as e:
            raise DeliveryError("submit_failed", str(e)) from e
        except Exception as e:
            # The socket dropped mid-submit: whether Hermes took it is unknown.
            raise DeliveryError("interrupted", f"submit: {e}") from e
        try:
            rpc.call("session.detach", {**scoped, "session_id": target or session_id})
        except Exception:
            pass  # closing the socket detaches it anyway
        return {"session_id": target or session_id, "receipt": receipt}


# MARK: The sender


def root_home(home: Path) -> Path:
    home = Path(home)
    return home.parent.parent if home.parent.name == "profiles" else home


def queues(root: Path) -> list[Path]:
    """Every bot's queue that exists: the root's, then each profile's."""
    found = [queue_path(root)]
    profiles = Path(root) / "profiles"
    try:
        found += [queue_path(p) for p in sorted(profiles.iterdir()) if p.is_dir() and not p.name.startswith(".")]
    except OSError:
        pass
    return [p for p in found if p.is_file()]


def send_one(store: ScheduledStore, item_id: str, *, home: Path, root: Path, clock: Callable[[], float],
             deliver_fn: Callable[..., dict], late_ok: bool = False) -> Optional[dict]:
    """Claims one due row and sends it. ``late_ok`` (Send now, Try again) skips the grace check.
    Returns the row afterwards, or None when someone else had already claimed it."""
    now = clock()
    item = store.claim(item_id, now=now)
    if item is None:
        return None
    if not late_ok and now - item["send_at"] > GRACE_S:
        return store.mark_failed(item_id, "server_offline", now=now)
    try:
        deliver_fn(item, home=home, root=root)
    except DeliveryError as e:
        logger.info("cedric: scheduled %s didn't send: %s", item_id, e)
        if e.transient and not late_ok and clock() - item["send_at"] < GRACE_S:
            store.release(item_id, retry_at=clock() + RETRY_S, now=clock())
            return store.get(item_id)
        return store.mark_failed(item_id, e.code, now=clock())
    except Exception as e:  # never leave a row claimed over a bug
        logger.warning("cedric: scheduled %s failed: %s", item_id, e)
        return store.mark_failed(item_id, "submit_failed", now=clock())
    return store.mark_sent(item_id, now=clock())


class Scheduler:
    """The sender thread. Every plugin copy (one per bot on a multiplexed gateway) starts one; the
    one holding ``scheduler.lock`` sends for every bot, the rest wait for the lock."""

    def __init__(self, root: Path, *, clock: Callable[[], float] = time.time,
                 deliver_fn: Callable[..., dict] = deliver,
                 notify: Optional[Callable[[Path, dict], None]] = None,
                 on_lead: Optional[Callable[[], None]] = None):
        self.root = Path(root)
        self.clock = clock
        self.deliver_fn = deliver_fn
        self.notify = notify
        #: Run once, on its own thread, by the one copy that holds the lock.
        self.on_lead = on_lead
        self._wake = threading.Condition()
        self._stopping = False
        self._thread: Optional[threading.Thread] = None
        self._lock_file = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="cedric-scheduled", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._wake:
            self._stopping = True
            self._wake.notify_all()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        self._release_lock()

    def wake(self) -> None:
        with self._wake:
            self._wake.notify_all()

    def _take_lock(self) -> bool:
        if self._lock_file is not None:
            return True
        if fcntl is None:
            return True
        path = self.root / "plugin-data" / PLUGIN_ID / "scheduler.lock"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(path, "a+")
        except OSError:
            return False
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._lock_file = handle
        return True

    def _release_lock(self) -> None:
        handle, self._lock_file = self._lock_file, None
        if handle is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def tick(self) -> Optional[float]:
        """One pass over every queue. Returns when the next row is due, if any."""
        wakes: list[float] = []
        for path in queues(self.root):
            home = path.parent.parent.parent
            try:
                store = ScheduledStore(path)
                now = self.clock()
                for item in store.recover_stuck(now=now):
                    self._notify(home, item)
                store.prune(now=now)
                for item in store.due(now):
                    if self._stopping:
                        return None
                    sent = send_one(store, item["id"], home=home, root=self.root, clock=self.clock,
                                    deliver_fn=self.deliver_fn)
                    if sent is not None:
                        self._notify(home, sent)
                wake = store.next_wake()
                if wake is not None:
                    wakes.append(wake)
            except Exception as e:  # one bad queue must not stop the others
                logger.warning("cedric: scheduled queue %s skipped: %s", path, e)
        return min(wakes) if wakes else None

    def _notify(self, home: Path, item: dict) -> None:
        if self.notify is None:
            return
        try:
            self.notify(home, item)
        except Exception as e:
            logger.debug("cedric: scheduled event not sent: %s", e)

    def _run(self) -> None:
        while True:
            with self._wake:
                if self._stopping:
                    return
            if self._take_lock():
                if self.on_lead is not None:
                    threading.Thread(target=self.on_lead, name="cedric-on-lead", daemon=True).start()
                    self.on_lead = None
                wake = self.tick()
                delay = POLL_S if wake is None else min(POLL_S, max(0.0, wake - self.clock()))
            else:
                delay = POLL_S
            with self._wake:
                if self._stopping:
                    return
                self._wake.wait(timeout=max(delay, 0.05))


def event_payload(item: dict) -> dict:
    return {"id": item.get("id"), "status": item.get("status"), "session_id": item.get("session_id"),
            "chat_id": item.get("chat_id"),
            "submission_id": item.get("submission_id"), "send_at": item.get("send_at"),
            "sent_at": item.get("sent_at"), "error_code": item.get("error_code"),
            "error_text": item.get("error_text")}
