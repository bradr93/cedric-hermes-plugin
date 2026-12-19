"""``hermes cedric …``: pair an iPhone, list paired devices, remove one, turn it on for every bot."""
from __future__ import annotations

import io
import time
from typing import Callable, Optional
from urllib.parse import urlencode

from . import address as addresses
from . import bots as bot_plugins
from .store import DeviceStore

#: What the QR code holds. The app reads ``address``, ``code`` and ``exp``.
PAIR_URL_SCHEME = "cedric"


def pair_url(address: str, code: str, expires_at: int) -> str:
    return f"{PAIR_URL_SCHEME}://pair?" + urlencode({"v": 1, "address": address, "code": code, "exp": expires_at})


def render_qr(text: str) -> str:
    """The QR code as terminal text, or "" when the ``qrcode`` package isn't there (Hermes
    installs it on Python 3.14; the typed code always works)."""
    try:
        import qrcode  # type: ignore[import-untyped]
    except ImportError:
        return ""
    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=1, border=2)
    qr.add_data(text)
    qr.make(fit=True)
    out = io.StringIO()
    qr.print_ascii(out=out, invert=True)
    return out.getvalue()


def _when(ts: Optional[int]) -> str:
    return time.strftime("%-d %b %H:%M", time.localtime(ts)) if ts else "never"


