"""`hermes cedric …` output and the QR payload (no Hermes)."""
from __future__ import annotations

import argparse
from urllib.parse import parse_qs, urlsplit

import pytest

from conftest import plugin_module

cli_mod, store_mod = plugin_module("cli"), plugin_module("store")


@pytest.fixture
def store(tmp_path):
    return store_mod.DeviceStore(tmp_path / "cedric")


def nothing_found(config):
    return "", ""


def make_cli(store, *, config=None, setting="", problems=(), detect=nothing_found, bots=()):
    cli = cli_mod.CedricCLI(store=lambda: store, config=lambda: config or {}, setting=lambda key: setting,
                            version="0.1.1", problems=lambda: list(problems), detect=detect,
                            bots=lambda: list(bots))
    parser = argparse.ArgumentParser(prog="hermes cedric")
    cli.setup(parser)
    return cli, parser


def run(store, argv, **kwargs):
    cli, parser = make_cli(store, **kwargs)
    lines: list[str] = []
    code = cli.run(parser.parse_args(argv), out=lines.append)
    return code, "\n".join(lines)


def test_pair_prints_the_code_address_and_expiry(store):
    code, out = run(store, ["pair", "--address", "hermes-vm.tail1234.ts.net"])
    assert code == 0
    assert "Address:           http://hermes-vm.tail1234.ts.net:9119" in out
    assert "Or type the code:" in out and "Works once" in out
    assert store.has_waiting_code()


def test_pair_uses_the_public_url_hermes_checks(store):
    code, out = run(store, ["pair"], config={"dashboard": {"public_url": "http://hermes-vm.tail1234.ts.net:9119/"}})
    assert code == 0 and "http://hermes-vm.tail1234.ts.net:9119" in out


def test_pair_asks_for_an_address_only_when_nothing_is_found(store):
    code, out = run(store, ["pair"], config={"webapp": {"enabled": True, "host": "0.0.0.0"}})
    assert code == 1 and "--address" in out and "couldn't find one" in out
    assert not store.has_waiting_code()


def test_pair_refuses_when_the_gateway_cant_load_the_provider(store):
    code, out = run(store, ["pair", "--address", "x"], problems=["plugins.isolation is 'host'"])
    assert code == 1 and "Can't pair yet" in out
    assert not store.has_waiting_code()


def test_the_qr_payload_is_what_the_app_reads():
    url = cli_mod.pair_url("http://hermes-vm.tail1234.ts.net:9119", "K7QP4ZXM", 1_765_000_300)
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc) == ("cedric", "pair")
    assert parse_qs(parts.query) == {"v": ["1"], "address": ["http://hermes-vm.tail1234.ts.net:9119"],
                                     "code": ["K7QP4ZXM"], "exp": ["1765000300"]}


def test_qr_renders_when_qrcode_is_installed():
    pytest.importorskip("qrcode")
    assert len(cli_mod.render_qr("cedric://pair?v=1").splitlines()) > 10


def test_devices_and_revoke(store):
    device = store.redeem(store.create_code().code, device_name="Brad's iPhone").device
    _, out = run(store, ["devices"])
    assert device.id in out and "Brad's iPhone" in out and "active" in out
    code, out = run(store, ["revoke", "brad's iphone"])
    assert code == 0 and "Removed Brad's iPhone" in out
    _, out = run(store, ["devices"])
    assert "No paired devices" in out
    _, out = run(store, ["devices", "--all"])
    assert "removed" in out
    code, out = run(store, ["revoke", device.id])
    assert code == 1


def test_status(store):
    store.create_code()
    code, out = run(store, ["status"])
    assert code == 0 and "cedric plugin 0.1.1" in out and "Codes waiting:  1" in out
    assert "Address:        none yet" in out


# MARK: the address, most reliable first (#169)

TAILNET = "hermes-vm.tail1234.ts.net"


def test_an_address_set_by_hand_beats_the_app_s(store):
    store.save_app_address("http://other.tail1234.ts.net:9119")
    code, out = run(store, ["pair"], setting=f"{TAILNET}:9200")
    assert code == 0 and f"http://{TAILNET}:9200  (set by hand" in out


def test_the_app_s_address_beats_a_guess(store):
    assert store.save_app_address(f"http://{TAILNET}:9119")
    assert not store.save_app_address("http://192.168.1.20:9119")  # first one wins
    code, out = run(store, ["pair"], detect=lambda config: ("http://192.168.1.20:9119", "lan"))
    assert code == 0 and f"http://{TAILNET}:9119  (saved by Cedric on your iPhone)" in out
    assert "Wrong address?" not in out


