"""Let bots work in my inbox (#340): himalaya accounts set up from the Cedric app.

Hermes has no mail tool of its own. It bundles the ``himalaya`` skill (``skills/email/himalaya``,
the same file at v0.23.6 and v1.0.0): the bot runs the ``himalaya`` CLI through the Terminal tool,
reading ``~/.config/himalaya/config.toml``. This module sets that up without a terminal:

```
mail.status    → is himalaya here, which accounts, which bots may use them
mail.add       → install himalaya 1.2.0 if there's none → save the app password as a Hermes secret
                 → test with a throwaway config (list folders, fetch 1 envelope, SMTP sign-in)
                 → only then write the account into config.toml and turn the skill on
mail.test      → the same test for a saved account
mail.bots.set  → which bots may use an account (the skill on for them, off for the rest)
mail.remove    → the account out of config.toml, its secret out of .env, the skill off where unused
mail.adopt     → (#458) an account already in config.toml, set up by hand: recorded as adopted, the
                 skill on for its bots. Its block and its password stay the user's, never touched
```

Decisions, each checked in ``docs/research/inbox-himalaya.md``:

- **himalaya 1.2.0, pinned by sha256.** The bundled skill is written for 1.2's commands and config
  (``envelope list``, ``template send``, ``folder.aliases``). 2.x and 3.0 (Nov 2026) renamed
  them, and 3.0 refuses an unknown config key, so ``install.sh`` (which takes the latest) is
  never run. The binary goes to ``~/.local/bin``, which Hermes adds to the Terminal tool's PATH
  on hosts (``terminal_backends/local.py`` ``_user_local_bin_entries``, both versions).
- **Their himalaya first.** Hermes appends ``~/.local/bin`` after the gateway's PATH, so a himalaya
  the user installed comes first for the bots, and Cedric uses that same one for tests and feature
  checks (a build with ``+keyring`` or ``+oauth2`` reads those accounts). Cedric installs its copy
  only when there's no himalaya at all; a different version is reported (``other_version``), never
  installed over or beside. Its own copy carries a receipt (``.cedric-himalaya.json``) and is
  upgraded in place when a plugin update changes the pins; one without a receipt is the user's.
- **Keychain and sign-in accounts (#464).** Cedric's own build of the same upstream tag has
  ``keyring`` and ``oauth2`` on, and two patches to its mail library: sending renews an expired
  sign-in as reading does, and never sends an email again by itself when the connection breaks
  (``Tools/himalaya/``, built by ``.github/workflows/himalaya.yml``). On
  Linux a keychain needs a Secret Service on D-Bus; without one those inboxes say so and offer a
  saved password.
- **The password is a Hermes secret**, in the root home's ``.env`` as
  ``CEDRIC_MAIL_<ADDRESS>_PASSWORD``, written by Hermes's own ``save_env_value``. The toml only
  names a command that reads it back when himalaya signs in (``backend.auth.cmd`` running
  ``mail_secret.py``). The password is never in the toml, a log line, an RPC result or the
  manifest. Hermes 1.0 also masks a ``*_PASSWORD`` value in tool output. Any bot with a Terminal
  tool runs as the same user and could run that command too: Hermes has no per-bot secret
  boundary on one host, so this keeps it out of files and replies, not away from the bots.
- **One shared config.** On a host, Hermes's subprocess ``HOME`` is the real home for every bot
  (``hermes_constants.get_subprocess_home``, mode ``auto``), so every bot reads the same file.
  Which bots may use an account is enforced by ``gate`` (the ``pre_tool_call`` hook blocks any
  ``himalaya`` command from a bot that isn't chosen) plus the skill being off for the others.
- **Cedric's blocks only.** Each account Cedric adds sits between ``# >>> cedric mail …`` and
  ``# <<< cedric mail …`` lines. Anything else in the file is never touched, and an account of
  the same name written by hand is refused rather than replaced (code ``exists_by_hand``: the app
  offers to adopt it instead).
- **Hand-made accounts (#458).** ``mail.status`` lists the file's other accounts as ``found``, with
  how each gets its password (``command``, ``keyring``, ``plain``, ``oauth2``), never the secret or
  the command itself (a command can carry a password). Adopting one records it in the manifest
  (``adopted: true``, its toml name) and changes nothing in the file; Remove only forgets it. A test
  runs himalaya against the user's own file, so the user's own password setup signs in; the SMTP
  sign-in is left to the first send (Cedric doesn't hold that password).
- **The skill where it's missing.** A chosen bot without Hermes's bundled ``himalaya`` skill gets
  it through Hermes's own ``ensure_bundled_skill`` (what ``hermes skills install himalaya`` runs,
  the same in v0.23.6 and v1.0.0), then it's turned on. A bot it fails for is named; the rest go on.

Nothing here imports Hermes at module load, so the tests can run pieces without it.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import platform
import re
import shlex
import shutil
import smtplib
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

PLUGIN_ID = "cedric"
SKILL = "himalaya"

HIMALAYA_VERSION = "1.2.0"
#: #464: the release of Cedric's own build (``himalaya-v1.2.0-cedric.1`` in
#: bradr93/cedric-hermes-plugin: the same upstream tag with ``keyring`` and ``oauth2`` on, modified
#: by two patches that each archive carries). Its ``himalaya --version`` still says 1.2.0, and its
#: ``git:`` line names the release and the patches. Empty while the archives below are upstream's. ``Tools/himalaya-release.py`` writes these pins.
HIMALAYA_RELEASE_TAG = ""
#: The release archives and their sha256.
HIMALAYA_ASSETS = {
    ("linux", "x86_64"): ("himalaya.x86_64-linux.tgz",
                          "e04e6382e3e664ef34b01afa1a2216113194a2975d2859727647b22d9b36d4e4"),
    ("linux", "aarch64"): ("himalaya.aarch64-linux.tgz",
                           "643020b220991fac67726f3be11310fcf806e757feadbbab3efbddd713597872"),
    ("darwin", "aarch64"): ("himalaya.aarch64-darwin.tgz",
                            "f70230f4d92b5bdc505e0b482db32d587d28252173a34227d6167c109bfa64f7"),
    ("darwin", "x86_64"): ("himalaya.x86_64-darwin.tgz",
                           "4dd2aef8e9e0bbf20bd4aaa2db9b634377c0341070c52c0e182fd615324a6378"),
}
RELEASE_URL = "https://github.com/pimalaya/himalaya/releases/download/v{version}/{asset}"
#: Set by the end-to-end rig (no network): a folder holding the archives above. The sha256 check
#: still runs.
ARCHIVE_DIR_ENV = "CEDRIC_HIMALAYA_ARCHIVES"
MAX_ARCHIVE = 64 * 1024 * 1024

MARK_OPEN = "# >>> cedric mail: {address} (added by the Cedric app; change it there) >>>"
MARK_CLOSE = "# <<< cedric mail: {address} <<<"
MANIFEST = "mail.json"

#: How long a himalaya call in a test may take.
TEST_TIMEOUT = 40
DOWNLOAD_TIMEOUT = 90

_lock = threading.RLock()


class MailError(ValueError):
    """A refusal with a sentence for the app: shown as-is. ``code`` (and any extra fields) let the
    app offer something better than the sentence, e.g. ``exists_by_hand`` → "Use the one already
    set up"."""

    def __init__(self, message: str, *, code: Optional[str] = None, **fields):
        super().__init__(message)
        self.code = code
        self.fields = fields

    def body(self) -> dict:
        out = {"ok": False, "error": str(self)}
        if self.code:
            out["code"] = self.code
        out.update(self.fields)
        return out


# MARK: Paths


@dataclass
class Paths:
    """Where things live. ``root`` is the Hermes root home (``~/.hermes``); ``home`` is the user's
    home, where ``~/.config`` and ``~/.local/bin`` are."""
    root: Path
    home: Path = field(default_factory=Path.home)

    @property
    def config(self) -> Path:
        return self.home / ".config" / "himalaya" / "config.toml"

    @property
    def bin_dir(self) -> Path:
        return self.home / ".local" / "bin"

    @property
    def binary(self) -> Path:
        return self.bin_dir / "himalaya"

    @property
    def env(self) -> Path:
        return self.root / ".env"

    @property
    def manifest(self) -> Path:
        return self.root / "plugin-data" / PLUGIN_ID / MANIFEST


def install_root(home: Path) -> Path:
    home = Path(home)
    return home.parent.parent if home.parent.name == "profiles" else home


