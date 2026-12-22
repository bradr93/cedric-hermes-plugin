"""The plugin inside real Hermes: its plugin manager, its web app, its sign-in routes.

Each test runs twice: on a listener like `hermes dashboard` and on the gateway's Webapp
listener (what `hermes gateway migrate --backends` leaves at the old address). The Webapp one
is the strict one: there a bearer token only works if `/auth/native/token` or
`/auth/native/refresh` handed it out.
"""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
from urllib.parse import parse_qs, urlparse

import pytest

from conftest import PLUGIN_DIR, hermes_available

VERSION = re.search(r"^version: (\S+)$", (PLUGIN_DIR / "plugin.yaml").read_text(), re.M)[1]

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")

ADDRESS = "http://hermes-vm.tail1234.ts.net:9119"
LOOPBACK = "http://127.0.0.1:53682/cedric"


@pytest.fixture(params=["dashboard", "webapp"])
def gateway(request, hermes_home, tmp_path):
    """Hermes's web app with the sign-in gate on and the plugin loaded by Hermes itself."""
    from fastapi.testclient import TestClient
    from hermes_cli import web_server
    from hermes_cli.dashboard_auth import clear_providers, native_flow
    from hermes_cli.dashboard_auth.routes import _reset_password_rate_limit
    from hermes_cli.plugins import discover_plugins, get_plugin_manager

    clear_providers()
    native_flow._reset_for_tests()
    _reset_password_rate_limit()
    discover_plugins(force=True)
    state = web_server.app.state
    saved = {k: getattr(state, k, None) for k in ("auth_required", "bound_host", "bound_port", "ui_surface", "webapp_home")}
    state.auth_required = True
    state.bound_host = "hermes-vm.tail1234.ts.net"
    state.bound_port = 9119
    if request.param == "webapp":
        state.ui_surface = "webapp"
        state.webapp_home = tmp_path / "gateway-home"
    else:
        state.ui_surface = None
    client = TestClient(web_server.app, base_url=ADDRESS, follow_redirects=False)
    client.surface = request.param
    client.manager = get_plugin_manager()
    yield client
    for key, value in saved.items():
        setattr(state, key, value)
    clear_providers()
    native_flow._reset_for_tests()


def _provider():
    from hermes_cli.dashboard_auth import get_provider

    provider = get_provider("cedric")
    assert provider is not None, "the plugin's sign-in provider wasn't registered"
    return provider


def _new_code(name=""):
    provider = _provider()
    code = provider.store.create_code(name=name)
    provider.forget_window()
    return code


def _pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def pair(client, code: str, name="Brad's iPhone"):
    """What the app does after scanning: Hermes's native sign-in, with the code as the password.
    Returns (status, body) of the step that stopped, or (200, tokens)."""
    verifier, challenge = _pkce()
    client.cookies.clear()
    start = client.get("/auth/native/authorize", params={
        "provider": "cedric", "code_challenge": challenge, "code_challenge_method": "S256",
        "redirect_uri": LOOPBACK, "state": "s1"})
    if start.status_code != 302:
        return start.status_code, start.json()
    login = client.post("/auth/password-login", json={"provider": "cedric", "username": name, "password": code})
    if login.status_code != 200:
        return login.status_code, login.json()
    query = parse_qs(urlparse(login.json()["next"]).query)
    assert query["state"] == ["s1"]
    token = client.post("/auth/native/token", json={"code": query["code"][0], "code_verifier": verifier})
    return token.status_code, token.json()


def ticket(client, access_token):
    return client.post("/api/auth/ws-ticket", headers={"Authorization": f"Bearer {access_token}"})


# MARK: loading


def test_hermes_loads_the_plugin(gateway):
    loaded = gateway.manager._plugins["cedric"]
    assert loaded.enabled and not loaded.load_failed, loaded.error
    assert loaded.manifest.version == VERSION
    assert "cedric" in gateway.manager._cli_commands
    assert {"plugin.cedric.status", "plugin.cedric.devices.list", "plugin.cedric.devices.revoke",
            "plugin.cedric.address.set", "plugin.cedric.made.list",
            "plugin.cedric.made.remove", "plugin.cedric.handoffs.enable"} <= set(gateway.manager._plugin_rpc_methods)