def test_a_guess_says_so_and_how_to_fix_it(store):
    code, out = run(store, ["pair"], detect=lambda config: (f"http://{TAILNET}:9119", "tailscale"))
    assert code == 0 and "guessed from this machine's Tailscale name" in out and "Wrong address?" in out
    _, out = run(store, ["status"], detect=lambda config: (f"http://{TAILNET}:9119", "tailscale"))
    assert f"Address:        http://{TAILNET}:9119  (guessed" in out


addresses = plugin_module("address")


@pytest.fixture
def fake_tailscale(tmp_path, monkeypatch):
    """A ``tailscale`` on PATH that prints ``status --json`` the way Tailscale 1.x does."""
    folder = tmp_path / "bin"
    folder.mkdir()

    def install(status: dict, exit_code: int = 0):
        import json
        script = folder / "tailscale"
        script.write_text(f"#!/bin/sh\n/bin/cat <<'JSON'\n{json.dumps(status)}\nJSON\nexit {exit_code}\n")
        script.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))
    return install


def test_tailscale_gives_its_magicdns_name_and_the_gateway_port(store, fake_tailscale, monkeypatch):
    fake_tailscale({"BackendState": "Running", "Self": {"DNSName": f"{TAILNET}.", "HostName": "hermes-vm"}})
    monkeypatch.setattr(addresses, "lan_ip", lambda: "192.168.1.20")
    assert addresses.tailscale_name() == TAILNET
    code, out = run(store, ["pair"], detect=addresses.guess)
    assert code == 0 and f"Address:           http://{TAILNET}:9119  (guessed" in out
    # With the Webapp listener on every interface, /api/ws lives on its port.
    assert addresses.guess({"webapp": {"enabled": True, "host": "0.0.0.0", "port": 9300}}) == (
        f"http://{TAILNET}:9300", "tailscale")
    # On loopback only, no phone can reach it: no guess.
    assert addresses.guess({"webapp": {"enabled": True, "host": "127.0.0.1"}}) == ("", "")


def test_a_stopped_or_missing_tailscale_falls_back_to_the_lan(fake_tailscale, monkeypatch, tmp_path):
    monkeypatch.setattr(addresses, "lan_ip", lambda: "192.168.1.20")
    monkeypatch.setattr(addresses, "_MAC_TAILSCALE", str(tmp_path / "none"))
    fake_tailscale({"BackendState": "Stopped", "Self": {"DNSName": f"{TAILNET}."}})
    assert addresses.guess({}) == ("http://192.168.1.20:9119", "lan")
    fake_tailscale({}, exit_code=1)
    assert addresses.guess({}) == ("http://192.168.1.20:9119", "lan")
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert addresses.tailscale_name() == ""