# MARK: Accounts


@dataclass
class Account:
    address: str
    provider: str
    imap_host: str
    imap_port: int
    imap_security: str  # tls | start-tls | none
    smtp_host: str
    smtp_port: int
    smtp_security: str
    bots: list[str] = field(default_factory=list)
    sent_folder: str = "Sent"
    save_copy: bool = True
    added_at: float = 0.0
    #: #458: set up by hand in config.toml and adopted: its block and password are the user's.
    adopted: bool = False
    #: The ``[accounts.<name>]`` key himalaya's ``--account`` takes. Cedric's own use the address.
    name: str = ""

    @property
    def toml_name(self) -> str:
        return self.name or self.address

    def public(self) -> dict:
        out = {"address": self.address, "provider": self.provider, "imap_host": self.imap_host,
               "imap_port": self.imap_port, "smtp_host": self.smtp_host, "smtp_port": self.smtp_port,
               "bots": list(self.bots), "added_at": self.added_at}
        if self.adopted:
            out.update(adopted=True, name=self.toml_name)
        return out

    @property
    def secret_key(self) -> str:
        return secret_key(self.address)


#: Where each provider's mail lives (the same presets as the app's ``EmailProvider``; Outlook.com
#: only takes a Microsoft sign-in for IMAP now, so it isn't offered).
PRESETS = {
    "gmail": dict(imap_host="imap.gmail.com", imap_port=993, imap_security="tls",
                  smtp_host="smtp.gmail.com", smtp_port=587, smtp_security="start-tls"),
    "icloud": dict(imap_host="imap.mail.me.com", imap_port=993, imap_security="tls",
                   smtp_host="smtp.mail.me.com", smtp_port=587, smtp_security="start-tls"),
}
SECURITIES = ("tls", "start-tls", "none")
_ADDRESS_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


def secret_key(address: str) -> str:
    """``CEDRIC_MAIL_BRAD_EXAMPLE_COM_PASSWORD``: a valid env name that ends in PASSWORD, so
    Hermes's redactor treats its value as a credential."""
    slug = re.sub(r"[^A-Z0-9]+", "_", address.upper()).strip("_")
    return f"CEDRIC_MAIL_{slug}_PASSWORD"


def account_from(params: dict) -> Account:
    """The account a ``mail.add`` asks for, checked. Raises ``MailError`` with the app's words."""
    address = str(params.get("address") or "").strip()
    if not _ADDRESS_RE.match(address) or len(address) > 254:
        raise MailError("Enter the inbox's email address")
    provider = str(params.get("provider") or "other").lower()
    if provider == "outlook":
        raise MailError("Outlook.com needs a Microsoft sign-in, which himalaya's app passwords can't do")
    preset = dict(PRESETS.get(provider, {}))
    for key in ("imap_host", "smtp_host"):
        if params.get(key):
            preset[key] = str(params[key]).strip()
    for key in ("imap_port", "smtp_port"):
        if params.get(key) is not None:
            try:
                preset[key] = int(params[key])
            except (TypeError, ValueError):
                raise MailError("Ports are numbers, like 993") from None
    for key in ("imap_security", "smtp_security"):
        if params.get(key):
            preset[key] = str(params[key])
    preset.setdefault("imap_port", 993)
    preset.setdefault("imap_security", "tls")
    preset.setdefault("smtp_port", 587)
    preset.setdefault("smtp_security", "start-tls")
    for key in ("imap_host", "smtp_host"):
        if not _HOST_RE.match(str(preset.get(key) or "")):
            raise MailError("Fill in the mail servers")
    for key in ("imap_port", "smtp_port"):
        if not 0 < int(preset[key]) < 65536:
            raise MailError("Ports are numbers, like 993")
    for key in ("imap_security", "smtp_security"):
        if preset[key] not in SECURITIES:
            raise MailError("Security is tls, start-tls or none")
    known = provider if provider in PRESETS else "other"
    return Account(address=address, provider=known, **preset)


def password_from(params: dict) -> str:
    password = str(params.get("password") or "").replace(" ", "")
    if not password:
        raise MailError("Paste the app password")
    if any(c in password for c in "\r\n\x00"):
        raise MailError("That app password has a line break in it. Paste it again")
    return password


# MARK: Manifest


def load_accounts(paths: Paths) -> list[Account]:
    try:
        data = json.loads(paths.manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for row in data.get("accounts") or []:
        try:
            out.append(Account(**{k: row[k] for k in row if k in Account.__dataclass_fields__}))
        except TypeError:
            continue
    return out


def save_accounts(paths: Paths, accounts: list[Account]) -> None:
    from dataclasses import asdict

    paths.manifest.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(paths.manifest, json.dumps({"accounts": [asdict(a) for a in accounts]}, indent=2) + "\n",
                  mode=0o600)


def allowed_bots(paths: Paths) -> set[str]:
    return {b for a in load_accounts(paths) for b in a.bots}


# MARK: The toml


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)  # a TOML basic string is a JSON string here


def auth_command(paths: Paths, key: str) -> str:
    """The command himalaya runs to get the password: Hermes's Python reading the root ``.env``."""
    helper = Path(__file__).resolve().parent / "mail_secret.py"
    return " ".join(shlex.quote(str(p)) for p in (sys.executable, "-I", helper, paths.env, key))


def account_block(account: Account, paths: Paths, *, default: bool) -> str:
    cmd = auth_command(paths, account.secret_key)
    lines = [
        MARK_OPEN.format(address=account.address),
        f"[accounts.{_toml_str(account.address)}]",
        f"email = {_toml_str(account.address)}",
    ]
    if default:
        lines.append("default = true")
    lines += [
        'backend.type = "imap"',
        f"backend.host = {_toml_str(account.imap_host)}",
        f"backend.port = {account.imap_port}",
        f"backend.encryption.type = {_toml_str(account.imap_security)}",
        f"backend.login = {_toml_str(account.address)}",
        'backend.auth.type = "password"',
        f"backend.auth.cmd = {_toml_str(cmd)}",
        'message.send.backend.type = "smtp"',
        f"message.send.backend.host = {_toml_str(account.smtp_host)}",
        f"message.send.backend.port = {account.smtp_port}",
        f"message.send.backend.encryption.type = {_toml_str(account.smtp_security)}",
        f"message.send.backend.login = {_toml_str(account.address)}",
        'message.send.backend.auth.type = "password"',
        f"message.send.backend.auth.cmd = {_toml_str(cmd)}",
        # Gmail files sent mail itself; a second copy would fail on "Sent" and invite a retry that
        # sends twice (the skill's own warning). Other servers get the Sent folder the test found.
        f"message.send.save-copy = {'true' if account.save_copy else 'false'}",
        'folder.aliases.inbox = "INBOX"',
        f"folder.aliases.sent = {_toml_str(account.sent_folder)}",
        MARK_CLOSE.format(address=account.address),
    ]
    return "\n".join(lines) + "\n"


def _parse(text: str) -> dict:
    import tomllib

    return tomllib.loads(text)


def _strip_block(text: str, address: str) -> tuple[str, bool]:
    start, end = MARK_OPEN.format(address=address), MARK_CLOSE.format(address=address)
    out, inside, found = [], False, False
    for line in text.splitlines(keepends=True):
        if line.rstrip("\n") == start:
            inside, found = True, True
            continue
        if inside:
            if line.rstrip("\n") == end:
                inside = False
            continue
        out.append(line)
    return "".join(out), found


def write_account(paths: Paths, account: Account) -> None:
    """Adds or replaces Cedric's block for this account. Refuses a file it can't read as TOML and
    an account of that name written by someone else."""
    text = paths.config.read_text(encoding="utf-8") if paths.config.is_file() else ""
    rest, _ = _strip_block(text, account.address)
    try:
        others = _parse(rest).get("accounts") or {}
    except Exception:
        raise MailError(f"{paths.config} isn't valid TOML, so Cedric won't change it. Fix or move it, then try again") from None
    match = _match_hand_made(_hand_made_rows(others), account.address)
    if match:
        raise _exists_by_hand(paths, match)
    has_default = any(isinstance(v, dict) and v.get("default") for v in others.values())
    block = account_block(account, paths, default=not has_default)
    new = (rest.rstrip("\n") + "\n\n" if rest.strip() else "") + block
    _parse(new)  # never write a file himalaya can't load
    paths.config.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(paths.config, new, mode=0o600)


