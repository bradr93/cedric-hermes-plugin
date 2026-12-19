"""Which address the iPhone should dial, so nobody has to type it (#169).

``hermes cedric pair`` puts this address in the QR code. Most reliable first:

1. ``--address`` on the command line.
2. Set by hand: ``plugins.entries.cedric.settings.address``.
3. What Hermes's config already says: ``webapp.public_url``, ``dashboard.public_url``, or a
   specific host the Webapp listener binds.
4. Saved by the app: a signed-in Cedric reports the address it connected with
   (``plugin.cedric.address.set``), once, when 1 to 3 are empty.
5. Guessed from this machine: its Tailscale MagicDNS name, then its LAN IP, with the
   gateway's port. Only the CLI guesses (it runs a program), never an RPC.

Nothing here imports Hermes, so the tests can run it on its own.
"""
from __future__ import annotations

import ipaddress
import json
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

#: Where Hermes serves ``/api/ws`` when the Webapp listener is off: ``hermes dashboard``'s
#: ``--port`` default (``hermes_cli/subcommands/dashboard.py``; there's no config key for it).
DASHBOARD_PORT = 9119
#: ``webapp.port``'s default (``hermes_cli/config_defaults.py``).
WEBAPP_PORT = 9120

#: Where the Mac App Store Tailscale keeps its CLI when it isn't on PATH.
_MAC_TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"

#: Words for each source, shown by ``hermes cedric pair`` and ``status``.
SOURCES = {
    "flag": "from --address",
    "setting": "set by hand (plugins.entries.cedric.settings.address)",
    "webapp.public_url": "from webapp.public_url",
    "dashboard.public_url": "from dashboard.public_url",
    "webapp.host": "from webapp.host",
    "app": "saved by Cedric on your iPhone",
    "tailscale": "guessed from this machine's Tailscale name",
    "lan": "guessed from this machine's network address",
}


def normalize_address(raw: str) -> str:
    """``hermes-vm.tail1234.ts.net`` → ``http://hermes-vm.tail1234.ts.net:9119``. The app does the
    same with a typed address (9119 is the default port, PLAN "Address and ATS")."""
    raw = (raw or "").strip().rstrip("/")
    if not raw:
        return ""
    if "://" not in raw:
        raw = "http://" + raw
    parts = urlsplit(raw)
    if parts.port is None and parts.scheme == "http":
        return f"{parts.scheme}://{parts.hostname}:{DASHBOARD_PORT}{parts.path}"
    return raw


def _loopback(host: str) -> bool:
    if host.lower() in ("localhost", "localhost.localdomain"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


def phone_address(raw: str) -> str:
    """``raw`` normalized when a phone could dial it (http or https, a host that isn't this
    machine's loopback), else ""."""
    try:
        address = normalize_address(raw)
        parts = urlsplit(address)
        host = parts.hostname or ""
        parts.port  # noqa: B018 (raises on a bad port)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not host or _loopback(host) or any(c.isspace() for c in address):
        return ""
    return address


def from_config(config: dict) -> tuple[str, str]:
    """``(address, source)`` from what Hermes's config already says: the public URL Hermes checks
    Host headers against, else a specific host the Webapp listener binds."""
    for section in ("webapp", "dashboard"):
        url = ((config or {}).get(section) or {}).get("public_url") or ""
        if url:
            return normalize_address(url), f"{section}.public_url"
    webapp = (config or {}).get("webapp") or {}
    host = str(webapp.get("host") or "")
    if webapp.get("enabled") and host and host not in ("0.0.0.0", "::", "127.0.0.1", "localhost", "::1"):
        return normalize_address(f"{host}:{webapp.get('port') or WEBAPP_PORT}"), "webapp.host"
    return "", ""


def gateway_port(config: dict) -> int:
    """The port the phone dials: the Webapp listener's when it's on (where ``hermes gateway migrate
    --backends`` moves ``/api/ws``), else the dashboard's."""
    webapp = (config or {}).get("webapp") or {}
    if webapp.get("enabled"):
        try:
            return int(webapp.get("port") or WEBAPP_PORT)
        except (TypeError, ValueError):
            return WEBAPP_PORT
    return DASHBOARD_PORT


def _tailscale_binary() -> Optional[str]:
    found = shutil.which("tailscale")
    if found:
        return found
    return _MAC_TAILSCALE if Path(_MAC_TAILSCALE).is_file() else None


def tailscale_name(run: Callable = subprocess.run) -> str:
    """This machine's MagicDNS name (``Self.DNSName`` of ``tailscale status --json``, no trailing
    dot), or "" when Tailscale isn't installed, isn't running or doesn't answer in 3 seconds."""
    binary = _tailscale_binary()
    if not binary:
        return ""
    try:
        done = run([binary, "status", "--json"], capture_output=True, text=True, timeout=3)
        if done.returncode != 0:
            return ""
        status = json.loads(done.stdout or "{}")
    except Exception:
        return ""
    if not isinstance(status, dict) or status.get("BackendState") not in (None, "Running"):
        return ""
    name = str(((status.get("Self") or {}).get("DNSName")) or "").strip().rstrip(".")
    return name


def lan_ip() -> str:
    """This machine's private IPv4 address on its default route, or "". A UDP "connect" only picks
    a route; nothing is sent."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # TEST-NET-1: any routable address works
            ip = ipaddress.ip_address(probe.getsockname()[0])
    except (OSError, ValueError):
        return ""
    return str(ip) if ip.is_private and not ip.is_loopback and not ip.is_link_local else ""


def guess(config: dict) -> tuple[str, str]:
    """``(address, source)`` guessed from this machine: Tailscale, then the LAN.

    Only right when Hermes listens on every interface: it accepts any Host header then, but
    on a specific bind only that host or a ``public_url`` (``web_server_boundary._is_accepted_host``).
    A specific Webapp bind is already used by ``from_config``; a loopback one no phone can
    reach, so there's nothing to guess."""
    webapp = (config or {}).get("webapp") or {}
    if webapp.get("enabled") and str(webapp.get("host") or "127.0.0.1").lower() in ("127.0.0.1", "localhost", "::1"):
        return "", ""
    port = gateway_port(config)
    if name := tailscale_name():
        return f"http://{name}:{port}", "tailscale"
    if ip := lan_ip():
        return f"http://{ip}:{port}", "lan"
    return "", ""


def stored(setting: str, config: dict, app: str) -> tuple[str, str]:
    """``(address, source)`` without guessing: set by hand, Hermes's config, or saved by the app.
    Cheap, so the status RPC can say it."""
    if address := normalize_address(setting):
        return address, "setting"
    address, source = from_config(config)
    if address:
        return address, source
    if address := normalize_address(app):
        return address, "app"
    return "", ""


def resolve(*, flag: str = "", setting: str = "", config: dict, app: str = "",
            detect: Callable[[dict], tuple[str, str]] = guess) -> tuple[str, str]:
    """``(address, source)`` for ``hermes cedric pair``; ``("", "")`` when nothing fits."""
    if address := normalize_address(flag):
        return address, "flag"
    address, source = stored(setting, config, app)
    if address:
        return address, source
    return detect(config)