def test_no_address_at_all(store, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(addresses, "_MAC_TAILSCALE", str(tmp_path / "none"))
    monkeypatch.setattr(addresses, "lan_ip", lambda: "")
    code, out = run(store, ["pair"], detect=addresses.guess)
    assert code == 1 and "couldn't find one" in out
    assert not store.has_waiting_code()


@pytest.mark.parametrize("raw, expected", [
    (TAILNET, f"http://{TAILNET}:9119"),
    (f"https://{TAILNET}/", f"https://{TAILNET}"),
    ("http://192.168.1.20:9120", "http://192.168.1.20:9120"),
    ("http://127.0.0.1:9119", ""),
    ("localhost", ""),
    ("http://0.0.0.0:9119", ""),
    ("ftp://hermes-vm", ""),
    ("http://hermes-vm:notaport", ""),
    ("", ""),
])
def test_only_an_address_a_phone_can_dial_is_saved(raw, expected):
    assert addresses.phone_address(raw) == expected


# MARK: each bot's own copy (#203)

def test_status_lists_bots_and_one_command_for_all_of_them(store):
    bots_mod = plugin_module("bots")
    bots = [bots_mod.Bot("default", "on", "0.3.0"), bots_mod.Bot("home-assistant", "missing"),
            bots_mod.Bot("ledger", "old", "0.1.0"), bots_mod.Bot("pip", "off", "0.3.0")]
    code, out = run(store, ["status"], bots=bots)
    assert code == 0
    assert "default         on (0.3.0)" in out
    assert "home-assistant  not installed" in out
    assert "ledger          on, but 0.1.0 has no Made list" in out
    assert "pip             installed but off" in out
    # #209: one command, not a line per bot.
    assert out.count("hermes -p") == 0
    assert "    hermes cedric enable-all" in out
    assert out.rstrip().endswith("hermes gateway restart")


def test_status_says_nothing_to_fix_when_every_bot_has_it(store):
    bots_mod = plugin_module("bots")
    code, out = run(store, ["status"], bots=[bots_mod.Bot("default", "on", "0.3.0")])
    assert code == 0 and "To turn it on" not in out


def test_status_survives_a_bot_check_that_fails(store):
    def broken():
        raise OSError("no access")
    cli = cli_mod.CedricCLI(store=lambda: store, config=dict, setting=lambda key: "", version="0.1.1",
                            problems=list, detect=nothing_found, bots=broken)
    lines: list[str] = []
    assert cli.status(lines.append) == 0
    assert any("couldn't check (no access)" in line for line in lines)


# MARK: enable-all (#209)

REV = "0123456789abcdef0123456789abcdef01234567"


def enable_all(store, bots, outcomes, source=None):
    bots_mod = plugin_module("bots")
    asked: list[str] = []

    def turn_on(profile):
        asked.append(profile)
        return outcomes[profile]
    cli = cli_mod.CedricCLI(store=lambda: store, config=dict, setting=lambda key: "", version="0.4.1",
                            problems=list, detect=nothing_found, bots=lambda: bots, turn_on=turn_on,
                            source=lambda: source or bots_mod.Source("https://github.com/bradr93/cedric-bot-app.git#plugin", REV, True))
    parser = argparse.ArgumentParser(prog="hermes cedric")
    cli.setup(parser)
    lines: list[str] = []
    code = cli.run(parser.parse_args(["enable-all"]), out=lines.append)
    return code, "\n".join(lines), asked


def test_enable_all_turns_on_only_bots_that_need_it_and_says_restart(store):
    b = plugin_module("bots")
    bots = [b.Bot("default", "on", "0.4.1"), b.Bot("scout", "missing"), b.Bot("pip", "off", "0.4.1")]
    code, out, asked = enable_all(store, bots, {"scout": b.Outcome("scout", "turned_on", "0.4.1"),
                                                "pip": b.Outcome("pip", "turned_on", "0.4.1")})
    assert code == 0 and asked == ["scout", "pip"]
    assert "default  already on (0.4.1)" in out and "scout    turned on (0.4.1)" in out
    assert out.endswith("Restart Hermes so every bot loads it: hermes gateway restart")


def test_enable_all_with_nothing_to_do(store):
    b = plugin_module("bots")
    code, out, asked = enable_all(store, [b.Bot("default", "on", "0.4.1")], {})
    assert code == 0 and asked == [] and out.endswith("Every bot has it. Nothing to do.")


def test_enable_all_gives_one_pinned_command_for_what_it_couldnt_do(store):
    b = plugin_module("bots")
    bots = [b.Bot("default", "on", "0.4.1"), b.Bot("scout", "missing"), b.Bot("pip", "missing"), b.Bot("ha", "off")]
    code, out, _ = enable_all(store, bots, {"scout": b.Outcome("scout", "failed", reason="disk full"),
                                            "pip": b.Outcome("pip", "turned_on", "0.4.1"),
                                            "ha": b.Outcome("ha", "failed", reason="refused")})
    assert code == 1
    assert "scout    couldn't turn it on: disk full" in out
    loop = [line.strip() for line in out.splitlines() if line.strip().startswith("for b in")]
    assert loop == ['for b in scout ha; do hermes -p "$b" plugins install '
                    f'https://github.com/bradr93/cedric-bot-app.git#plugin --ref {REV} --force --enable; '
                    'done && hermes gateway restart']


def test_without_an_install_record_the_command_says_it_uses_the_default_branch(store):
    b = plugin_module("bots")
    code, out, _ = enable_all(store, [b.Bot("scout", "missing")],
                              {"scout": b.Outcome("scout", "failed", reason="x")}, source=b.Source(b.DEFAULT_SOURCE))
    assert "plugins install bradr93/cedric-bot-app/plugin --force --enable" in out
    assert "--ref" not in out and "default branch" in out


def test_read_source_needs_a_full_commit(tmp_path):
    b = plugin_module("bots")
    (tmp_path / ".install-metadata.json").write_text(
        '{"cedric": {"source": "https://example.com/x.git#plugin", "revision": "abc123", "pinned": false}}')
    assert b.read_source(tmp_path) == b.Source("https://example.com/x.git#plugin", None, False)
    (tmp_path / ".install-metadata.json").write_text("not json")
    assert b.read_source(tmp_path) == b.Source(b.DEFAULT_SOURCE)
    assert b.read_source(tmp_path / "missing") == b.Source(b.DEFAULT_SOURCE)


def test_homes_skip_a_profiles_default_folder(tmp_path):
    b = plugin_module("bots")
    (tmp_path / "profiles" / "default").mkdir(parents=True)
    (tmp_path / "profiles" / "scout").mkdir()
    (tmp_path / "profiles" / "scout" / "config.yaml").write_text("model: x\n")  # a bot, not a leftover folder
    (tmp_path / "profiles" / "Not_A_Bot").mkdir()
    assert list(b.homes(tmp_path)) == ["default", "scout"]