_ANY_OPEN = "# >>> cedric mail: "
_ANY_CLOSE = "# <<< cedric mail: "


def _strip_all_blocks(text: str) -> str:
    """The file without any of Cedric's blocks: what the user wrote."""
    out, inside = [], False
    for line in text.splitlines(keepends=True):
        if not inside and line.startswith(_ANY_OPEN):
            inside = True
            continue
        if inside:
            if line.startswith(_ANY_CLOSE):
                inside = False
            continue
        out.append(line)
    return "".join(out)


def _auth_kind(auth) -> str:
    """How a backend gets its password, named, never the value: ``command`` (``auth.cmd``, which
    may itself hold a password, so it's never returned), ``keyring``, ``plain`` (``auth.raw``),
    ``oauth2``, ``none`` or ``unknown``."""
    if not isinstance(auth, dict):
        return "none" if auth is None else "unknown"
    if str(auth.get("type") or "").lower() == "oauth2" or "oauth2" in auth:
        return "oauth2"
    for key, kind in (("cmd", "command"), ("command", "command"), ("keyring", "keyring"), ("raw", "plain")):
        if key in auth:
            return kind
    return "unknown"


def _uses_keyring(auth) -> bool:
    """Whether signing in reads the keychain. himalaya looks there for any secret left out, except
    an OAuth client secret, which is optional. Tokens given as ``cmd`` or ``raw`` work headless."""
    kind = _auth_kind(auth)
    if kind != "oauth2":
        return kind == "keyring" or (kind == "unknown" and isinstance(auth, dict))

    def here(secret) -> bool:
        return isinstance(secret, dict) and bool({"cmd", "command", "raw"} & set(secret))

    return (not here(auth.get("access-token")) or not here(auth.get("refresh-token"))
            or ("client-secret" in auth and not here(auth["client-secret"])))


def _hand_made_rows(accounts: dict) -> list[dict]:
    """``[accounts.<name>]`` tables as rows the app may see: address, name, backends, how the
    password is found. Dotted keys and nested tables parse the same (``tomllib``)."""
    rows = []
    for name, table in (accounts or {}).items():
        if not isinstance(table, dict):
            continue
        backend = table.get("backend") if isinstance(table.get("backend"), dict) else {}
        message = table.get("message") if isinstance(table.get("message"), dict) else {}
        send = message.get("send") if isinstance(message.get("send"), dict) else {}
        send_backend = send.get("backend") if isinstance(send.get("backend"), dict) else {}
        email = table.get("email")
        address = str(email) if isinstance(email, str) and email.strip() else str(name)
        row = {"name": str(name), "address": address.strip(),
               "backend": str(backend.get("type") or "unknown"),
               "send_backend": str(send_backend.get("type") or "none"),
               "auth": _auth_kind(backend.get("auth")) if backend.get("type") == "imap" else "none",
               "send_auth": _auth_kind(send_backend.get("auth")) if send_backend.get("type") == "smtp" else "none",
               "default": bool(table.get("default"))}
        if any(_uses_keyring(b.get("auth")) for b in (backend, send_backend)):
            row["uses_keyring"] = True
        if isinstance(table.get("display-name"), str):
            row["display_name"] = table["display-name"]
        if backend.get("type") == "imap":
            if isinstance(backend.get("host"), str):
                row["imap_host"] = backend["host"]
            if isinstance(backend.get("port"), int):
                row["imap_port"] = backend["port"]
        if send_backend.get("type") == "smtp":
            if isinstance(send_backend.get("host"), str):
                row["smtp_host"] = send_backend["host"]
            if isinstance(send_backend.get("port"), int):
                row["smtp_port"] = send_backend["port"]
        rows.append(row)
    return rows


def hand_made(paths: Paths) -> list[dict]:
    """Accounts in config.toml that Cedric didn't write. Raises ``MailError`` (code
    ``config_invalid``) for a file that isn't TOML: then nothing in it is touched or adopted."""
    if not paths.config.is_file():
        return []
    try:
        text = paths.config.read_text(encoding="utf-8")
        parsed = _parse(_strip_all_blocks(text))
    except Exception:
        raise MailError(f"{paths.config} isn't valid TOML, so Cedric won't change it. Fix or move it, then try again",
                        code="config_invalid") from None
    return _hand_made_rows(parsed.get("accounts") or {})


def _match_hand_made(rows: list[dict], address: str, name: Optional[str] = None) -> Optional[dict]:
    """The hand-made account for an address (its ``email``, or its table name), case aside. With
    two of the same address, ``name`` picks one; without it the first in the file."""
    wanted = address.strip().lower()
    hits = [r for r in rows if r["address"].lower() == wanted or r["name"].lower() == wanted]
    if name:
        hits = [r for r in hits if r["name"] == name]
    return hits[0] if hits else None


def _exists_by_hand(paths: Paths, row: dict) -> MailError:
    return MailError(f"{row['address']} is already set up in himalaya on this server, outside Cedric",
                     code="exists_by_hand", address=row["address"], name=row["name"])


def remove_account_block(paths: Paths, address: str) -> bool:
    if not paths.config.is_file():
        return False
    text = paths.config.read_text(encoding="utf-8")
    rest, found = _strip_block(text, address)
    if found:
        rest = re.sub(r"\n{3,}", "\n\n", rest)
        _atomic_write(paths.config, rest if rest.strip() else "", mode=0o600)
    return found


def _atomic_write(path: Path, text: str, *, mode: int) -> None:
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), mode)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# MARK: Secrets (Hermes's .env)


def _in_home(home: Path, fn: Callable[[], object]) -> object:
    """``fn()`` with ``home`` bound as Hermes's home, in a fresh thread (``bots._in_home``)."""
    from .bots import _in_home as bound

    return bound(home, fn)


def save_secret(paths: Paths, key: str, value: str) -> None:
    def run():
        from hermes_cli.config import save_env_value

        save_env_value(key, value, env_path=paths.env)

    _in_home(paths.root, run)


def remove_secret(paths: Paths, key: str) -> None:
    def run():
        from hermes_cli.config import remove_env_value

        remove_env_value(key)

    _in_home(paths.root, run)


# MARK: The binary


def _machine() -> Optional[tuple[str, str]]:
    system = platform.system().lower()
    arch = platform.machine().lower()
    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(arch, arch)
    key = (system, arch)
    return key if key in HIMALAYA_ASSETS else None


def _version_of(binary: Path) -> Optional[str]:
    try:
        out = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"v?(\d+\.\d+\.\d+)", out)
    return m.group(1) if m else None


def bots_himalaya(paths: Paths) -> Optional[Path]:
    """The himalaya the bots run: the first on the Terminal tool's PATH. Hermes appends
    ``~/.local/bin`` after the gateway's own PATH (``_append_missing_sane_path_entries``, both
    versions), so a himalaya the user put anywhere on PATH comes before Cedric's."""
    entries = [e for e in os.environ.get("PATH", "").split(os.pathsep) if e]
    if str(paths.bin_dir) not in entries:
        entries.append(str(paths.bin_dir))
    found = shutil.which("himalaya", path=os.pathsep.join(entries))
    return Path(found) if found else None


def _receipt(paths: Paths, binary: Path) -> Optional[str]:
    """The sha256 of the archive Cedric installed ``binary`` from, or ``None`` when it isn't provably
    Cedric's: a himalaya in ``~/.local/bin`` can be the user's own, so its place proves nothing.
    Only an unchanged file with Cedric's receipt beside it is ever upgraded."""
    if binary != paths.binary or binary.is_symlink():
        return None
    try:
        receipt = json.loads((paths.bin_dir / ".cedric-himalaya.json").read_text())
        if (isinstance(receipt, dict) and receipt.get("inode") == binary.stat().st_ino
                and receipt.get("sha256") == hashlib.sha256(binary.read_bytes()).hexdigest()):
            return receipt.get("asset")
    except (OSError, ValueError):
        pass
    return None


