"""Pairing codes and paired devices, in one SQLite file under the plugin's data folder.

Two processes share it: ``hermes cedric pair`` (the CLI) writes a code, and the gateway's
web listener redeems it when the iPhone signs in. Only hashes are stored:

- Pairing codes: HMAC-SHA256 with a random key kept next to the database (``pepper``,
  mode 0600). A code is short (8 characters), so a plain hash of a leaked database could be
  brute-forced; the keyed hash can't without the key file too.
- Device tokens: SHA-256. They're 256-bit random strings, so a plain hash is enough.

Nothing here imports Hermes, so the tests can run it on its own.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

#: How long a pairing code works. FLOWS A2-10d says "a few minutes".
CODE_TTL_SECONDS = 5 * 60
#: How long an access token works before the app refreshes it.
ACCESS_TTL_SECONDS = 60 * 60
#: Wrong codes allowed in WRONG_CODE_WINDOW before every waiting code is burned.
MAX_WRONG_CODES = 10
WRONG_CODE_WINDOW_SECONDS = 10 * 60
#: How often a device's "last seen" time is written (a write per request is wasteful).
LAST_SEEN_RESOLUTION_SECONDS = 60

#: Prefixes let the provider turn away other providers' tokens without touching the database.
ACCESS_PREFIX = "cdat_"
REFRESH_PREFIX = "cdrt_"
DEVICE_PREFIX = "dev_"

#: Crockford base32 without I, L, O, U: easy to read off a screen and type.
CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_LENGTH = 8

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pair_codes (
    code_hash   TEXT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL,
    used_at     INTEGER,
    device_id   TEXT
);
CREATE TABLE IF NOT EXISTS devices (
    id                 TEXT PRIMARY KEY,
    name               TEXT NOT NULL,
    created_at         INTEGER NOT NULL,
    last_seen_at       INTEGER,
    revoked_at         INTEGER,
    access_hash        TEXT,
    access_expires_at  INTEGER,
    refresh_hash       TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS devices_access ON devices(access_hash);
CREATE UNIQUE INDEX IF NOT EXISTS devices_refresh ON devices(refresh_hash);
CREATE TABLE IF NOT EXISTS wrong_codes (at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS app_values (
    key     TEXT PRIMARY KEY,
    value   TEXT NOT NULL,
    set_at  INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class PairingCode:
    """A code `hermes cedric pair` just made. ``code`` is shown once and never stored."""
    code: str
    expires_at: int

    @property
    def display(self) -> str:
        """``K7QP-4ZXM``: two groups of four, the way FLOWS A2-10 draws it."""
        return f"{self.code[:4]}-{self.code[4:]}"


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    created_at: int
    last_seen_at: Optional[int]
    revoked_at: Optional[int]

    @property
    def active(self) -> bool:
        return self.revoked_at is None

    def as_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "created_at": self.created_at,
                "last_seen_at": self.last_seen_at, "revoked_at": self.revoked_at,
                "active": self.active}


@dataclass(frozen=True)
class Grant:
    """What a successful pairing or refresh hands the app. Tokens leave the server once."""
    device: Device
    access_token: str
    refresh_token: str
    expires_at: int


class WrongCode(Exception):
    """No waiting code matches (typo, already used, run out, or burned after too many tries)."""


def normalize_code(raw: str) -> str:
    """Upper-case, drop spaces and dashes, and read the look-alikes Crockford allows
    (O→0, I/L→1), so a typed code matches the printed one."""
    cleaned = "".join(ch for ch in (raw or "").upper() if ch not in " -_\t")
    return cleaned.translate(str.maketrans({"O": "0", "I": "1", "L": "1"}))


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class DeviceStore:
    """Thread- and process-safe: every call opens its own short connection."""

    def __init__(self, folder: Path, *, clock=time.time) -> None:
        self.folder = Path(folder)
        self.path = self.folder / "devices.db"
        self._clock = clock
        self._lock = threading.Lock()
        self._pepper: Optional[bytes] = None
        self.folder.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(_SCHEMA)

    # MARK: plumbing

    def _now(self) -> int:
        return int(self._clock())

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA busy_timeout=5000")
            yield db
        finally:
            db.close()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One IMMEDIATE transaction, so two processes can't redeem the same code."""
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def _key(self) -> bytes:
        if self._pepper is None:
            path = self.folder / "pepper"
            try:
                self._pepper = bytes.fromhex(path.read_text().strip())
            except (OSError, ValueError):
                key = secrets.token_bytes(32)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as handle:
                    handle.write(key.hex())
                self._pepper = key
        return self._pepper

    def _code_hash(self, code: str) -> str:
        return hmac.new(self._key(), normalize_code(code).encode("ascii", "ignore"), hashlib.sha256).hexdigest()

    # MARK: pairing codes

    def create_code(self, *, name: str = "", ttl: int = CODE_TTL_SECONDS) -> PairingCode:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        now = self._now()
        with self._write() as db:
            db.execute("DELETE FROM pair_codes WHERE expires_at < ?", (now - 24 * 3600,))
            db.execute("INSERT INTO pair_codes (code_hash, name, created_at, expires_at) VALUES (?, ?, ?, ?)",
                       (self._code_hash(code), name.strip()[:64], now, now + ttl))
        return PairingCode(code=code, expires_at=now + ttl)

    def has_waiting_code(self) -> bool:
        """True while some code is unused and in date: the pairing window."""
        with self._connect() as db:
            row = db.execute("SELECT 1 FROM pair_codes WHERE used_at IS NULL AND expires_at > ? LIMIT 1",
                             (self._now(),)).fetchone()
        return row is not None

    def redeem(self, code: str, *, device_name: str = "") -> Grant:
        """Swap a waiting code for a new device and its first tokens. Single use: the code is
        marked used in the same transaction that creates the device."""
        now = self._now()
        with self._write() as db:
            row = db.execute(
                "SELECT code_hash, name FROM pair_codes WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?",
                (self._code_hash(code), now)).fetchone()
            if row is None:
                # Committed, not rolled back: the guess must count.
                self._count_wrong_code(db, now)
            else:
                return self._redeem(db, row, device_name, now)
        raise WrongCode("no waiting code matches")

    def _redeem(self, db: sqlite3.Connection, row: tuple, device_name: str, now: int) -> Grant:
        code_hash, code_name = row
        name = _clean_name(device_name) or code_name or _default_name(now)
        device_id = DEVICE_PREFIX + secrets.token_hex(8)
        db.execute("INSERT INTO devices (id, name, created_at, last_seen_at) VALUES (?, ?, ?, ?)",
                   (device_id, name, now, now))
        db.execute("UPDATE pair_codes SET used_at = ?, device_id = ? WHERE code_hash = ?",
                   (now, device_id, code_hash))
        return self._issue(db, device_id, now)

    def _count_wrong_code(self, db: sqlite3.Connection, now: int) -> None:
        """Guessing defence on top of Hermes's 10-a-minute login limit: after MAX_WRONG_CODES
        wrong codes in the window, every waiting code is burned and must be made again."""
        db.execute("DELETE FROM wrong_codes WHERE at < ?", (now - WRONG_CODE_WINDOW_SECONDS,))
        db.execute("INSERT INTO wrong_codes (at) VALUES (?)", (now,))
        (count,) = db.execute("SELECT COUNT(*) FROM wrong_codes").fetchone()
        if count >= MAX_WRONG_CODES:
            db.execute("UPDATE pair_codes SET used_at = ? WHERE used_at IS NULL", (now,))
            db.execute("DELETE FROM wrong_codes")

    # MARK: tokens

    def _issue(self, db: sqlite3.Connection, device_id: str, now: int) -> Grant:
        access = ACCESS_PREFIX + secrets.token_urlsafe(32)
        refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
        expires_at = now + ACCESS_TTL_SECONDS
        db.execute("UPDATE devices SET access_hash = ?, access_expires_at = ?, refresh_hash = ? WHERE id = ?",
                   (_sha256(access), expires_at, _sha256(refresh), device_id))
        device = self._device(db, device_id)
        assert device is not None
        return Grant(device=device, access_token=access, refresh_token=refresh, expires_at=expires_at)

    def verify_access(self, token: str) -> Optional[tuple[Device, int]]:
        """The device an access token belongs to and when the token runs out, or None."""
        if not token.startswith(ACCESS_PREFIX):
            return None
        now = self._now()
        with self._connect() as db:
            row = db.execute(
                "SELECT id, access_expires_at, last_seen_at FROM devices "
                "WHERE access_hash = ? AND revoked_at IS NULL AND access_expires_at > ?",
                (_sha256(token), now)).fetchone()
            if row is None:
                return None
            device_id, expires_at, last_seen = row
            if last_seen is None or now - last_seen >= LAST_SEEN_RESOLUTION_SECONDS:
                db.execute("UPDATE devices SET last_seen_at = ? WHERE id = ?", (now, device_id))
            device = self._device(db, device_id)
        return (device, expires_at) if device else None

    def refresh(self, token: str) -> Optional[Grant]:
        """Rotate both tokens. The old refresh token stops working at once."""
        if not token.startswith(REFRESH_PREFIX):
            return None
        now = self._now()
        with self._write() as db:
            row = db.execute("SELECT id FROM devices WHERE refresh_hash = ? AND revoked_at IS NULL",
                             (_sha256(token),)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE devices SET last_seen_at = ? WHERE id = ?", (now, row[0]))
            return self._issue(db, row[0], now)

    def revoke_by_refresh(self, token: str) -> bool:
        if not token.startswith(REFRESH_PREFIX):
            return False
        with self._write() as db:
            cur = db.execute("UPDATE devices SET revoked_at = ? WHERE refresh_hash = ? AND revoked_at IS NULL",
                             (self._now(), _sha256(token)))
            return cur.rowcount > 0

    # MARK: devices

    def _device(self, db: sqlite3.Connection, device_id: str) -> Optional[Device]:
        row = db.execute("SELECT id, name, created_at, last_seen_at, revoked_at FROM devices WHERE id = ?",
                         (device_id,)).fetchone()
        return Device(*row) if row else None

    def devices(self, *, include_revoked: bool = False) -> list[Device]:
        query = "SELECT id, name, created_at, last_seen_at, revoked_at FROM devices"
        if not include_revoked:
            query += " WHERE revoked_at IS NULL"
        with self._connect() as db:
            return [Device(*row) for row in db.execute(query + " ORDER BY created_at")]

    def find(self, key: str) -> list[Device]:
        """Devices whose id is ``key`` or starts with it, or whose name is ``key`` (any case)."""
        key = key.strip()
        if not key:
            return []
        return [d for d in self.devices()
                if d.id == key or (len(key) >= 6 and d.id.startswith(key)) or d.name.lower() == key.lower()]

    def revoke(self, device_id: str) -> bool:
        """Stop a device's tokens working. Hermes checks a socket only when it opens, so an
        open chat keeps going until the app reconnects or refreshes (STATES-AUDIT V4)."""
        with self._write() as db:
            cur = db.execute(
                "UPDATE devices SET revoked_at = ?, access_hash = NULL, refresh_hash = NULL "
                "WHERE id = ? AND revoked_at IS NULL", (self._now(), device_id))
            return cur.rowcount > 0

    # MARK: what the app reports (#169)

    def app_address(self) -> str:
        """The address a signed-in Cedric saved, or ""."""
        with self._connect() as db:
            row = db.execute("SELECT value FROM app_values WHERE key = 'address'").fetchone()
        return row[0] if row else ""

    def save_app_address(self, address: str) -> bool:
        """Save the app's address unless one is saved already (first one wins). True when saved."""
        with self._write() as db:
            cur = db.execute("INSERT OR IGNORE INTO app_values (key, value, set_at) VALUES ('address', ?, ?)",
                             (address, self._now()))
            return cur.rowcount > 0

    def waiting_codes(self) -> int:
        with self._connect() as db:
            (count,) = db.execute("SELECT COUNT(*) FROM pair_codes WHERE used_at IS NULL AND expires_at > ?",
                                  (self._now(),)).fetchone()
        return count


def _clean_name(raw: str) -> str:
    spaced = "".join(ch if ch.isprintable() else " " for ch in (raw or ""))
    return " ".join(spaced.split())[:64]


def _default_name(now: int) -> str:
    return "iPhone paired " + time.strftime("%-d %b %H:%M", time.localtime(now))