def test_hermes_accepts_the_provider():
    from hermes_cli.dashboard_auth import assert_protocol_compliance
    from conftest import plugin_module

    assert_protocol_compliance(plugin_module("auth").CedricDeviceProvider)


# MARK: the pairing window


def test_outside_a_pairing_window_hermes_looks_unchanged(gateway):
    providers = gateway.get("/api/auth/providers").json()
    assert "cedric" not in str(providers)
    status, body = pair(gateway, "K7QP4ZXM")
    assert status == 400 and "does not support native login" in body["detail"]


def test_inside_the_window_the_provider_is_offered(gateway):
    _new_code()
    assert "cedric" in str(gateway.get("/api/auth/providers").json())


# MARK: pairing


def test_a_code_pairs_and_the_tokens_open_the_socket(gateway):
    code = _new_code()
    status, tokens = pair(gateway, code.display)
    assert status == 200, tokens
    assert tokens["provider"] == "cedric" and tokens["user_id"].startswith("dev_")
    assert tokens["access_token"].startswith("cdat_") and tokens["refresh_token"].startswith("cdrt_")
    got = ticket(gateway, tokens["access_token"])
    assert got.status_code == 200, got.text
    assert got.json()["ticket"]
    me = gateway.get("/api/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert me.json()["display_name"] == "Brad's iPhone"


def test_a_typed_code_matches_however_it_is_spelled(gateway):
    code = _new_code()
    status, _ = pair(gateway, code.code.lower()[:4] + " " + code.code.lower()[4:])
    assert status == 200


def test_a_code_works_once(gateway):
    code = _new_code()
    assert pair(gateway, code.code)[0] == 200
    # The only code is used, so the window has closed: Hermes refuses before the code is read.
    status, body = pair(gateway, code.code)
    assert status == 400 and "does not support native login" in body["detail"]


def test_a_used_code_is_wrong_while_another_waits(gateway):
    first, _second = _new_code(), _new_code()
    assert pair(gateway, first.code)[0] == 200
    status, body = pair(gateway, first.code)
    assert status == 401 and body["detail"] == "Invalid credentials"


def test_a_wrong_code_is_refused(gateway):
    _new_code()
    status, body = pair(gateway, "ZZZZZZZZ")
    assert status == 401 and body["detail"] == "Invalid credentials"


def test_an_expired_code_closes_the_window(gateway):
    provider = _provider()
    code = provider.store.create_code(ttl=-1)
    provider.forget_window()
    status, body = pair(gateway, code.code)
    assert status == 400


# MARK: refresh and revoke


def test_refresh_rotates_and_the_old_refresh_token_dies(gateway):
    status, tokens = pair(gateway, _new_code().code)
    assert status == 200
    fresh = gateway.post("/auth/native/refresh", json={"refresh_token": tokens["refresh_token"], "provider": "cedric"})
    assert fresh.status_code == 200, fresh.text
    rotated = fresh.json()
    assert rotated["refresh_token"] != tokens["refresh_token"]
    assert ticket(gateway, rotated["access_token"]).status_code == 200
    assert ticket(gateway, tokens["access_token"]).status_code == 401
    # Hermes answers a replay within 30 s with the same rotated tokens (refresh_singleflight
    # coalesces racing refreshes); it never mints a second pair from one refresh token.
    again = gateway.post("/auth/native/refresh", json={"refresh_token": tokens["refresh_token"], "provider": "cedric"})
    assert again.status_code == 200 and again.json()["refresh_token"] == rotated["refresh_token"]
    assert _provider().store.refresh(tokens["refresh_token"]) is None


def test_a_removed_device_is_signed_out(gateway):
    status, tokens = pair(gateway, _new_code().code)
    assert status == 200
    store = _provider().store
    assert store.revoke(tokens["user_id"])
    assert ticket(gateway, tokens["access_token"]).status_code == 401
    refresh = gateway.post("/auth/native/refresh", json={"refresh_token": tokens["refresh_token"], "provider": "cedric"})
    assert refresh.status_code == 401
    assert refresh.json()["error"] == "session_expired"


def test_rpc_lists_and_removes_devices(gateway):
    status, tokens = pair(gateway, _new_code().code)
    assert status == 200
    methods = gateway.manager._plugin_rpc_methods
    listed = methods["plugin.cedric.devices.list"]({}, session_id=None)
    assert [d["id"] for d in listed["devices"]] == [tokens["user_id"]]
    assert "token" not in str(listed)
    assert methods["plugin.cedric.status"]({}, session_id=None) == {
        "version": VERSION, "devices": 1, "address": "", "address_source": "",
        "features": ["pairing", "made", "push", "handoffs", "handoff-review", "cards", "usage", "bots", "link-preview",
                     "turn-context", "inbox", "inbox-adopt", "mail-draft", "scheduled", "pins", "apple-reminders",
                     "threads", "apple-reminder-lists", "reactions"],
        "handoffs": True, "handoff_review": True, "turn_context": True}
    assert methods["plugin.cedric.devices.revoke"]({"device_id": tokens["user_id"]}, session_id=None) == {"revoked": True}
    assert ticket(gateway, tokens["access_token"]).status_code == 401
    with pytest.raises(ValueError):
        methods["plugin.cedric.devices.revoke"]({}, session_id=None)


# MARK: the address (#169)


def test_install_asks_nothing(hermes_home, monkeypatch):
    """Hermes 0.23.6 offers "Edit these now?" after an install only for a plugin with a
    config_schema (plugins_settings/cli.py offer_settings_after_install). Cedric has none."""
    import io

    from rich.console import Console

    from hermes_cli import plugins_cmd
    from hermes_cli.plugins_settings import cli as settings_cli
    from hermes_cli.plugins_settings.fields import plugin_settings_fields

    plugin_dir = hermes_home / "plugins" / "cedric"
    assert plugin_settings_fields("cedric", plugin_dir) == []
    monkeypatch.setattr(plugins_cmd, "_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("install asked a question"))
    out = io.StringIO()
    settings_cli.offer_settings_after_install(Console(file=out), "cedric", plugin_dir)
    assert out.getvalue() == ""
    assert "hermes gateway restart" in (plugin_dir / "after-install.md").read_text()


def _rpc(gateway, name, params=None):
    return gateway.manager._plugin_rpc_methods[f"plugin.cedric.{name}"](params or {}, session_id=None)


def test_the_app_fills_an_empty_address_once(gateway):
    assert _rpc(gateway, "status")["address"] == ""
    saved = _rpc(gateway, "address.set", {"address": "hermes-vm.tail1234.ts.net"})
    assert saved == {"saved": True, "address": ADDRESS, "address_source": "app"}
    # Another phone, or a later connect from another address, doesn't replace it.
    again = _rpc(gateway, "address.set", {"address": "http://192.168.1.20:9119"})
    assert again == {"saved": False, "address": ADDRESS, "address_source": "app"}
    assert _rpc(gateway, "status")["address"] == ADDRESS
    # `hermes cedric pair` runs in another process: it reads the plugin's data folder.
    from conftest import plugin_module
    from plugins.plugin_storage import plugin_data_dir

    assert plugin_module("store").DeviceStore(plugin_data_dir("cedric")).app_address() == ADDRESS


def test_an_address_set_by_hand_is_kept(gateway, hermes_home):
    from hermes_cli.config import load_config_readonly

    (hermes_home / "config.yaml").write_text(
        "plugins:\n  enabled: [cedric]\n  entries:\n    cedric:\n      settings:\n"
        "        address: http://hermes-vm.tail1234.ts.net:9200\n")
    assert load_config_readonly()["plugins"]["entries"]["cedric"]["settings"]["address"].endswith(":9200")
    saved = _rpc(gateway, "address.set", {"address": ADDRESS})
    assert saved == {"saved": False, "address": "http://hermes-vm.tail1234.ts.net:9200", "address_source": "setting"}
    assert _rpc(gateway, "status")["address_source"] == "setting"


def test_a_public_url_is_kept_too(gateway, hermes_home):
    (hermes_home / "config.yaml").write_text(
        "plugins:\n  enabled: [cedric]\ndashboard:\n  public_url: https://hermes-vm.tail1234.ts.net\n")
    saved = _rpc(gateway, "address.set", {"address": ADDRESS})
    assert saved["saved"] is False and saved["address_source"] == "dashboard.public_url"


def test_the_app_can_t_save_an_address_a_phone_can_t_dial(gateway):
    for bad in ("http://127.0.0.1:9119", "", "ftp://hermes-vm"):
        with pytest.raises(ValueError):
            _rpc(gateway, "address.set", {"address": bad})
    assert _rpc(gateway, "status")["address"] == ""


def test_another_providers_tokens_are_left_alone():
    import tempfile
    from pathlib import Path

    from conftest import plugin_module
    from hermes_cli.dashboard_auth import RefreshExpiredError

    store_mod, auth_mod = plugin_module("store"), plugin_module("auth")
    provider = auth_mod.CedricDeviceProvider(store_mod.DeviceStore(Path(tempfile.mkdtemp())))
    assert provider.verify_session(access_token="eyJhbGciOi.someone-elses") is None
    with pytest.raises(RefreshExpiredError):
        provider.refresh_session(refresh_token="someone-elses")


# MARK: what the app sends


def test_the_app_s_exact_requests_pair(gateway):
    """Byte for byte what `PairingClient.swift` sends: no cookie jar (it copies the
    `name=value` pairs from Set-Cookie into a Cookie header itself), its loopback redirect,
    a UUID state, an empty device name and no Origin header."""
    import uuid

    code = _new_code(name="Brad's iPhone")
    verifier, challenge = _pkce()
    state = str(uuid.uuid4()).upper()
    gateway.cookies.clear()
    start = gateway.get("/auth/native/authorize", params={
        "provider": "cedric", "code_challenge": challenge, "code_challenge_method": "S256",
        "redirect_uri": "http://127.0.0.1:53682/cedric-pair", "state": state})
    assert start.status_code == 302
    cookie = "; ".join(line.split(";", 1)[0].strip() for line in start.headers.get_list("set-cookie"))
    assert cookie
    gateway.cookies.clear()
    login = gateway.post("/auth/password-login", content=json_body(
        {"provider": "cedric", "username": "", "password": code.code}),
        headers={"Content-Type": "application/json", "Cookie": cookie})
    assert login.status_code == 200, login.text
    query = parse_qs(urlparse(login.json()["next"]).query)
    assert query["state"] == [state]
    gateway.cookies.clear()
    token = gateway.post("/auth/native/token", content=json_body({"code": query["code"][0], "code_verifier": verifier}),
                         headers={"Content-Type": "application/json"})
    assert token.status_code == 200, token.text
    tokens = token.json()
    assert tokens["access_token"].startswith("cdat_") and tokens["refresh_token"].startswith("cdrt_")
    assert ticket(gateway, tokens["access_token"]).status_code == 200
    assert _provider().store.devices()[0].name == "Brad's iPhone"


def test_an_unknown_provider_is_a_404(gateway):
    """`PairingClient` reads 404 from authorize as "no plugin"."""
    _, challenge = _pkce()
    start = gateway.get("/auth/native/authorize", params={
        "provider": "nope", "code_challenge": challenge, "code_challenge_method": "S256",
        "redirect_uri": "http://127.0.0.1:53682/cedric-pair", "state": "s"})
    assert start.status_code == 404


def json_body(value) -> bytes:
    import json

    return json.dumps(value).encode()