def himalaya_state(paths: Paths) -> dict:
    """Which himalaya the bots run, and whether it's one the skill works with. The user's own setup
    is the source of truth: a himalaya they put on PATH is used as it is, and Cedric's copy in
    ``~/.local/bin`` is only for a server that has none.

    ``state``: ``ok`` (a 1.2 comes first: ``source`` says ``theirs`` or ``cedric``), ``missing``
    (no himalaya at all: Cedric installs 1.2), ``other_version`` (their himalaya isn't 1.2, so the
    skill's commands would break; ``other`` names it, and nothing is installed over or beside it),
    ``unsupported`` (none here and no 1.2 build for this machine). ``path`` is the one in use, or
    where Cedric would put it."""
    chosen = bots_himalaya(paths)
    result = {"wanted": HIMALAYA_VERSION, "version": None, "path": str(paths.binary),
              "release_tag": HIMALAYA_RELEASE_TAG}
    if chosen is None:
        result["state"] = "unsupported" if _machine() is None else "missing"
        return result
    version = _version_of(chosen)
    if version and version.startswith("1.2."):
        result.update(state="ok", version=version, path=str(chosen),
                      source="cedric" if _receipt(paths, chosen) else "theirs")
        return result
    result.update(state="other_version", other={"path": str(chosen), "version": version or "unknown"})
    return result


#: What the pinned archives are built with (``himalaya --version``). Upstream's have no ``keyring``
#: and no ``oauth2``: a config with one account that uses either can't be read at all by that build
#: ("missing `keyring` cargo feature"). Cedric's own build has both.
RELEASE_FEATURES = frozenset({"pgp-commands", "wizard", "maildir", "smtp", "sendmail", "imap"}
                             | ({"keyring", "oauth2"} if HIMALAYA_RELEASE_TAG else set()))


def _install_features(paths: Paths, state: dict) -> frozenset:
    """The features the bots will have once an add or adopt has installed or upgraded himalaya."""
    if _outdated(paths, state):
        return RELEASE_FEATURES
    return binary_features(usable_binary(paths))


def _outdated(paths: Paths, state: dict) -> bool:
    """Cedric's own copy, from another archive than the one pinned now."""
    machine = _machine()
    return (state.get("source") == "cedric" and machine is not None
            and _receipt(paths, paths.binary) != HIMALAYA_ASSETS[machine][1])


def binary_features(binary: Optional[Path]) -> frozenset:
    """The cargo features a himalaya was built with, from its ``--version``; the release's when
    there's none yet (it's what Cedric would install)."""
    if binary is None:
        return RELEASE_FEATURES
    try:
        out = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    return frozenset(re.findall(r"\+([a-z0-9-]+)", out.splitlines()[0] if out else ""))


def needs(row: dict) -> list[str]:
    """The himalaya build features an account needs beyond IMAP and SMTP."""
    out = set()
    for key in ("auth", "send_auth"):
        if row.get(key) in ("keyring", "oauth2"):
            out.add(row[key])
    if row.get("backend") == "notmuch":
        out.add("notmuch")
    return sorted(out)


def usable_binary(paths: Paths) -> Optional[Path]:
    """The himalaya 1.2 Cedric runs: the one the bots run (``bots_himalaya``), so a test, a feature
    check and the bots all see the same program. ``None`` when that isn't a 1.2."""
    chosen = bots_himalaya(paths)
    if chosen and (_version_of(chosen) or "").startswith("1.2."):
        return chosen
    return None


def _other_version_error(state: dict) -> MailError:
    other = state.get("other") or {}
    return MailError(f"The himalaya on this server ({other.get('path', 'himalaya')}) is version "
                     f"{other.get('version', 'unknown')}, and Hermes's skill needs {HIMALAYA_VERSION[:3]}. "
                     "Cedric won't install another copy beside it. Change it to "
                     f"{HIMALAYA_VERSION[:3]}, then try again",
                     code="other_version", other=other)


def install_himalaya(paths: Paths) -> dict:
    """Install only if absent, or refresh our own verified copy in place."""
    state = himalaya_state(paths)
    if state.get("source") == "theirs":
        return state
    if state["state"] == "other_version":
        raise _other_version_error(state)
    machine = _machine()
    if machine is None:
        raise MailError(f"himalaya {HIMALAYA_VERSION} has no build for {platform.system()} {platform.machine()}")
    asset, digest = HIMALAYA_ASSETS[machine]
    previous = _receipt(paths, paths.binary)
    if previous == digest:
        return state
    if os.path.lexists(paths.binary) and not previous:
        raise MailError("There’s already a file where himalaya would go. Cedric left it alone")
    data = _archive(asset)
    if hashlib.sha256(data).hexdigest() != digest:
        raise MailError("The himalaya download didn't match its checksum, so it wasn't installed")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        member = next((m for m in archive.getmembers() if m.isfile() and m.name.lstrip("./") == "himalaya"), None)
        if member is None:
            raise MailError("The himalaya download had no program in it")
        binary = archive.extractfile(member).read()
    paths.bin_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=paths.bin_dir, prefix=".himalaya.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(binary)
            os.fchmod(f.fileno(), 0o755)
        # A download can take minutes. Check again before touching the destination.
        if bots_himalaya(paths) not in (None, paths.binary) or _receipt(paths, paths.binary) != previous:
            raise MailError("The himalaya installation changed during download. Try again")
        if previous:
            os.replace(tmp, paths.binary)
        else:
            try:
                os.link(tmp, paths.binary)  # fails, atomically, if another installer got there first
                Path(tmp).unlink()
            except FileExistsError:
                raise MailError("The himalaya installation changed during download. Try again") from None
            except OSError:  # no hard links on this disk
                os.replace(tmp, paths.binary)
        receipt = {"asset": digest, "inode": paths.binary.stat().st_ino,
                   "sha256": hashlib.sha256(binary).hexdigest()}
        _atomic_write(paths.bin_dir / ".cedric-himalaya.json", json.dumps(receipt), mode=0o600)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    logger.info("cedric: installed himalaya %s in %s", HIMALAYA_VERSION, paths.bin_dir)
    return himalaya_state(paths)


def ready_himalaya(paths: Paths, need: set) -> None:
    """Installs himalaya, or upgrades Cedric's own copy. When the upgrade fails (offline, say) and
    the copy already here can do what's needed, it goes on with that one."""
    try:
        install_himalaya(paths)
    except MailError:
        if himalaya_state(paths).get("source") != "cedric" or not need <= binary_features(usable_binary(paths)):
            raise


def refresh_himalaya(paths: Paths) -> None:
    """#464: once per gateway start. After a plugin update with new pins, brings Cedric's own copy up
    to them. Never installs a first copy, and never touches the user's. A failure waits for the next
    start (or the next inbox added)."""
    try:
        if _outdated(paths, himalaya_state(paths)):
            with _lock:
                install_himalaya(paths)
    except Exception as e:
        logger.warning("cedric: himalaya wasn't updated: %s", e)


def _archive(asset: str) -> bytes:
    local = os.environ.get(ARCHIVE_DIR_ENV)
    if local:
        try:
            return (Path(local) / asset).read_bytes()
        except OSError:
            raise MailError(f"{asset} isn't in {local}") from None
    url = RELEASE_URL.format(version=HIMALAYA_VERSION, asset=asset)
    try:
        with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT) as response:
            data = response.read(MAX_ARCHIVE + 1)
    except Exception as e:
        raise MailError(f"Couldn't download himalaya from GitHub ({type(e).__name__}). Check the server's internet connection") from None
    if len(data) > MAX_ARCHIVE:
        raise MailError("The himalaya download was too big, so it wasn't installed")
    return data


# MARK: Test


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def himalaya_reason(stderr: str) -> str:
    """The deepest line of himalaya's error chain (``   3: unexpected NO response: …``), which is
    the server's own words, without colours or the ``Note:`` lines."""
    text = _ANSI.sub("", stderr or "")
    chain = re.findall(r"^\s*\d+:\s*(.+)$", text, flags=re.M)
    feature = re.search(r"missing `[a-z0-9-]+` cargo feature", text)
    if chain:
        return chain[-1].strip() + (f": {feature.group(0)}" if feature else "")
    lines = [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith(("Note", "Error:"))]
    return lines[-1] if lines else "himalaya stopped without saying why"


KEYRING_EMPTY = ("This inbox's password or sign-in isn't in the keychain on this server. Set it up again in "
                 "himalaya there, or switch the inbox to a saved app password, then try again")
KEYRING_HELP = ("This server has no unlocked keychain. Unlock it or switch this inbox to a saved "
                "app password on the server, then try again")


KEYCHAIN_ASKS = ("himalaya didn't get this inbox's password. The Mac may be asking on its own screen to let "
                 "himalaya use the keychain: choose Always Allow there, then try again")