class CedricCLI:
    """Argparse wiring. ``store`` and ``config`` are callables so nothing is read until a
    command runs (registering the CLI happens on every ``hermes`` start)."""

    def __init__(self, store: Callable[[], DeviceStore], config: Callable[[], dict],
                 setting: Callable[[str], str], version: str, problems: Callable[[], list[str]],
                 detect: Callable[[dict], tuple[str, str]] = addresses.guess,
                 bots: Callable[[], list[bot_plugins.Bot]] = bot_plugins.report,
                 source: Callable[[], bot_plugins.Source] = bot_plugins.read_source,
                 turn_on: Callable[[str], bot_plugins.Outcome] = bot_plugins.turn_on) -> None:
        self._store = store
        self._bots = bots
        self._source = source
        self._turn_on = turn_on
        self._detect = detect
        self._config = config
        self._setting = setting
        self._version = version
        self._problems = problems

    def setup(self, parser) -> None:
        subs = parser.add_subparsers(dest="cedric_command")
        pair = subs.add_parser("pair", help="Show a QR code that pairs an iPhone with this Hermes")
        pair.add_argument("--address", help="Address the phone should use, e.g. http://hermes-vm.tail1234.ts.net:9119")
        pair.add_argument("--name", default="", help="Name for the device in `hermes cedric devices`")
        devices = subs.add_parser("devices", help="List paired devices")
        devices.add_argument("--all", action="store_true", help="Include removed devices")
        revoke = subs.add_parser("revoke", help="Remove a paired device (it signs out on its next connect)")
        revoke.add_argument("device", help="Device id (or its first 6+ characters), or its exact name")
        subs.add_parser("status", help="Plugin version, paired devices, waiting codes and which bots have it")
        subs.add_parser("enable-all", help="Turn this plugin on for every bot (Hermes turns plugins on per bot)")
        parser.set_defaults(func=self.run)

    def run(self, args, *, out: Callable[[str], None] = print) -> int:
        command = getattr(args, "cedric_command", None)
        if command == "pair":
            return self.pair(args.address, args.name, out)
        if command == "devices":
            return self.devices(args.all, out)
        if command == "revoke":
            return self.revoke(args.device, out)
        if command == "status":
            return self.status(out)
        if command == "enable-all":
            return self.enable_all(out)
        out("Usage: hermes cedric {pair,devices,revoke,status,enable-all}")
        return 2

    def pair(self, address: Optional[str], name: str, out) -> int:
        problems = self._problems()
        if problems:
            for line in problems:
                out(f"Can't pair yet: {line}")
            return 1
        address, source = self.address(flag=address or "")
        if not address:
            out("Which address should the iPhone use? Cedric couldn't find one (no Tailscale name, no network")
            out("address), so pass it:")
            out("  hermes cedric pair --address http://<address your iPhone reaches>:9119")
            out("Or save it once: hermes config set plugins.entries.cedric.settings.address <address>")
            return 1
        code = self._store().create_code(name=name)
        link = pair_url(address, code.code, code.expires_at)
        out("On your iPhone, open Cedric and tap \"I have a pairing code\", then scan this:")
        out("")
        out(render_qr(link) or "  (No QR code: the qrcode package isn't installed. Type the code instead.)")
        out(f"  Or type the code:  {code.display}")
        out(f"  Address:           {address}  ({addresses.SOURCES.get(source, source)})")
        if source in ("tailscale", "lan"):
            out("  Wrong address? Pass the right one: hermes cedric pair --address <address>")
        out(f"  Works once, until {time.strftime('%H:%M', time.localtime(code.expires_at))} (5 minutes).")
        return 0

    def address(self, *, flag: str = "") -> tuple[str, str]:
        """``(address, source)`` for the QR code (see ``address.py`` for the order)."""
        return addresses.resolve(flag=flag, setting=self._setting("address"), config=self._config(),
                                 app=self._store().app_address(), detect=self._detect)

    def devices(self, include_revoked: bool, out) -> int:
        rows = self._store().devices(include_revoked=include_revoked)
        if not rows:
            out("No paired devices. Pair one with: hermes cedric pair")
            return 0
        out(f"{'ID':<20} {'NAME':<28} {'PAIRED':<14} {'LAST SEEN':<14} STATUS")
        for d in rows:
            out(f"{d.id:<20} {d.name[:28]:<28} {_when(d.created_at):<14} {_when(d.last_seen_at):<14} "
                f"{'active' if d.active else 'removed ' + _when(d.revoked_at)}")
        return 0

    def revoke(self, key: str, out) -> int:
        store = self._store()
        matches = store.find(key)
        if not matches:
            out(f"No active device matches {key!r}. See: hermes cedric devices")
            return 1
        if len(matches) > 1:
            out(f"{key!r} matches {len(matches)} devices; use the full id:")
            for d in matches:
                out(f"  {d.id}  {d.name}")
            return 1
        device = matches[0]
        store.revoke(device.id)
        out(f"Removed {device.name} ({device.id}). It shows \"This iPhone was removed\" on its next connect.")
        return 0

    def status(self, out) -> int:
        store = self._store()
        out(f"cedric plugin {self._version}")
        out(f"  Paired devices: {len(store.devices())}")
        out(f"  Codes waiting:  {store.waiting_codes()}")
        address, source = self.address()
        out(f"  Address:        {address or 'none yet'}" + (f"  ({addresses.SOURCES.get(source, source)})" if address else ""))
        out(f"  Data:           {store.folder}")
        for line in self._problems():
            out(f"  Problem: {line}")
        self._bot_status(out)
        return 0

    def _bot_status(self, out) -> None:
        """Each bot's own copy (#203): Hermes loads plugins per profile, so a bot without it
        logs nothing and the app's Made tab can only show that iPhone's chats for it."""
        try:
            bots = self._bots()
        except Exception as e:  # never let this hide the rest of the status
            out(f"  Bots:           couldn't check ({e})")
            return
        if not bots:
            return
        out("  Bots (Hermes turns plugins on per bot):")
        width = max(len(b.profile) for b in bots)
        for bot in bots:
            out(f"    {bot.profile.ljust(width)}  {bot.summary}")
        if any(b.needs_it for b in bots):
            out("  To turn it on (or update it) for every bot, run:")
            out("    hermes cedric enable-all")
            out("    hermes gateway restart")

    def enable_all(self, out) -> int:
        """#209: this copy into every bot that lacks it, through Hermes's own install and enable
        (``bots.turn_on``). Idempotent. Anything it can't do gets one command that does it with
        Hermes's installer instead, pinned to the commit this copy came from."""
        try:
            bots = self._bots()
        except Exception as e:
            out(f"Couldn't list the bots ({e})")
            return 1
        lacking = [b for b in bots if b.needs_it]
        width = max((len(b.profile) for b in bots), default=0)
        for bot in bots:
            if not bot.needs_it:
                out(f"  {bot.profile.ljust(width)}  already on ({bot.version or '?'})")
        failed: list[str] = []
        for bot in lacking:
            outcome = self._turn_on(bot.profile)
            if outcome.result == "failed":
                failed.append(bot.profile)
                out(f"  {bot.profile.ljust(width)}  couldn't turn it on: {outcome.reason}")
            elif outcome.result == "already":
                out(f"  {bot.profile.ljust(width)}  already on ({outcome.version or '?'})")
            elif bot.state == "behind":
                out(f"  {bot.profile.ljust(width)}  updated ({bot.version or '?'} → {outcome.version or '?'})")
            else:
                out(f"  {bot.profile.ljust(width)}  turned on ({outcome.version or '?'})")
        if failed:
            source = self._source()
            out("")
            out("Run this to add it with Hermes's own installer instead:")
            out(f"  {bot_plugins.loop_command(failed, source)}")
            if not source.revision:
                out("  (This copy has no install record, so that installs the repo's default branch.)")
            return 1
        if not lacking:
            out("Every bot has it. Nothing to do.")
            return 0
        out("")
        out("Restart Hermes so every bot loads it: hermes gateway restart")
        return 0
