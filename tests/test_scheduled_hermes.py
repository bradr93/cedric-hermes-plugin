"""Send later (#401): the sender finds and speaks Hermes's real control socket.

Hermes's own ``GatewayControlServer`` binds in a test home (a long tmp path, so it also takes the
``gateway.sock.path`` pointer route macOS needs), and ``scheduled.resolve`` must find it the way
``gateway-internals.md`` "Rendezvous" says, from the bot's home and from a named bot's home through
the root. Minting a ticket and the real send are covered end to end (``SendLaterE2ETests``).
Tests may import private Hermes names.
"""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from conftest import hermes_available, plugin_module

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")

scheduled = plugin_module("scheduled")


@pytest.fixture
def control(tmp_path):
    from gateway.control_socket import GatewayControlServer

    root = tmp_path / "home-with-a-long-enough-name-to-need-the-pointer-on-macos" / ".hermes"
    (root / "profiles" / "scout").mkdir(parents=True)
    root.chmod(0o700)
    asked = []

    def resolve_handler(request, own_home):  # Hermes passes the whole request line
        asked.append((request.get("params") or {}).get("home"))
        return {"resolve_protocol": 1, "state": "ready", "attachable": True, "control": "host",
                "endpoint": {"profile_id": "scout", "instance_id": "i-1", "ws_url": "ws://127.0.0.1:1/api/ws",
                             "ws_protocol": "hermes-gateway-v1", "ticket_protocol_prefix": "hermes-gateway-ticket."}}

    server = GatewayControlServer(root)
    server.resolve_handler = resolve_handler
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    started = asyncio.run_coroutine_threadsafe(server.start(), loop).result(15)
    if not started:
        pytest.skip("this machine refuses a control socket here")
    yield root, asked
    stop = getattr(server, "stop", None) or getattr(server, "close", None)
    if stop is not None:
        result = stop()
        if asyncio.iscoroutine(result):
            asyncio.run_coroutine_threadsafe(result, loop).result(15)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


def test_a_named_bot_is_resolved_through_the_roots_socket(control):
    root, asked = control
    bot = root / "profiles" / "scout"
    path, verdict = scheduled.resolve(bot, root)
    assert verdict["attachable"] and verdict["endpoint"]["profile_id"] == "scout"
    assert asked == [str(bot.resolve())]
    assert path.name in ("gateway.sock", "control.sock")


def test_the_roots_own_bot_is_resolved_too(control):
    root, asked = control
    _, verdict = scheduled.resolve(root, root)
    assert verdict["state"] == "ready" and asked == [str(Path(root).resolve())]


def test_a_stopped_gateway_reads_as_offline(tmp_path):
    with pytest.raises(scheduled.DeliveryError) as e:
        scheduled.resolve(tmp_path, tmp_path)
    assert e.value.code == "server_offline"