def keyring_available() -> bool:
    """Whether himalaya can reach a keychain here. On Linux that's a Secret Service on the session
    D-Bus, which a headless server usually lacks. A locked keychain only shows when it's read
    (``plain_reason``)."""
    if platform.system() != "Linux":
        return True
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    env = dict(os.environ)
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        if not (runtime / "bus").exists():
            return False
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime}/bus"  # where himalaya looks too
    # Peer.Ping also lets D-Bus start an installed service on demand.
    for command in (["busctl", "--user", "call", "org.freedesktop.secrets", "/org/freedesktop/secrets",
                     "org.freedesktop.DBus.Peer", "Ping"],
                    ["dbus-send", "--session", "--print-reply", "--dest=org.freedesktop.secrets",
                     "/org/freedesktop/secrets", "org.freedesktop.DBus.Peer.Ping"]):
        try:
            return subprocess.run(command, capture_output=True, timeout=5, env=env).returncode == 0
        except FileNotFoundError:
            continue
        except (OSError, subprocess.SubprocessError):
            return False
    return True  # no probe installed: let himalaya try


def plain_reason(raw: str, account: Account, step: str) -> str:
    """Hermes's (here: the mail server's) reason, led by a plain sentence the person can act on."""
    low = raw.lower()
    feature = re.search(r"missing `([a-z0-9-]+)` cargo feature", raw)
    if feature:
        what = {"keyring": "keyring passwords", "oauth2": "OAuth sign-ins"}.get(feature.group(1), feature.group(1))
        return (f"himalaya on this server can't read config.toml: an account in it uses {what}, and this "
                f"himalaya wasn't built with them. The server said: {raw}")
    if "refresh access token" in low:
        return ("Its Google or Microsoft sign-in couldn't be renewed. Sign in to this inbox again in himalaya on "
                f"the server. The server said: {raw}")
    if "no matching entry found" in low:
        return KEYRING_EMPTY
    if any(term in low for term in ("no secret service", "org.freedesktop.secrets", "object locked",
                                    "prompt dismissed", "secret from keyring", "secret to keyring",
                                    "user interaction is not allowed")):
        return KEYRING_HELP
    host = (account.smtp_host if step == "smtp" else account.imap_host) or "the mail server"
    if any(w in low for w in ("authenticationfailed", "invalid credentials", "authentication failed",
                              "username and password not accepted", "535", "login failed", "no response")):
        lead = "The address or app password wasn't accepted"
    elif any(w in low for w in ("connection refused", "could not connect", "cannot connect", "timed out",
                                "failed to lookup", "dns", "no such host", "name or service")):
        lead = f"Couldn't reach {host}"
    elif any(w in low for w in ("certificate", "tls", "ssl", "handshake")):
        lead = f"Couldn't set up a secure connection to {host}"
    else:
        lead = "The test didn't finish"
    return f"{lead}. The server said: {raw}"


RENEW_FAILED = ("Cedric: this inbox's Google or Microsoft sign-in couldn't be renewed.{sent} Don't run it again on your "
                "own. Tell the person; if it keeps happening, they need to sign in to this inbox again in himalaya "
                "on the server.")
#: "may already have been sent" is what the app looks for in the bot's reply (``EmailSends``), so the
#: card says "Might have sent" and not "Sent".
SEND_UNSURE = ("Cedric: the connection to the mail server broke while this email was being sent, so it may already "
               "have been sent. Don't send it again on your own. Tell the person \"It may already have been sent\", "
               "and that a copy in their Sent folder means it went, but no copy doesn't prove it didn't. They "
               "decide whether to send it again.")


def explain_output(command: str, output: str) -> Optional[str]:
    """``transform_terminal_output`` (#464): when a bot's himalaya call ends because a sign-in couldn't be
    renewed, or the connection broke during a send, puts that in plain words above himalaya's own
    error. ``None`` leaves the output alone."""
    if "himalaya" not in (command or "") or not isinstance(output, str) or not himalaya_calls(command):
        return None
    chain = re.findall(r"^\s*\d+:\s*(.+)$", _ANSI.sub("", output), flags=re.M)
    # A server that answers with a refusal ("Unexpected reply") didn't take it, so that isn't here.
    if re.search(r"^cannot send message(: request timed out$|\n(I/O error|Connection timeout|Unparseable SMTP reply))",
                 "\n".join(chain), flags=re.M):
        return SEND_UNSURE + "\n\n" + output
    if not any(re.match(r"cannot refresh (oauth2? )?access token", line) for line in chain):
        return None
    # himalaya signs in to send before it sends, and this exact line is only that step's.
    sent = " Nothing was sent." if chain[-1].strip() == "cannot refresh access token" else ""
    return RENEW_FAILED.format(sent=sent) + "\n\n" + output


def _redact(text: str, password: str) -> str:
    return text.replace(password, "•••") if password else text


