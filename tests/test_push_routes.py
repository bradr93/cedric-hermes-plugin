"""The push routes inside real Hermes, forwarding to a real relay (``relay/cedric_relay``).

Runs on both listeners the `gateway` fixture builds (`hermes dashboard` and the gateway's
Webapp), on :9119 like Brad's server, with the app's own sign-in token. Also checks that Nous's
connector's ``/pair`` answers there with the same token, when a copy of the connector at its
catalog pin is available (``CEDRIC_CONNECTOR_DIR``, set by ``Tools/plugin-tests.sh``).
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
from pathlib import Path

import pytest

from conftest import hermes_available
from test_hermes import _new_code, gateway, pair  # noqa: F401  (fixture)

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")

RELAY_DIR = Path(__file__).resolve().parents[2] / "relay"
INSTALL_KEY = "Cedric-test-install-key-0123456789abcdef"
APNS_TOKEN = "ab" * 32


@pytest.fixture
def relay(tmp_path, monkeypatch):
    sys.path.insert(0, str(RELAY_DIR))
    try:
        from cedric_relay.senders import Result
        from cedric_relay.server import Relay, Server, make_handler
        from cedric_relay.store import RelayStore
    finally:
        sys.path.remove(str(RELAY_DIR))

    class Recorder:
        mode = "log"
        pushes = []

        def send(self, push):
            self.pushes.append(push)
            return Result(200)

    relay = Relay(RelayStore(tmp_path / "relay.db"), Recorder(), write=lambda _: None, inline=True)
    server = Server(("127.0.0.1", 0), make_handler(relay))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("CEDRIC_RELAY_URL", url)
    relay.url = url
    yield relay
    server.shutdown()


@pytest.fixture
def bearer(gateway):  # noqa: F811
    status, tokens = pair(gateway, _new_code().code)
    assert status == 200, tokens
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def install(extra=None):
    return {"X-Cedric-Install-Key": INSTALL_KEY, **(extra or {})}


def test_push_routes_need_the_sign_in(gateway, relay):  # noqa: F811
    assert gateway.get("/api/plugins/cedric/push").status_code == 401
    assert gateway.put("/api/plugins/cedric/push/install", headers=install()).status_code == 401


def test_push_status_names_the_relay(gateway, relay, bearer):  # noqa: F811
    response = gateway.get("/api/plugins/cedric/push", headers=bearer)
    assert response.status_code == 200, response.text
    assert response.json() == {"relay_url": relay.url, "relay": {"reachable": True, "mode": "log", "version": "1.0.0"}}


def test_a_relay_that_is_down_is_reported(gateway, bearer, monkeypatch):  # noqa: F811
    monkeypatch.setenv("CEDRIC_RELAY_URL", "http://127.0.0.1:9")
    assert gateway.get("/api/plugins/cedric/push", headers=bearer).json()["relay"] == {"reachable": False}
    response = gateway.put("/api/plugins/cedric/push/install", headers={**bearer, **install()})
    assert response.status_code == 424 and response.json()["detail"]["error"] == "relay_unreachable"


def test_the_phone_registers_its_tokens(gateway, relay, bearer):  # noqa: F811
    headers = {**bearer, **install()}
    first = gateway.put("/api/plugins/cedric/push/install", headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["registered"] is True and first.json()["new"] is True

    device = gateway.put("/api/plugins/cedric/push/devices/iphone-1", headers=headers,
                         json={"apns_token": APNS_TOKEN, "environment": "sandbox", "push_to_start_token": "cd" * 40,
                               "muted_sessions": ["local-abc"], "ignored": "dropped"})
    assert device.status_code == 200, device.text
    activity = gateway.put("/api/plugins/cedric/push/devices/iphone-1/activities/act-1", headers=headers,
                           json={"push_token": "ef" * 40})
    assert activity.status_code == 200, activity.text

    status = gateway.get("/api/plugins/cedric/push/install", headers=headers)
    assert status.status_code == 200
    body = status.json()
    assert body["devices"] == [{"device_id": "iphone-1", "environment": "sandbox", "has_apns_token": True,
                                "has_push_to_start_token": True, "muted_sessions": 1}]
    assert APNS_TOKEN not in status.text and INSTALL_KEY not in status.text

    assert gateway.delete("/api/plugins/cedric/push/devices/iphone-1/activities/act-1",
                          headers=headers).json() == {"removed": True}
    assert gateway.delete("/api/plugins/cedric/push/devices/iphone-1", headers=headers).json() == {"removed": True}


def test_bad_input_is_refused_before_the_relay(gateway, relay, bearer):  # noqa: F811
    assert gateway.put("/api/plugins/cedric/push/install", headers=bearer).status_code == 400
    assert gateway.put("/api/plugins/cedric/push/install",
                       headers={**bearer, "X-Cedric-Install-Key": "short"}).status_code == 400
    bad = gateway.put("/api/plugins/cedric/push/devices/iphone-1", headers={**bearer, **install()},
                      json={"apns_token": "not hex"})
    assert bad.status_code == 400  # the relay's own check, passed through


# MARK: Nous's connector on the same listener


@pytest.fixture
def connector(hermes_home):
    source = os.environ.get("CEDRIC_CONNECTOR_DIR")
    if not source or not Path(source, "plugin.yaml").exists():
        pytest.skip("CEDRIC_CONNECTOR_DIR not set (Tools/plugin-tests.sh clones the connector at its pin)")
    shutil.copytree(source, hermes_home / "plugins" / "hermes-mobile-app-connector",
                    ignore=shutil.ignore_patterns("tests", "__pycache__", ".pytest_cache"))
    (hermes_home / "config.yaml").write_text("plugins:\n  enabled: [cedric, hermes-mobile-app-connector]\n")
    return hermes_home


def test_the_connector_pairs_with_the_app_s_token(connector, gateway, bearer):  # noqa: F811
    """What Cedric does for each bot (#50): pair Nous's connector with our relay, on the same
    listener and with the same token as everything else."""
    pair_url = "/api/plugins/hermes-mobile-app-connector/pair"
    setup = gateway.get("/api/plugins/hermes-mobile-app-connector/setup", headers=bearer)
    assert setup.status_code == 200, setup.text
    assert setup.json()["protocol_version"] == 2

    assert gateway.post(pair_url, json={"relay_url": "http://127.0.0.1:8651"}).status_code == 401
    response = gateway.post(pair_url, headers=bearer, json={"relay_url": "http://127.0.0.1:8651",
                                                            "install_key": INSTALL_KEY})
    assert response.status_code == 200, response.text
    body = response.json()
    import base64
    import hashlib

    assert body["install_key"] == INSTALL_KEY
    assert body["install_id"] == hashlib.sha256(INSTALL_KEY.encode()).hexdigest()
    assert len(base64.b64decode(body["preview_key"])) == 32
    assert body["source"] == "plugin" and body["notifications_ready"] is True

    status = gateway.get(pair_url, headers=bearer).json()
    assert status["paired"] is True and status["install_id"] == body["install_id"]

    # Another app's key on a paired bot: the 409 Cedric explains in plain words.
    other = gateway.post(pair_url, headers=bearer, json={"relay_url": "http://127.0.0.1:8651",
                                                         "install_key": "another-apps-install-key-0123456789"})
    assert other.status_code == 409