def run_himalaya(paths: Paths, config: Path, *args: str, timeout: float = TEST_TIMEOUT,
                 binary: Optional[Path] = None, data: Optional[str] = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RUST_LOG", "HIMALAYA_"))}
    env["HOME"] = str(paths.home)
    binary = binary or usable_binary(paths) or paths.binary
    return subprocess.run([str(binary), "-c", str(config), *args], capture_output=True, text=True,
                          timeout=timeout, env=env, input=data, stdin=subprocess.DEVNULL if data is None else None)


def draft(paths: Paths, params: dict, *, check=False) -> dict:
    """Save one plain MIME reply. Never run template markup from a card through MML."""
    import email.policy
    from email.message import EmailMessage
    from email.parser import BytesHeaderParser
    from email.utils import formatdate, make_msgid

    account = _find(paths, params)
    if params.get("profile") not in account.bots:
        raise MailError("This bot can't use that inbox")
    binary = usable_binary(paths)
    if not binary:
        raise MailError("This inbox needs himalaya 1.2")
    try:
        config = _parse(paths.config.read_text())["accounts"][account.toml_name]
        if (config["email"].lower() != account.address.lower() or config["backend"]["type"] != "imap"):
            raise MailError("Check this inbox's IMAP settings")
        alias = config.get("folder", {}).get("aliases", {}).get("drafts")
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        raise MailError("Check this inbox's IMAP settings") from None
    folder, _, uid = str(params.get("thread") or "").rpartition("/")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", uid) or any(c in folder for c in "\r\n\0"):
        raise MailError("Couldn't find the original email")
    if check:
        return {"ok": True}

    def run(*args, data=None):
        return run_himalaya(paths, paths.config, *args, "--account", account.toml_name, binary=binary, data=data)

    message = EmailMessage(policy=email.policy.SMTP)
    saving = False
    try:
        message["From"] = account.address
        message["To"] = params["to"]
        message["Subject"] = params.get("subject") or ""
        message["Date"] = formatdate()
        message["Message-ID"] = make_msgid(domain=account.address.split("@")[-1])
        message.set_content(params["body"], cte="base64")
        listed = run("folder", "list", "--output", "json")
        if listed.returncode:
            raise MailError("Couldn't reach the inbox")
        folders = {f["name"]: f.get("desc", "") for f in json.loads(listed.stdout)}
        target = alias or next((name for name, desc in folders.items() if "\\Drafts" in desc),
                               "[Gmail]/Drafts" if "[Gmail]/Drafts" in folders else "Drafts")
        if target not in folders:
            raise MailError("Drafts folder not found")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "original.eml"
            result = run("message", "export", uid, "--folder", folder or "INBOX", "--full", "-d", str(path))
            if result.returncode or not path.is_file():
                raise MailError("Couldn't find the original email")
            with path.open("rb") as original:
                parent = BytesHeaderParser(policy=email.policy.default).parse(original)
        pattern = r"<[^<>\s@]+@[^<>\s@]+>"
        mid = str(parent.get("Message-ID", "")).strip()
        if not re.fullmatch(pattern, mid) or (params.get("message_id") and params["message_id"] != mid):
            raise MailError("Couldn't match the original email")
        refs = re.findall(pattern, str(parent.get("References") or parent.get("In-Reply-To") or ""))
        message["In-Reply-To"] = mid
        message["References"] = " ".join([*refs, mid])
        raw = message.as_string()
        saving = True
        saved = run("message", "save", "--folder", target, data=raw)
        if saved.returncode:
            return {"ok": False, "error": "The mail server refused the draft"}
        # APPEND is complete. Never invite another save if only the Draft flag failed.
        match = re.search(r"Message (\d+) successfully saved", saved.stdout)
        if not match or run("flag", "add", match[1], "--folder", target, "draft").returncode:
            return {"ok": False, "code": "interrupted"}
        return {"ok": True, "saved_at": time.time()}
    except MailError:
        raise
    except (KeyError, TypeError, ValueError, OSError, subprocess.TimeoutExpired):
        if saving:
            return {"ok": False, "code": "interrupted"}
        raise MailError("Couldn't read the reply or the original email") from None


def test_account(paths: Paths, account: Account, password: Optional[str], *, config: Optional[Path] = None,
                 binary: Optional[Path] = None, keychain: bool = False) -> dict:
    """List the folders, fetch one envelope, then sign in to SMTP (no mail is sent).
    ``{ok, folders, envelope?, reason?, step?}``; the password never appears in it. With no
    password (an adopted account: its own config signs in) the SMTP sign-in is skipped and the
    result says ``smtp: "not_checked"``."""
    # On a Mac, a password another program put in the keychain opens a dialog on the Mac's own screen.
    silent = (KEYCHAIN_ASKS if keychain and platform.system() == "Darwin" else
              f"Couldn't reach {account.imap_host or 'the mail server'}. It didn't answer in {TEST_TIMEOUT} seconds")
    owned = config is None
    if owned:
        fd, name = tempfile.mkstemp(prefix=".cedric-mail-test.", suffix=".toml", dir=paths.root)
        os.close(fd)
        config = Path(name)
        os.chmod(config, 0o600)
        config.write_text(account_block(account, paths, default=True), encoding="utf-8")
    try:
        try:
            folders = run_himalaya(paths, config, "folder", "list", "--account", account.toml_name, "--output", "json",
                                   binary=binary)
        except subprocess.TimeoutExpired:
            return {"ok": False, "step": "imap", "reason": silent}
        if folders.returncode != 0:
            raw = _redact(himalaya_reason(folders.stderr), password)
            return {"ok": False, "step": "imap", "reason": plain_reason(raw, account, "imap")}
        try:
            names = [str(f.get("name")) for f in json.loads(folders.stdout or "[]") if isinstance(f, dict)]
            descs = {str(f.get("name")): str(f.get("desc") or "") for f in json.loads(folders.stdout or "[]")
                     if isinstance(f, dict)}
        except ValueError:
            names, descs = [], {}
        account.sent_folder = sent_folder(names, descs, account.provider)
        try:
            envelopes = run_himalaya(paths, config, "envelope", "list", "--account", account.toml_name,
                                     "--page-size", "1", "--output", "json", binary=binary)
        except subprocess.TimeoutExpired:
            return {"ok": False, "step": "imap", "reason": silent}
        if envelopes.returncode != 0:
            raw = _redact(himalaya_reason(envelopes.stderr), password)
            return {"ok": False, "step": "imap", "reason": plain_reason(raw, account, "imap"), "folders": len(names)}
        envelope = None
        try:
            rows = json.loads(envelopes.stdout or "[]")
            if rows and isinstance(rows[0], dict):
                envelope = {"subject": rows[0].get("subject"), "date": rows[0].get("date")}
        except ValueError:
            pass
        if password is None:
            return {"ok": True, "folders": len(names), "envelope": envelope, "smtp": "not_checked"}
        smtp = smtp_check(account, password)
        if smtp:
            return {"ok": False, "step": "smtp", "reason": plain_reason(_redact(smtp, password), account, "smtp"),
                    "folders": len(names)}
        return {"ok": True, "folders": len(names), "envelope": envelope}
    finally:
        if owned:
            config.unlink(missing_ok=True)


def sent_folder(names: list[str], descs: dict[str, str], provider: str) -> str:
    """The folder himalaya saves a sent copy in: the one the server marks ``\\Sent``, else a usual
    name, else ``Sent``."""
    for name in names:
        if "\\sent" in descs.get(name, "").lower():
            return name
    for wanted in ("Sent", "Sent Messages", "Sent Items", "Sent Mail", "INBOX.Sent"):
        for name in names:
            if name.lower() == wanted.lower():
                return name
    return "Sent"


def smtp_check(account: Account, password: str) -> Optional[str]:
    """Signs in to the SMTP server and leaves: ``None`` when it took the password, else why not."""
    context = ssl.create_default_context()
    try:
        if account.smtp_security == "tls":
            server = smtplib.SMTP_SSL(account.smtp_host, account.smtp_port, timeout=20, context=context)
        else:
            server = smtplib.SMTP(account.smtp_host, account.smtp_port, timeout=20)
        with server:
            server.ehlo()
            if account.smtp_security == "start-tls":
                server.starttls(context=context)
                server.ehlo()
            server.login(account.address, password)
        return None
    except smtplib.SMTPAuthenticationError as e:
        detail = e.smtp_error.decode(errors="replace") if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
        return f"{e.smtp_code} {detail}".strip()
    except (OSError, smtplib.SMTPException) as e:
        return f"{type(e).__name__}: {e}"


# MARK: Bots and the skill


def _profile_names(root: Path) -> dict[str, Path]:
    from .handoffs import roster

    return {name: home for name, home in roster(root)}


def _skill_present(home: Path) -> bool:
    skills = Path(home) / "skills"
    return any(p.parent.name == SKILL for p in skills.rglob("SKILL.md")) if skills.is_dir() else False


def _skill_disabled(home: Path) -> Optional[bool]:
    def run():
        from hermes_cli.config import load_config

        return SKILL in _disabled(load_config())

    try:
        return bool(_in_home(home, run))
    except Exception as e:
        logger.debug("cedric: couldn't read %s's skills: %s", home, e)
        return None


def _disabled(config: dict) -> set[str]:
    """``skills.disabled`` as Hermes reads it (``skills_config.get_disabled_skills``, private, so
    rebuilt from the public config API): a list, a bare name, or a JSON list in a string."""
    skills = config.get("skills") if isinstance(config.get("skills"), dict) else {}
    value = skills.get("disabled")
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            value = parsed if isinstance(parsed, list) else [value]
        except ValueError:
            value = [value]
    if not isinstance(value, (list, tuple, set)):
        return set()
    return {str(v).strip() for v in value if str(v).strip()}


def set_skill(home: Path, enabled: bool) -> None:
    """What the dashboard's ``PUT /api/skills/toggle`` does, with that bot's home bound, through
    the public ``hermes_cli.config`` (``load_config`` / ``save_config``)."""
    def run():
        from hermes_cli.config import load_config, save_config

        config = load_config()
        disabled = _disabled(config)
        if enabled == (SKILL not in disabled):
            return
        if enabled:
            disabled.discard(SKILL)
        else:
            disabled.add(SKILL)
        skills = config.get("skills") if isinstance(config.get("skills"), dict) else {}
        config["skills"] = skills
        skills["disabled"] = sorted(disabled)
        save_config(config)

    _in_home(home, run)


def _plugin_on(home: Path) -> bool:
    from . import _records_in

    return _records_in(home)


def bot_rows(paths: Paths) -> list[dict]:
    """Every bot: may it use the inbox, does it have the skill and Cedric's plugin (the plugin's hook
    is what gates sending, so a bot without it can't be chosen)."""
    chosen = allowed_bots(paths)
    rows = []
    for name, home in _profile_names(paths.root).items():
        disabled = _skill_disabled(home)
        rows.append({"bot": name, "chosen": name in chosen, "plugin": _plugin_on(home),
                     "skill": "missing" if not _skill_present(home) else ("off" if disabled else "on")})
    return rows


def ensure_skill(home: Path) -> Optional[str]:
    """Hermes's bundled himalaya skill into this bot's skills folder, the way ``hermes skills
    install himalaya`` does it (``tools.skills_sync_bundled_ops.ensure_bundled_skill``, the same
    in v0.23.6 and v1.0.0). ``None`` when it's there now, else why not, in plain words."""
    def run():
        from tools.skills_sync_bundled_ops import ensure_bundled_skill

        return ensure_bundled_skill(SKILL)

    try:
        result = _in_home(home, run) or {}
    except KeyError:
        return "This Hermes doesn't ship the himalaya skill"
    except Exception as e:
        logger.warning("cedric: couldn't add the himalaya skill to %s: %s", home, e)
        return f"Hermes couldn't add the himalaya skill ({type(e).__name__})"
    if result.get("action") == "hub_shadowed":
        return "It has another skill called himalaya, from the Skills Hub. Remove that one first"
    if not result.get("ok"):
        return "Hermes couldn't copy the himalaya skill into its skills folder"
    return None if _skill_present(home) else "Hermes added the himalaya skill, but it isn't in its skills folder"


def apply_skill(paths: Paths) -> dict[str, str]:
    """Skill on for every chosen bot (added first where it's missing), off for the rest.
    ``{bot: on|added|off|failed}``; why a bot failed is in ``skill_errors``."""
    return _apply_skill(paths)[0]


def _apply_skill(paths: Paths) -> tuple[dict[str, str], dict[str, str]]:
    chosen = allowed_bots(paths)
    out, errors = {}, {}
    for name, home in _profile_names(paths.root).items():
        want = name in chosen
        try:
            added = False
            if want and not _skill_present(home):
                problem = ensure_skill(home)
                if problem:
                    out[name], errors[name] = "failed", problem
                    continue
                added = True
            set_skill(home, want)
            out[name] = ("added" if added else "on") if want else "off"
        except Exception as e:
            logger.warning("cedric: couldn't turn the himalaya skill %s for %s: %s", "on" if want else "off", name, e)
            out[name] = "failed"
            errors[name] = f"Couldn't turn the himalaya skill {'on' if want else 'off'} ({type(e).__name__})"
    return out, errors


def _skills_body(paths: Paths) -> dict:
    skills, errors = _apply_skill(paths)
    body = {"skills": skills}
    if errors:
        body["skill_errors"] = errors
    return body


# MARK: RPC bodies


def status(paths: Paths) -> dict:
    """Also (#458) ``found``: config.toml's hand-made accounts not yet adopted, and for each adopted
    one whether it's still in the file and how it gets its password. ``config_error`` when the
    file isn't TOML (then nothing is found or touched)."""
    accounts = load_accounts(paths)
    out = {"himalaya": himalaya_state(paths), "bots": bot_rows(paths), "config": str(paths.config)}
    try:
        rows = hand_made(paths)
        error = None
    except MailError as e:
        rows, error = [], str(e)
    features = _install_features(paths, out["himalaya"])
    out["himalaya"]["features"] = sorted(features)
    if any(r.get("uses_keyring") for r in rows) and "keyring" in features:
        out["himalaya"]["keyring_available"] = keyring_available()
    for r in rows:
        r["needs"] = needs(r)
        r["readable"] = set(r["needs"]) <= features
    unreadable = [r["name"] for r in rows if not r["readable"]]
    if unreadable:
        # One such account stops this himalaya reading the whole file, every account in it.
        out["unreadable"] = unreadable
    if out["himalaya"].get("keyring_available") is False:
        for r in rows:
            if r.get("uses_keyring") and r["readable"]:
                r.update(readable=False, reason=KEYRING_HELP)
    by_name = {r["name"]: r for r in rows}
    public = []
    for a in accounts:
        row = a.public()
        if a.adopted:
            mine = by_name.get(a.toml_name)
            row["in_config"] = mine is not None if error is None else None
            if mine:
                row.update(auth=mine["auth"], backend=mine["backend"], send_backend=mine["send_backend"])
        public.append(row)
    adopted = {a.toml_name for a in accounts if a.adopted}
    out["accounts"] = public
    out["found"] = [r for r in rows if r["name"] not in adopted]
    if error:
        out["config_error"] = error
    return out


def add(paths: Paths, params: dict) -> dict:
    """Test first, keep only what works: a failed test leaves nothing on the server."""
    account = account_from(params)
    password = password_from(params)
    bots = _bots_param(paths, params.get("bots"))
    with _lock:
        if any(a.address.lower() == account.address.lower() for a in load_accounts(paths)):
            raise MailError(f"{account.address} is already connected")
        # #458: before anything is installed or saved, an address set up by hand is offered for
        # adopting instead, and a file that isn't TOML is refused.
        rows = hand_made(paths)
        match = _match_hand_made(rows, account.address)
        if match:
            raise _exists_by_hand(paths, match)
        state = himalaya_state(paths)
        if state["state"] == "other_version":
            raise _other_version_error(state)
        # One keyring or OAuth account stops a himalaya built without them reading the whole file,
        # so a new block there would test fine (a throwaway config) and then read nothing for the bots.
        features = _install_features(paths, state)
        blocking = [r for r in rows if not set(needs(r)) <= features]
        if blocking:
            names = ", ".join(r["address"] for r in blocking)
            raise MailError(f"himalaya on this server can't read config.toml: {names} uses a keyring or OAuth "
                            "password, which it wasn't built with. Give it a password command instead, then add "
                            "this inbox", code="config_unreadable", unreadable=[r["name"] for r in blocking])
        ready_himalaya(paths, {n for r in rows for n in needs(r)})
        save_secret(paths, account.secret_key, password)
        try:
            result = test_account(paths, account, password)
        except Exception:
            remove_secret(paths, account.secret_key)
            raise
        if not result["ok"]:
            remove_secret(paths, account.secret_key)
            return {"ok": False, "test": result}
        account.save_copy = account.provider != "gmail"
        account.bots = bots
        account.added_at = time.time()
        try:
            write_account(paths, account)
        except Exception:
            remove_secret(paths, account.secret_key)
            raise
        accounts = load_accounts(paths) + [account]
        save_accounts(paths, accounts)
        skills = _skills_body(paths)
    return {"ok": True, "test": result, "account": account.public(), **skills}


def test(paths: Paths, params: dict) -> dict:
    account = _find(paths, params)
    if account.adopted:
        return _test_adopted(paths, account)
    password = _read_secret(paths, account.secret_key)
    if password is None:
        return {"ok": False, "test": {"ok": False, "step": "secret",
                                      "reason": "Its app password isn't saved on the server any more. Remove it and add it again"}}
    if not paths.config.is_file():
        return {"ok": False, "test": {"ok": False, "step": "config", "reason": f"{paths.config} is gone. Remove it and add it again"}}
    result = test_account(paths, account, password, config=paths.config)
    return {"ok": result["ok"], "test": result}


def _test_adopted(paths: Paths, account: Account) -> dict:
    """An adopted account signs in with its own setup: himalaya reads the user's file as it is."""
    def failed(step: str, reason: str) -> dict:
        return {"ok": False, "test": {"ok": False, "step": step, "reason": reason}}

    try:
        rows = hand_made(paths)
    except MailError as e:
        return failed("config", str(e))
    row = next((r for r in rows if r["name"] == account.toml_name), None)
    if row is None:
        return failed("config", f"{account.address} isn't in {paths.config} any more. "
                                "Stop using it with Cedric, or set it up there again")
    binary = usable_binary(paths)
    if binary is None:
        state = himalaya_state(paths)
        if state["state"] == "other_version":
            return failed("himalaya", str(_other_version_error(state)))
        return failed("himalaya", f"himalaya {HIMALAYA_VERSION} isn't on this server. Add an inbox to install it")
    result = test_account(paths, account, None, config=paths.config, binary=binary,
                          keychain=bool(row.get("uses_keyring")))
    return {"ok": result["ok"], "test": result}


def adopt(paths: Paths, params: dict) -> dict:
    """#458: use an account set up by hand. Records it (adopted, its toml name), installs
    himalaya 1.2 only if there's no himalaya here at all (theirs is used as it is), and turns the skill on for its bots. config.toml and the
    user's password setup are only read, never written."""
    address = str((params or {}).get("address") or "").strip()
    name = (params or {}).get("name")
    name = str(name) if isinstance(name, str) and name else None
    bots = _bots_param(paths, (params or {}).get("bots"))
    with _lock:
        match = _match_hand_made(hand_made(paths), address or (name or ""), name)
        if match is None:
            raise MailError(f"{address or name or 'That inbox'} isn't set up in himalaya on this server", code="not_found")
        accounts = load_accounts(paths)
        if any(a.address.lower() == match["address"].lower() or a.toml_name == match["name"] for a in accounts):
            raise MailError(f"{match['address']} is already connected", code="already_connected")
        state = himalaya_state(paths)
        if state["state"] == "other_version":
            raise _other_version_error(state)
        missing = set(needs(match)) - _install_features(paths, state)
        if missing:
            what = " and ".join({"keyring": "a keyring password", "oauth2": "an OAuth sign-in"}.get(m, m)
                                for m in sorted(missing))
            raise MailError(f"{match['address']} uses {what}, and the himalaya on this server "
                            "can't read those. Give it a password command instead, then try again",
                            code="unsupported_auth", needs=sorted(missing))
        if match.get("uses_keyring") and not keyring_available():
            raise MailError(KEYRING_HELP, code="keyring_unavailable")
        ready_himalaya(paths, set(needs(match)))
        host = str(match.get("imap_host") or "")
        provider = next((key for key, preset in PRESETS.items() if preset["imap_host"] == host), "other")
        account = Account(address=match["address"], provider=provider, imap_host=host,
                          imap_port=int(match.get("imap_port") or 0), imap_security="",
                          smtp_host=str(match.get("smtp_host") or ""), smtp_port=int(match.get("smtp_port") or 0),
                          smtp_security="", bots=bots, added_at=time.time(), adopted=True, name=match["name"])
        save_accounts(paths, accounts + [account])
        skills = _skills_body(paths)
    return {"ok": True, "account": account.public(), **skills}


def set_bots(paths: Paths, params: dict) -> dict:
    with _lock:
        account = _find(paths, params)
        bots = _bots_param(paths, params.get("bots"))
        accounts = load_accounts(paths)
        for a in accounts:
            if a.address == account.address:
                a.bots = bots
        save_accounts(paths, accounts)
        skills = _skills_body(paths)
        account.bots = bots
    return {"account": account.public(), **skills}


def remove(paths: Paths, params: dict) -> dict:
    with _lock:
        account = _find(paths, params)
        if account.adopted:
            # Set up by hand: Cedric only forgets it. config.toml and its password stay as they are.
            removed = False
        else:
            removed = remove_account_block(paths, account.address)
            remove_secret(paths, account.secret_key)
        save_accounts(paths, [a for a in load_accounts(paths) if a.address != account.address])
        skills = _skills_body(paths)
    return {"removed": True, "adopted": account.adopted, "config_block": removed, **skills}


def _find(paths: Paths, params: dict) -> Account:
    address = str((params or {}).get("address") or "").strip()
    for a in load_accounts(paths):
        if a.address.lower() == address.lower():
            return a
    raise MailError(f"{address or 'That inbox'} isn't connected")


def _bots_param(paths: Paths, value) -> list[str]:
    if value is None:
        return ["default"]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise MailError("bots must be a list of bot names")
    known = _profile_names(paths.root)
    out = []
    for name in value:
        if name not in known:
            raise MailError(f"There's no bot named {name}")
        if not _plugin_on(known[name]):
            raise MailError(f"{name} needs the Cedric plugin first: it's what asks you before a bot sends mail")
        if name not in out:
            out.append(name)
    return out


def _read_secret(paths: Paths, key: str) -> Optional[str]:
    from .mail_secret import read

    return read(paths.env, key)


# MARK: The send gate (pre_llm_call + pre_tool_call)
#
# A bot sends mail with ``himalaya`` through the Terminal tool, which delivers the moment it runs.
# The rule (#340, #334): a send goes out only on the turn the person's Cedric Send tap started,
# once. ``pre_llm_call`` sees each turn's own message: a Cedric turn (not a room) whose message is
# an email card's Send request (``EmailCard.sendRequest``: "Send the email to …") grants that one
# turn one send. ``pre_tool_call`` takes the grant for a himalaya send, and blocks any other.
# No blanket allow and no "Always": nothing here goes through Hermes's approval gate.

SEND_REQUEST = "send the email to "
#: himalaya subcommands that send: ``message send|reply|forward|write|mailto|edit`` (the
#: interactive ones end in a send prompt) and ``template send``.
#: himalaya 1.2.0's commands that send (``himalaya message --help``, ``template --help``; none has
#: an alias). ``template write/reply/forward`` only print a template, so they don't send.
_SEND_VERBS = {"message": {"send", "reply", "forward", "write", "mailto", "edit"}, "template": {"send"}}
#: A send word anywhere, for text whose himalaya call can't be read (fail closed).
_SEND_WORD = re.compile(r"\b(send|reply|forward|write|mailto|edit)\b")
_SHELL_SPLIT = re.compile(r"\|\||&&|[|;&\n`]|\$\(")

_grants: dict[str, str] = {}
_used: dict[str, set[str]] = {}
_gate_lock = threading.Lock()


def note_turn(session_id: str, turn_id: str, user_message, *, cedric: bool, room: bool) -> None:
    """``pre_llm_call``: arm (or clear) this session's one send for this turn."""
    if not session_id:
        return
    text = user_message if isinstance(user_message, str) else str(user_message or "")
    with _gate_lock:
        if cedric and not room and text.strip().lower().startswith(SEND_REQUEST):
            if turn_id and turn_id in _used.get(session_id, set()):
                return  # pre_llm_call again in a turn that already sent: no second send
            _grants[session_id] = turn_id or "?"
        else:
            _grants.pop(session_id, None)


def _take(session_id: str, turn_id: str) -> bool:
    with _gate_lock:
        granted = _grants.get(session_id)
        if granted is None or (turn_id and granted not in (turn_id, "?")):
            return False
        del _grants[session_id]
        used = _used.setdefault(session_id, set())
        used.add(turn_id or granted)
        if len(used) > 64:
            used.clear()
            used.add(turn_id or granted)
        return True


def himalaya_calls(command: str) -> list[list[str]]:
    """The himalaya invocations in a shell command: each as its words after ``himalaya``."""
    out = []
    for segment in _SHELL_SPLIT.split(command or ""):
        try:
            words = shlex.split(segment, comments=False)
        except ValueError:
            words = segment.split()
        for i, word in enumerate(words):
            if os.path.basename(word) == "himalaya":
                out.append(words[i + 1:])
                break
            if "himalaya" in word and any(c.isspace() for c in word):
                out.extend(himalaya_calls(word))  # sh -c '…', bash -lc "…"
    return out


#: himalaya 1.2.0 (clap) prints help/version and exits without sending on these flags before ``--``.
_HELP_FLAGS = {"-h", "--help", "-V", "--version"}


def _is_send(args: list[str]) -> bool:
    """A sending command anywhere after its group, so option values between them
    (``message -c config.toml send``) don't hide it. Errs towards "send".
    Help/version invocations (``--help``, ``-h``, ``--version``, ``-V`` before ``--``, and
    ``help`` / ``<group> help`` subcommands) exit without sending and never spend a Send grant."""
    before_dd = args[:args.index("--")] if "--" in args else args
    if any(w in _HELP_FLAGS for w in before_dd):
        return False
    words = [w for w in before_dd if not w.startswith("-")]
    if not words or words[0] == "help":
        return False
    for i, word in enumerate(words):
        verbs = _SEND_VERBS.get(word)
        if not verbs:
            continue
        rest = words[i + 1:]
        if rest and rest[0] == "help":
            return False
        if any(later in verbs for later in rest):
            return True
    return False


def tool_text(tool_name: str, args) -> Optional[str]:
    if not isinstance(args, dict):
        return None
    if tool_name == "terminal":
        return str(args.get("command") or args.get("code") or "")
    if tool_name == "execute_code":
        return str(args.get("code") or "")
    return None


SEND_BLOCKED = ("Blocked by Cedric: sending email needs the person's OK. Put the draft in an email card "
                "(can_send: true, reply_to for a reply) and send it only after they tap Send in Cedric. "
                "Nothing was sent.")
NOT_ALLOWED = ("Blocked by Cedric: this bot isn't allowed to use the person's inboxes. They can turn it on in "
               "Cedric → Settings → Email → Let bots work in my inbox. Nothing ran.")


def gate(tool_name: str, args, *, profile: str, session_id: str, turn_id: str, allowed: Callable[[], set[str]]):
    """The ``pre_tool_call`` answer for a himalaya call, else ``None``."""
    text = tool_text(tool_name, args)
    if not text or "himalaya" not in text:
        return None
    if tool_name == "execute_code":
        calls = [["message", "send"]] if re.search(r"\b(send|reply|forward|write)\b", text) else [[]]
    else:
        calls = himalaya_calls(text)
        if not calls:
            # "himalaya" in the text, but no call we can read (a variable, an alias, a path in an
            # argument): fail closed, as for execute_code.
            calls = [["message", "send"]] if _SEND_WORD.search(text) else [[]]
    if profile not in allowed():
        return {"action": "block", "message": NOT_ALLOWED}
    if any(_is_send(c) for c in calls):
        sends = sum(1 for c in calls if _is_send(c))
        if sends > 1 or not _take(session_id, turn_id):
            return {"action": "block", "message": SEND_BLOCKED}
    return None
