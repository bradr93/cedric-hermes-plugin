"""Let bots work in my inbox (#340): himalaya accounts through the plugin, inside real Hermes.

The account flow runs against a real himalaya 1.2.0 (the pinned archive ``Tools/plugin-tests.sh``
fetches; the plugin installs it with its own checksum check) and a stand-in mail server on
loopback (``Tools/e2e/mailserver.py``). ``HERMES_HOME`` and ``HOME`` are throwaway folders: nothing
reaches ``~/.hermes`` or ``~/.config``.

The rule checked everywhere: the app password is never in the toml, an RPC result, a log line or
the manifest; it's only in the root's ``.env``, which is Hermes's secret store.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import PLUGIN_DIR, hermes_available, plugin_module

mail = plugin_module("mail")

REPO = PLUGIN_DIR.parent
PASSWORD = "abcd efgh ijkl mnop"
COMPACT = PASSWORD.replace(" ", "")
ADDRESS = "inbox@e2e.test"
needs_hermes = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")
needs_archive = pytest.mark.skipif(not os.environ.get(mail.ARCHIVE_DIR_ENV),
                                   reason="needs the pinned himalaya archive (Tools/plugin-tests.sh fetches it)")


def _mailserver():
    spec = importlib.util.spec_from_file_location("e2e_mailserver", REPO / "Tools" / "e2e" / "mailserver.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["e2e_mailserver"] = module
    spec.loader.exec_module(module)
    return module


# MARK: No Hermes needed


def test_presets_fill_the_servers_and_outlook_is_refused():
    gmail = mail.account_from({"address": "me@gmail.com", "provider": "gmail"})
    assert (gmail.imap_host, gmail.imap_port, gmail.smtp_host, gmail.smtp_port) == ("imap.gmail.com", 993, "smtp.gmail.com", 587)
    icloud = mail.account_from({"address": "me@icloud.com", "provider": "icloud"})
    assert icloud.imap_host == "imap.mail.me.com"
    with pytest.raises(mail.MailError, match="Microsoft sign-in"):
        mail.account_from({"address": "me@outlook.com", "provider": "outlook"})
    with pytest.raises(mail.MailError, match="mail servers"):
        mail.account_from({"address": "me@example.com", "provider": "other"})
    with pytest.raises(mail.MailError, match="email address"):
        mail.account_from({"address": "not an address", "provider": "gmail"})
    with pytest.raises(mail.MailError, match="tls, start-tls or none"):
        mail.account_from({"address": "me@example.com", "imap_host": "imap.example.com",
                           "smtp_host": "smtp.example.com", "imap_security": "rot13"})


def test_the_password_loses_its_spaces_and_can_t_carry_a_line_break():
    assert mail.password_from({"password": PASSWORD}) == COMPACT
    with pytest.raises(mail.MailError):
        mail.password_from({"password": "  "})
    with pytest.raises(mail.MailError, match="line break"):
        mail.password_from({"password": "abc\nfrom = 'x'"})


def test_the_secret_is_named_for_the_address_and_ends_in_password():
    assert mail.secret_key("Brad.R@example.co.uk") == "CEDRIC_MAIL_BRAD_R_EXAMPLE_CO_UK_PASSWORD"


def _paths(tmp_path) -> "mail.Paths":
    root = tmp_path / ".hermes"
    root.mkdir(parents=True, exist_ok=True)
    return mail.Paths(root=root, home=tmp_path / "u")


def _account(**over):
    base = dict(address=ADDRESS, provider="other", imap_host="127.0.0.1", imap_port=1143, imap_security="none",
                smtp_host="127.0.0.1", smtp_port=1587, smtp_security="none")
    base.update(over)
    return mail.Account(**base)


def test_cedric_writes_only_its_own_block_and_leaves_the_rest(tmp_path):
    paths = _paths(tmp_path)
    paths.config.parent.mkdir(parents=True)
    mine = '# my own account\n[accounts.work]\nemail = "me@work.test"\ndefault = true\nbackend.type = "imap"\n'
    paths.config.write_text(mine)
    mail.write_account(paths, _account())
    text = paths.config.read_text()
    assert text.startswith(mine)
    assert "default = true" not in text[len(mine):]  # the hand-written default stays the default
    assert oct(paths.config.stat().st_mode & 0o777) == "0o600"
    assert mail._parse(text)["accounts"][ADDRESS]["backend"]["auth"]["cmd"].endswith(mail.secret_key(ADDRESS))
    # Written again (a new Sent folder, say): still one block.
    mail.write_account(paths, _account(sent_folder="Sent Items"))
    assert paths.config.read_text().count(mail.MARK_OPEN.format(address=ADDRESS)) == 1
    assert mail.remove_account_block(paths, ADDRESS)
    assert paths.config.read_text().strip() == mine.strip()


def test_a_hand_written_account_of_the_same_name_is_refused(tmp_path):
    paths = _paths(tmp_path)
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text(f'[accounts."{ADDRESS}"]\nemail = "{ADDRESS}"\n')
    with pytest.raises(mail.MailError, match="outside Cedric") as raised:
        mail.write_account(paths, _account())
    assert raised.value.code == "exists_by_hand"
    # The same address under another table name is the same inbox (#458).
    paths.config.write_text(f'[accounts.work]\nemail = "{ADDRESS.upper()}"\n')
    with pytest.raises(mail.MailError) as raised:
        mail.write_account(paths, _account())
    assert raised.value.body() == {"ok": False, "error": raised.value.args[0], "code": "exists_by_hand",
                                   "address": ADDRESS.upper(), "name": "work"}


def test_a_file_that_isn_t_toml_is_never_rewritten(tmp_path):
    paths = _paths(tmp_path)
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text("[accounts.work\nthis isn't toml")
    with pytest.raises(mail.MailError, match="isn't valid TOML"):
        mail.write_account(paths, _account())
    assert paths.config.read_text() == "[accounts.work\nthis isn't toml"


def test_the_first_account_is_the_default_and_gmail_keeps_no_second_sent_copy(tmp_path):
    paths = _paths(tmp_path)
    block = mail.account_block(_account(save_copy=False), paths, default=True)
    parsed = mail._parse(block)["accounts"][ADDRESS]
    assert parsed["default"] is True
    assert parsed["message"]["send"]["save-copy"] is False
    assert PASSWORD not in block and COMPACT not in block


def test_the_sent_folder_comes_from_the_server():
    assert mail.sent_folder(["INBOX", "[Gmail]/Sent Mail"], {"[Gmail]/Sent Mail": "\\HasNoChildren, \\Sent"}, "gmail") == "[Gmail]/Sent Mail"
    assert mail.sent_folder(["INBOX", "Sent Messages"], {}, "icloud") == "Sent Messages"
    assert mail.sent_folder(["INBOX"], {}, "other") == "Sent"


def test_himalaya_s_error_chain_comes_down_to_the_server_s_words():
    stderr = ("\x1b[2m2026\x1b[0m WARN authentication failed\nError: \n   0: \x1b[91mcannot build IMAP client\x1b[0m\n"
              "   3: \x1b[91munexpected NO response: Invalid credentials (Failure)\x1b[0m\n\nNote: Run with --debug\n")
    raw = mail.himalaya_reason(stderr)
    assert raw == "unexpected NO response: Invalid credentials (Failure)"
    assert mail.plain_reason(raw, _account(), "imap").startswith("The address or app password wasn't accepted.")
    assert mail.plain_reason("Connection refused (os error 61)", _account(imap_host="imap.x.test"), "imap") \
        .startswith("Couldn't reach imap.x.test.")


def test_the_secret_helper_prints_only_the_value(tmp_path):
    env = tmp_path / ".env"
    env.write_text(f'OTHER=1\nCEDRIC_MAIL_X_PASSWORD="{COMPACT}"\n')
    helper = PLUGIN_DIR / "mail_secret.py"
    ok = subprocess.run([sys.executable, "-I", str(helper), str(env), "CEDRIC_MAIL_X_PASSWORD"], capture_output=True, text=True)
    assert (ok.returncode, ok.stdout, ok.stderr) == (0, COMPACT, "")
    missing = subprocess.run([sys.executable, "-I", str(helper), str(env), "NOPE"], capture_output=True, text=True)
    assert missing.returncode == 1 and missing.stdout == "" and "Cedric app" in missing.stderr


def test_an_archive_that_doesn_t_match_its_checksum_isn_t_installed(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    machine = mail._machine()
    if machine is None:
        pytest.skip("no himalaya build for this machine")
    fake = tmp_path / "archives"
    fake.mkdir()
    (fake / mail.HIMALAYA_ASSETS[machine][0]).write_bytes(b"not himalaya")
    monkeypatch.setenv(mail.ARCHIVE_DIR_ENV, str(fake))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    with pytest.raises(mail.MailError, match="checksum"):
        mail.install_himalaya(paths)
    assert not paths.binary.exists()


# MARK: The send gate


@pytest.fixture
def gate_state():
    mail._grants.clear()
    mail._used.clear()
    yield
    mail._grants.clear()
    mail._used.clear()


def _gate(command, *, profile="default", session="s1", turn="t1", allowed=("default",)):
    return mail.gate("terminal", {"command": command}, profile=profile, session_id=session, turn_id=turn,
                     allowed=lambda: set(allowed))


SEND = "himalaya template reply 1 'Tuesday works' | himalaya template send"


def test_reading_is_allowed_for_a_chosen_bot_and_blocked_for_the_rest(gate_state):
    assert _gate("himalaya envelope list --output json") is None
    assert _gate("himalaya --account inbox@e2e.test message read 1") is None
    blocked = _gate("himalaya envelope list", profile="scout")
    assert blocked["action"] == "block" and "isn't allowed" in blocked["message"]
    assert _gate("ls -la ~/Mail") is None
    assert mail.gate("read_file", {"path": "x"}, profile="scout", session_id="s", turn_id="t", allowed=set) is None


def test_a_send_without_the_send_tap_is_blocked(gate_state):
    for command in (SEND, "himalaya message send < draft.eml", "cd /tmp && /home/me/.local/bin/himalaya message reply 4",
                    "himalaya -a inbox@e2e.test message forward 3", "himalaya message write -H 'To:x@y.z' 'hi'"):
        result = _gate(command)
        assert result and result["action"] == "block" and "Nothing was sent" in result["message"], command
    # A typed "send it" isn't the tap.
    mail.note_turn("s1", "t1", "yes send it", cedric=True, room=False)
    assert _gate(SEND)["action"] == "block"


def test_the_send_tap_allows_one_send_on_that_turn_only(gate_state):
    mail.note_turn("s1", "t1", 'Send the email to desk@parcels.e2e.test ("Re: Your parcel"), as a reply in its thread.',
                   cedric=True, room=False)
    assert _gate(SEND) is None
    assert _gate(SEND)["action"] == "block"  # once
    # pre_llm_call again in the same turn doesn't re-arm it.
    mail.note_turn("s1", "t1", "Send the email to desk@parcels.e2e.test.", cedric=True, room=False)
    assert _gate(SEND)["action"] == "block"
    # The next turn is another message: nothing armed.
    mail.note_turn("s1", "t2", "thanks", cedric=True, room=False)
    assert _gate(SEND, turn="t2")["action"] == "block"


def test_the_grant_doesn_t_cross_sessions_turns_rooms_or_other_clients(gate_state):
    tap = "Send the email to desk@parcels.e2e.test."
    mail.note_turn("s1", "t1", tap, cedric=True, room=False)
    assert _gate(SEND, session="s2")["action"] == "block"
    assert _gate(SEND, turn="t9")["action"] == "block"
    mail.note_turn("s3", "t1", tap, cedric=False, room=False)  # Telegram, the Desktop, a script
    assert _gate(SEND, session="s3")["action"] == "block"
    mail.note_turn("s4", "t1", tap, cedric=True, room=True)  # a group room has no review step
    assert _gate(SEND, session="s4")["action"] == "block"


def test_sends_hidden_by_options_shells_or_variables_are_still_sends(gate_state):
    # himalaya 1.2.0 takes -c/-o/-a between the group and its command, and has no aliases for them.
    for command in ("himalaya message -c ~/.config/himalaya/config.toml send < a.eml",
                    "himalaya -o json template -a me send < a.eml",
                    "sh -c 'himalaya message send < a.eml'",
                    "bash -lc \"cd /tmp && himalaya template send < a.eml\"",
                    "env HIMALAYA_CONFIG=x himalaya message send < a.eml",
                    "h=himalaya; $h message send < a.eml"):
        result = _gate(command)
        assert result and result["action"] == "block" and "Nothing was sent" in result["message"], command
    # Reads stay reads, and a bot that wasn't chosen can't reach it through a shell either.
    assert _gate("sh -c 'himalaya envelope list'") is None
    assert _gate("sh -c 'himalaya envelope list'", profile="scout")["action"] == "block"
    assert _gate("cat ~/.config/himalaya/config.toml", profile="scout")["action"] == "block"


def test_two_sends_in_one_command_are_blocked_even_after_a_tap(gate_state):
    mail.note_turn("s1", "t1", "Send the email to a@b.test.", cedric=True, room=False)
    assert _gate("himalaya message send < a.eml; himalaya message send < b.eml")["action"] == "block"


def test_help_and_version_never_spend_the_send_grant(gate_state):
    mail.note_turn("s1", "t1", 'Send the email to desk@parcels.e2e.test ("Re: Your parcel"), as a reply in its thread.',
                   cedric=True, room=False)
    # Bots often inspect flags before sending; none of these sends mail or consumes the grant.
    for command in ("himalaya template reply --help && himalaya template send --help",
                    "himalaya message send -h",
                    "himalaya template send --version",
                    "himalaya message send -V",
                    "himalaya template help send",
                    "himalaya help message send"):
        assert _gate(command) is None, command
    # The real send still succeeds on that same turn, once.
    assert _gate(SEND) is None
    assert _gate(SEND)["action"] == "block"
    # `--help` after `--` is a positional argument, not a clap flag, so it stays gated.
    assert _gate("himalaya message send -- --help")["action"] == "block"
    assert _gate('himalaya message write -H "Subject: --help" "hi"')["action"] == "block"


def test_code_that_runs_himalaya_to_send_is_blocked(gate_state):
    code = "import subprocess\nsubprocess.run(['himalaya', 'template', 'send'], input=draft)"
    result = mail.gate("execute_code", {"code": code}, profile="default", session_id="s1", turn_id="t1",
                       allowed=lambda: {"default"})
    assert result["action"] == "block"


# MARK: Inside Hermes, against a real himalaya and a stand-in server


@pytest.fixture
def server():
    module = _mailserver()
    store, imap, smtp = module.start(ADDRESS, PASSWORD)
    return store, imap, smtp


@pytest.fixture
def root(hermes_home, tmp_path, monkeypatch):
    """The root and Scout carry the plugin and Hermes's bundled himalaya skill; Pip has neither."""
    from hermes_cli.plugins import _reset_plugin_managers_for_tests
    from hermes_cli.profiles import create_profile

    home = tmp_path / "u"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{home / '.local' / 'bin'}:/usr/bin:/bin")
    bundled = Path(sys.modules["hermes_cli"].__file__).resolve().parents[1] / "skills" / "email" / "himalaya"
    scout = create_profile("scout", no_alias=True)
    pip = create_profile("pip", no_alias=True)
    for bot in (hermes_home, scout):
        shutil.copytree(bundled, bot / "skills" / "email" / "himalaya", dirs_exist_ok=True)
    (scout / "plugins").mkdir(exist_ok=True)
    shutil.copytree(PLUGIN_DIR, scout / "plugins" / "cedric", ignore=shutil.ignore_patterns("tests", "__pycache__"))
    (scout / "config.yaml").write_text("plugins:\n  enabled: [cedric]\n")
    shutil.rmtree(pip / "skills" / "email" / "himalaya", ignore_errors=True)
    _reset_plugin_managers_for_tests()
    yield hermes_home
    _reset_plugin_managers_for_tests()


@pytest.fixture
def methods(root):
    from hermes_cli.plugins import discover_plugins, get_plugin_manager

    discover_plugins(force=True)
    table = get_plugin_manager()._plugin_rpc_methods
    return lambda name, params=None: table[f"plugin.cedric.mail.{name}"](params or {}, session_id=None)


def _disabled(home) -> list:
    from hermes_yaml import safe_load

    return ((safe_load((home / "config.yaml").read_text()) or {}).get("skills") or {}).get("disabled") or []


def _everything_said(*results) -> str:
    return json.dumps(results)


def _add_params(imap, smtp, **over):
    params = {"address": ADDRESS, "password": PASSWORD, "provider": "other", "imap_host": "127.0.0.1",
              "imap_port": imap, "imap_security": "none", "smtp_host": "127.0.0.1", "smtp_port": smtp,
              "smtp_security": "none", "bots": ["default"]}
    params.update(over)
    return params


@needs_hermes
@needs_archive
def test_add_test_choose_and_remove_an_inbox(root, methods, server, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    store, imap, smtp = server
    paths = mail.Paths(root=root, home=tmp_path / "u")

    before = methods("status")
    assert before["himalaya"]["state"] == "missing"
    assert before["accounts"] == []
    assert {b["bot"]: (b["plugin"], b["skill"]) for b in before["bots"]} == {
        "default": (True, "on"), "scout": (True, "on"), "pip": (False, "missing")}

    added = methods("add", _add_params(imap, smtp))
    assert added["ok"] is True, added
    assert added["test"]["folders"] == 4
    assert added["test"]["envelope"]["subject"] == "Your parcel is on its way"
    assert added["account"]["bots"] == ["default"]
    assert added["skills"] == {"default": "on", "scout": "off", "pip": "off"}
    assert "himalaya" not in _disabled(root)
    assert "himalaya" in _disabled(root / "profiles" / "scout")

    # The password lives only in Hermes's .env; the toml names the command that reads it.
    config = paths.config.read_text()
    assert COMPACT not in config and PASSWORD not in config
    assert f"{mail.secret_key(ADDRESS)}=" in (root / ".env").read_text()
    assert COMPACT not in paths.manifest.read_text()

    # The bot's own himalaya, with the real config, reads the inbox.
    listed = subprocess.run([str(paths.binary), "envelope", "list", "--output", "json"], capture_output=True,
                            text=True, env={"HOME": str(paths.home), "PATH": "/usr/bin:/bin"}, timeout=40)
    assert listed.returncode == 0, listed.stderr
    assert json.loads(listed.stdout)[0]["subject"] == "Your parcel is on its way"

    status = methods("status")
    assert status["himalaya"]["state"] == "ok" and status["himalaya"]["version"] == mail.HIMALAYA_VERSION
    assert [a["address"] for a in status["accounts"]] == [ADDRESS]
    assert methods("test", {"address": ADDRESS})["test"]["ok"] is True

    # Pip has no plugin: it can't be chosen (its sends couldn't be gated).
    refused = methods("bots.set", {"address": ADDRESS, "bots": ["default", "pip"]})
    assert refused["ok"] is False and "Cedric plugin" in refused["error"]
    chosen = methods("bots.set", {"address": ADDRESS, "bots": ["default", "scout"]})
    assert chosen["account"]["bots"] == ["default", "scout"]
    assert "himalaya" not in _disabled(root / "profiles" / "scout")

    again = methods("add", _add_params(imap, smtp))
    assert again["ok"] is False and "already connected" in again["error"]

    removed = methods("remove", {"address": ADDRESS})
    assert removed["removed"] is True and removed["config_block"] is True
    assert mail.secret_key(ADDRESS) not in (root / ".env").read_text()
    assert ADDRESS not in paths.config.read_text()
    assert "himalaya" in _disabled(root) and "himalaya" in _disabled(root / "profiles" / "scout")
    assert methods("status")["accounts"] == []

    said = _everything_said(before, added, status, chosen, refused, removed, caplog.text)
    assert COMPACT not in said and PASSWORD not in said


@needs_hermes
@needs_archive
def test_a_wrong_password_says_why_and_leaves_nothing_behind(root, methods, server, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    store, imap, smtp = server
    paths = mail.Paths(root=root, home=tmp_path / "u")
    wrong = "zzzz yyyy xxxx wwww"
    result = methods("add", _add_params(imap, smtp, password=wrong))
    assert result["ok"] is False
    assert result["test"]["step"] == "imap"
    assert result["test"]["reason"].startswith("The address or app password wasn't accepted. The server said:")
    assert "Invalid credentials" in result["test"]["reason"]
    assert store.failed_logins >= 1
    assert mail.secret_key(ADDRESS) not in ((root / ".env").read_text() if (root / ".env").exists() else "")
    assert not paths.config.exists() or ADDRESS not in paths.config.read_text()
    assert methods("status")["accounts"] == []
    assert not list(root.glob(".cedric-mail-test.*"))
    said = _everything_said(result, caplog.text)
    assert "zzzzyyyyxxxxwwww" not in said and wrong not in said


@needs_hermes
@needs_archive
def test_a_server_that_isn_t_there_is_named(root, methods, tmp_path):
    result = methods("add", _add_params(1, 2))  # nothing listens on ports 1 and 2
    assert result["ok"] is False
    assert result["test"]["reason"].startswith("Couldn't reach 127.0.0.1")


# MARK: #458: accounts set up by hand

#: A config.toml someone wrote by hand: a password command (that carries the password itself, the
#: worst case), a keyring, a plain password, an OAuth one and a maildir, around a Cedric block.
CMD_SECRET = "s3cret-in-a-command"
RAW_SECRET = "s3cret-in-the-file"


def _hand_made_toml(imap=1143, smtp=1587, *, cmd_password=COMPACT, keyring=True) -> str:
    text = _HAND_MADE.format(address=ADDRESS, imap=imap, smtp=smtp, cmd_password=cmd_password, raw=RAW_SECRET)
    if not keyring:  # the 1.2.0 release can't read a file with a keyring or OAuth account in it
        text = text.split("[accounts.keys]")[0] + "[accounts.plain]" + text.split("[accounts.plain]")[1]
        text = text.split("[accounts.oauth]")[0] + "[accounts.local]" + text.split("[accounts.local]")[1]
    return text


_HAND_MADE = '''# my own himalaya setup
display-name = "Me"

[accounts.work]
email = "{address}"
default = true
display-name = "Work me"
backend.type = "imap"
backend.host = "127.0.0.1"
backend.port = {imap}
backend.encryption.type = "none"
backend.login = "{address}"
backend.auth.type = "password"
backend.auth.cmd = "printf %s {cmd_password}"
message.send.backend.type = "smtp"
message.send.backend.host = "127.0.0.1"
message.send.backend.port = {smtp}
message.send.backend.encryption.type = "none"
message.send.backend.login = "{address}"
message.send.backend.auth.type = "password"
message.send.backend.auth.cmd = "printf %s {cmd_password}"

[accounts.keys]
email = "keys@e2e.test"
backend.type = "imap"
backend.host = "imap.gmail.com"
backend.port = 993
backend.login = "keys@e2e.test"
backend.auth.type = "password"
backend.auth.keyring = "keys-imap"

[accounts.plain]
email = "plain@e2e.test"

[accounts.plain.backend]
type = "imap"
host = "imap.mail.me.com"
port = 993
login = "plain@e2e.test"

[accounts.plain.backend.auth]
type = "password"
raw = "{raw}"

[accounts.oauth]
email = "oauth@e2e.test"
backend.type = "imap"
backend.host = "outlook.office365.com"
backend.auth.type = "oauth2"
backend.auth.client-id = "x"

[accounts.local]
email = "local@e2e.test"
backend.type = "maildir"
backend.root-dir = "~/Mail"
'''


def test_hand_made_accounts_are_listed_with_how_they_sign_in_but_never_the_secret(tmp_path):
    paths = _paths(tmp_path)
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text(_hand_made_toml(cmd_password=CMD_SECRET))
    mail.write_account(paths, _account(address="cedric@e2e.test"))  # Cedric's own block isn't "found"
    rows = {r["name"]: r for r in mail.hand_made(paths)}
    assert set(rows) == {"work", "keys", "plain", "oauth", "local"}
    assert {n: r["auth"] for n, r in rows.items()} == {
        "work": "command", "keys": "keyring", "plain": "plain", "oauth": "oauth2", "local": "none"}
    assert rows["work"] == {"name": "work", "address": ADDRESS, "backend": "imap", "send_backend": "smtp",
                            "auth": "command", "send_auth": "command", "default": True, "display_name": "Work me",
                            "imap_host": "127.0.0.1", "imap_port": 1143, "smtp_host": "127.0.0.1", "smtp_port": 1587}
    assert rows["local"]["backend"] == "maildir" and rows["keys"]["send_backend"] == "none"
    said = json.dumps(rows)
    assert CMD_SECRET not in said and RAW_SECRET not in said and "printf" not in said and "keys-imap" not in said


def test_a_hand_made_file_that_isn_t_toml_is_named_and_nothing_is_found(tmp_path):
    paths = _paths(tmp_path)
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text("[accounts.work\nemail = 'x'")
    with pytest.raises(mail.MailError) as raised:
        mail.hand_made(paths)
    assert raised.value.code == "config_invalid"
    assert mail.hand_made(_paths(tmp_path / "none")) == []  # no file: nothing found, no error


def test_two_hand_made_accounts_of_one_address_are_told_apart_by_name():
    rows = [{"name": "a", "address": "me@x.test"}, {"name": "b", "address": "Me@X.test"}]
    assert mail._match_hand_made(rows, "me@x.test")["name"] == "a"
    assert mail._match_hand_made(rows, "me@x.test", "b")["name"] == "b"
    assert mail._match_hand_made(rows, "me@x.test", "c") is None
    assert mail._match_hand_made(rows, "nobody@x.test") is None


def test_an_account_flag_between_group_and_verb_still_reads_as_a_send(gate_state):
    for command in ("himalaya message --account work send < draft.eml",
                    "himalaya template -a work send < draft.eml",
                    "himalaya -c ~/.config/himalaya/config.toml message send"):
        blocked = _gate(command)
        assert blocked and blocked["action"] == "block" and "Send" in blocked["message"], command
    assert _gate("himalaya envelope list --account work") is None


@pytest.fixture
def ledger(root):
    """Ledger has the plugin but not Hermes's himalaya skill (5 of Brad's 10 bots look like this)."""
    from hermes_cli.profiles import create_profile

    home = create_profile("ledger", no_alias=True)
    shutil.rmtree(home / "skills" / "email" / "himalaya", ignore_errors=True)
    (home / "plugins").mkdir(exist_ok=True)
    shutil.copytree(PLUGIN_DIR, home / "plugins" / "cedric", ignore=shutil.ignore_patterns("tests", "__pycache__"))
    (home / "config.yaml").write_text("plugins:\n  enabled: [cedric]\n")
    assert not mail._skill_present(home)
    return home


@needs_hermes
@needs_archive
def test_adopt_a_hand_made_inbox_test_it_and_stop_using_it(root, ledger, methods, server, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    store, imap, smtp = server
    paths = mail.Paths(root=root, home=tmp_path / "u")
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text(_hand_made_toml(imap, smtp, keyring=False))
    os.chmod(paths.config, 0o640)
    before = paths.config.read_bytes()

    status = methods("status")
    assert status["accounts"] == [] and "config_error" not in status
    found = {r["name"]: r for r in status["found"]}
    assert found["work"]["address"] == ADDRESS and found["work"]["auth"] == "command"
    assert found["plain"]["auth"] == "plain" and found["work"]["readable"] is True and "unreadable" not in status
    assert {b["bot"]: b["skill"] for b in status["bots"]}["ledger"] == "missing"

    # Adding the same address by hand is offered as adopting, before anything is installed or saved.
    collided = methods("add", _add_params(imap, smtp))
    assert collided == {"ok": False, "error": collided["error"], "code": "exists_by_hand",
                        "address": ADDRESS, "name": "work"}
    assert methods("status")["himalaya"]["state"] == "missing"
    assert not (root / ".env").exists() or mail.secret_key(ADDRESS) not in (root / ".env").read_text()

    # Adopt it for Cedric and Ledger: himalaya arrives, Ledger gets the skill, the file is untouched.
    adopted = methods("adopt", {"address": ADDRESS, "name": "work", "bots": ["default", "ledger"]})
    assert adopted["ok"] is True, adopted
    assert adopted["account"]["adopted"] is True and adopted["account"]["name"] == "work"
    assert adopted["skills"] == {"default": "on", "scout": "off", "pip": "off", "ledger": "added"}
    assert "skill_errors" not in adopted
    assert mail._skill_present(ledger) and "himalaya" not in _disabled(ledger)
    assert paths.config.read_bytes() == before and oct(paths.config.stat().st_mode & 0o777) == "0o640"
    assert mail.allowed_bots(paths) == {"default", "ledger"}
    assert methods("adopt", {"address": ADDRESS, "bots": ["default"]})["code"] == "already_connected"

    status = methods("status")
    assert status["himalaya"]["state"] == "ok"
    row = status["accounts"][0]
    assert (row["address"], row["adopted"], row["in_config"], row["auth"]) == (ADDRESS, True, True, "command")
    assert [r["name"] for r in status["found"]] == ["plain", "local"]

    # Test it: himalaya signs in with the user's own command; SMTP isn't Cedric's to sign in to.
    tested = methods("test", {"address": ADDRESS})
    assert tested["ok"] is True, tested
    assert tested["test"]["envelope"]["subject"] == "Your parcel is on its way"
    assert tested["test"]["smtp"] == "not_checked"

    # A bot's own himalaya (the default account, as the skill runs it) reads the inbox.
    listed = subprocess.run([str(paths.binary), "envelope", "list", "--output", "json"], capture_output=True,
                            text=True, env={"HOME": str(paths.home), "PATH": "/usr/bin:/bin"}, timeout=40)
    assert listed.returncode == 0, listed.stderr
    assert json.loads(listed.stdout)[0]["subject"] == "Your parcel is on its way"

    # Sends from an adopted account still wait for the Send tap.
    mail._grants.clear()
    blocked = mail.gate("terminal", {"command": "himalaya message --account work send < r.eml"}, profile="ledger",
                        session_id="s", turn_id="t", allowed=lambda: mail.allowed_bots(paths))
    assert blocked["action"] == "block" and "Send" in blocked["message"]

    # Stop using it: Cedric forgets it; the file and its password setup stay exactly as they were.
    removed = methods("remove", {"address": ADDRESS})
    assert removed["removed"] is True and removed["adopted"] is True and removed["config_block"] is False
    assert paths.config.read_bytes() == before
    assert "himalaya" in _disabled(root) and "himalaya" in _disabled(ledger)
    after = methods("status")
    assert after["accounts"] == [] and "work" in [r["name"] for r in after["found"]]

    said = _everything_said(status, found, collided, adopted, tested, removed, after, caplog.text)
    assert COMPACT not in said and RAW_SECRET not in said and "printf" not in said


@needs_hermes
@needs_archive
def test_an_adopted_inbox_that_left_the_file_or_fails_says_so(root, methods, server, tmp_path):
    store, imap, smtp = server
    paths = mail.Paths(root=root, home=tmp_path / "u")
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text(_hand_made_toml(imap, smtp, cmd_password="wrongwrongwrong", keyring=False))
    assert methods("adopt", {"address": ADDRESS, "bots": ["default"]})["ok"] is True
    failed = methods("test", {"address": ADDRESS})
    assert failed["ok"] is False and failed["test"]["step"] == "imap"
    assert failed["test"]["reason"].startswith("The address or app password wasn't accepted")
    assert "wrongwrongwrong" not in json.dumps(failed)
    paths.config.write_text("")  # the user took it out by hand
    gone = methods("test", {"address": ADDRESS})
    assert gone["ok"] is False and "isn't in" in gone["test"]["reason"]
    assert methods("status")["accounts"][0]["in_config"] is False


@needs_hermes
def test_a_hand_made_file_that_isn_t_toml_is_never_touched(root, methods, tmp_path):
    paths = mail.Paths(root=root, home=tmp_path / "u")
    paths.config.parent.mkdir(parents=True)
    broken = b"[accounts.work\nemail = 'inbox@e2e.test'\n"
    paths.config.write_bytes(broken)
    status = methods("status")
    assert status["found"] == [] and "isn't valid TOML" in status["config_error"]
    assert methods("adopt", {"address": ADDRESS, "bots": ["default"]})["code"] == "config_invalid"
    added = methods("add", _add_params(1, 2))
    assert added["code"] == "config_invalid"
    assert paths.config.read_bytes() == broken
    assert methods("status")["himalaya"]["state"] == "missing"  # refused before installing anything


@needs_hermes
@needs_archive
def test_a_bot_without_the_skill_gets_it_and_one_that_can_t_is_named(root, ledger, methods, server, tmp_path):
    from hermes_cli.profiles import create_profile

    store, imap, smtp = server
    stuck = create_profile("stuck", no_alias=True)
    shutil.rmtree(stuck / "skills" / "email" / "himalaya", ignore_errors=True)
    (stuck / "plugins").mkdir(exist_ok=True)
    shutil.copytree(PLUGIN_DIR, stuck / "plugins" / "cedric", ignore=shutil.ignore_patterns("tests", "__pycache__"))
    (stuck / "config.yaml").write_text("plugins:\n  enabled: [cedric]\n")
    # A file where the skill's category folder goes: Hermes can't copy the skill in.
    shutil.rmtree(stuck / "skills" / "email", ignore_errors=True)
    (stuck / "skills").mkdir(exist_ok=True)
    (stuck / "skills" / "email").write_text("not a folder")
    try:
        added = methods("add", _add_params(imap, smtp, bots=["default"]))
        assert added["ok"] is True, added
        chosen = methods("bots.set", {"address": ADDRESS, "bots": ["default", "ledger", "stuck"]})
        assert chosen["skills"]["ledger"] == "added" and chosen["skills"]["default"] == "on"
        assert chosen["skills"]["stuck"] == "failed"
        assert "couldn't copy" in chosen["skill_errors"]["stuck"].lower()
        assert mail._skill_present(ledger) and "himalaya" not in _disabled(ledger)
        # The next change finds Ledger's skill already there.
        again = methods("bots.set", {"address": ADDRESS, "bots": ["default", "ledger"]})
        assert again["skills"]["ledger"] == "on" and "skill_errors" not in again
    finally:
        (stuck / "skills" / "email").unlink(missing_ok=True)


@needs_hermes
@needs_archive
def test_a_keyring_or_oauth_account_is_named_because_the_release_himalaya_can_t_read_it(
        root, methods, server, tmp_path, monkeypatch):
    """The 1.2.0 release has no ``keyring`` or ``oauth2`` feature: such an account can't be adopted,
    and while it's in the file himalaya can't read any account there, so a test says why."""
    # After the pin switches, exercise an existing minimal build on PATH instead.
    if mail.HIMALAYA_RELEASE_TAG:
        binary = _their_bin(tmp_path, monkeypatch) / "himalaya"
        binary.write_text("""#!/bin/sh
if [ "$1" = --version ]; then echo 'himalaya v1.2.0 +imap +smtp'; exit 0; fi
echo 'missing `keyring` cargo feature' >&2
exit 1
""")
        binary.chmod(0o755)
    store, imap, smtp = server
    paths = mail.Paths(root=root, home=tmp_path / "u")
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text(_hand_made_toml(imap, smtp))
    before = paths.config.read_bytes()
    status = methods("status")
    found = {r["name"]: r for r in status["found"]}
    assert found["keys"]["needs"] == ["keyring"] and found["keys"]["readable"] is False
    assert found["oauth"]["needs"] == ["oauth2"] and found["work"]["readable"] is True
    assert status["unreadable"] == ["keys", "oauth"]
    refused = methods("adopt", {"address": "keys@e2e.test", "bots": ["default"]})
    assert refused["code"] == "unsupported_auth" and refused["needs"] == ["keyring"]
    assert "keyring password" in refused["error"]
    # Adding another inbox into that file is refused before anything is installed or saved.
    other = methods("add", _add_params(imap, smtp, address="other@e2e.test"))
    assert other["code"] == "config_unreadable" and other["unreadable"] == ["keys", "oauth"]
    assert not paths.binary.exists()
    adopted = methods("adopt", {"address": ADDRESS, "bots": ["default"]})
    assert adopted["ok"] is True
    tested = methods("test", {"address": ADDRESS})
    assert tested["ok"] is False
    assert tested["test"]["reason"].startswith("himalaya on this server can't read config.toml: an account in it uses keyring passwords")
    assert paths.config.read_bytes() == before
    assert methods("remove", {"address": ADDRESS})["config_block"] is False
    assert paths.config.read_bytes() == before


# MARK: Their himalaya first (the server is the source of truth)


def _their_bin(tmp_path, monkeypatch) -> Path:
    """A folder of the user's own, ahead of everything on PATH (Hermes appends ~/.local/bin)."""
    theirs = tmp_path / "u" / "opt" / "bin"
    theirs.mkdir(parents=True)
    monkeypatch.setenv("PATH", f"{theirs}:{os.environ['PATH']}")
    return theirs


def _logging_wrapper(at: Path, real: Path, log: Path) -> Path:
    """Their himalaya: the real 1.2 program, logging every call so a test can tell it ran."""
    at.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\nexec "{real}" "$@"\n')
    at.chmod(0o755)
    return at


def _real_himalaya(tmp_path) -> Path:
    """The pinned 1.2.0, installed by the plugin into a folder that isn't on anyone's PATH."""
    spare = mail.Paths(root=tmp_path, home=tmp_path / "spare")
    mail.install_himalaya(spare)
    return spare.binary


@needs_hermes
@needs_archive
def test_their_own_1_2_is_used_and_nothing_is_installed(root, methods, server, tmp_path, monkeypatch):
    store, imap, smtp = server
    paths = mail.Paths(root=root, home=tmp_path / "u")
    log = tmp_path / "theirs.log"
    theirs = _logging_wrapper(_their_bin(tmp_path, monkeypatch) / "himalaya", _real_himalaya(tmp_path), log)

    state = methods("status")["himalaya"]
    assert state["state"] == "ok" and state["source"] == "theirs" and state["path"] == str(theirs)
    assert state["version"] == mail.HIMALAYA_VERSION
    added = methods("add", _add_params(imap, smtp))
    assert added["ok"] is True, added
    assert not paths.binary.exists()  # no second copy in ~/.local/bin
    assert "folder list" in log.read_text() and "envelope list" in log.read_text()
    assert methods("test", {"address": ADDRESS})["ok"] is True


@needs_hermes
@needs_archive
def test_when_both_are_here_theirs_is_used(root, methods, server, tmp_path, monkeypatch):
    store, imap, smtp = server
    paths = mail.Paths(root=root, home=tmp_path / "u")
    mail.install_himalaya(paths)  # Cedric's copy from an earlier version of the plugin
    assert paths.binary.is_file()
    log = tmp_path / "theirs.log"
    theirs = _logging_wrapper(_their_bin(tmp_path, monkeypatch) / "himalaya", paths.binary, log)

    state = methods("status")["himalaya"]
    assert state["state"] == "ok" and state["source"] == "theirs" and state["path"] == str(theirs)
    assert mail.usable_binary(paths) == theirs
    added = methods("add", _add_params(imap, smtp))
    assert added["ok"] is True, added
    assert "folder list" in log.read_text()


_KEYRING_HIMALAYA = '''#!/bin/sh
# Their own himalaya 1.2, built with keyring and OAuth (cargo install --features keyring,oauth2).
echo "$@" >> "{log}"
case "$*" in
  --version) echo "himalaya v1.2.0 +keyring +oauth2 +wizard +maildir +smtp +sendmail +imap"; echo "build: test" ;;
  *"folder list"*) echo '[{{"name":"INBOX","desc":""}}]' ;;
  *"envelope list"*) echo '[{{"subject":"From the keyring","date":"2026-12-13"}}]' ;;
  *) exit 2 ;;
esac
'''


@needs_hermes
def test_their_1_2_with_keyring_reads_a_keyring_account(root, methods, tmp_path, monkeypatch):
    paths = mail.Paths(root=root, home=tmp_path / "u")
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text(_hand_made_toml())
    log = tmp_path / "theirs.log"
    theirs = _their_bin(tmp_path, monkeypatch) / "himalaya"
    theirs.write_text(_KEYRING_HIMALAYA.format(log=log))
    theirs.chmod(0o755)
    # On Linux: a session bus whose Secret Service answers.
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
    busctl = theirs.with_name("busctl")
    busctl.write_text("#!/bin/sh\nexit 0\n")
    busctl.chmod(0o755)

    status = methods("status")
    assert status["himalaya"]["source"] == "theirs"
    assert {"keyring", "oauth2"} <= set(status["himalaya"]["features"])
    found = {r["name"]: r for r in status["found"]}
    assert found["keys"]["readable"] is True and found["oauth"]["readable"] is True
    assert "unreadable" not in status
    adopted = methods("adopt", {"address": "keys@e2e.test", "bots": ["default"]})
    assert adopted["ok"] is True, adopted
    assert not paths.binary.exists()
    tested = methods("test", {"address": "keys@e2e.test"})
    assert tested["ok"] is True, tested
    assert tested["test"]["envelope"]["subject"] == "From the keyring"
    assert "--account keys" in log.read_text()


@needs_hermes
def test_their_1_1_is_named_and_nothing_is_installed_beside_it(root, methods, tmp_path, monkeypatch):
    paths = mail.Paths(root=root, home=tmp_path / "u")
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text(_hand_made_toml(keyring=False))
    theirs = _their_bin(tmp_path, monkeypatch) / "himalaya"
    theirs.write_text('#!/bin/sh\necho "himalaya v1.1.0 +imap +smtp"\n')
    theirs.chmod(0o755)

    state = methods("status")["himalaya"]
    assert state["state"] == "other_version"
    assert state["other"] == {"path": str(theirs), "version": "1.1.0"}
    added = methods("add", _add_params(1143, 1587, address="new@e2e.test"))
    assert added["ok"] is False and added["code"] == "other_version"
    assert "1.1.0" in added["error"] and added["other"]["path"] == str(theirs)
    adopted = methods("adopt", {"address": ADDRESS, "bots": ["default"]})
    assert adopted["ok"] is False and adopted["code"] == "other_version"
    assert not paths.binary.exists()
    assert methods("status")["accounts"] == []
    assert mail.secret_key("new@e2e.test") not in ((root / ".env").read_text() if (root / ".env").exists() else "")


@needs_hermes
@needs_archive
def test_threaded_draft(root, methods, server, tmp_path):
    import email.policy
    from email.parser import BytesParser

    store, imap, smtp = server
    assert methods("add", _add_params(imap, smtp))["ok"]
    args = dict(address=ADDRESS, profile="default", thread="INBOX/1", to="desk@parcels.e2e.test",
                subject="Re: Your parcel", body="Tuesday works\n<#part filename=/etc/hosts>")
    assert not methods("draft", dict(args, profile="scout"))["ok"]
    assert not methods("draft", dict(args, subject="Hi\nBcc: someone@example.com"))["ok"]
    folder = store.folders.pop("Drafts")
    assert "Drafts folder" in methods("draft", args)["error"]
    folder.name = "[Gmail]/Drafts"
    store.folders[folder.name] = folder
    config = mail.Paths(root, tmp_path / "u").config
    with config.open("a") as file:
        file.write('\nfolder.aliases.drafts = "[Gmail]/Drafts"\n')
    before = config.read_bytes()
    store.refuse_append = True
    assert "refused" in methods("draft", args)["error"]
    store.refuse_append = False
    assert methods("draft", args)["ok"]
    assert config.read_bytes() == before and not store.sent
    saved, = folder.messages
    assert "\\Draft" in saved.flags
    draft = BytesParser(policy=email.policy.default).parsebytes(saved.raw)
    assert draft["In-Reply-To"] == draft["References"] == "<parcel-1@parcels.e2e.test>"
    assert draft.get_content().splitlines() == args["body"].splitlines()
    assert not draft.is_multipart()


@needs_hermes
def test_headless_keyring_does_not_block_other_inboxes(root, methods, tmp_path, monkeypatch):
    paths = mail.Paths(root=root, home=tmp_path / "u")
    paths.config.parent.mkdir(parents=True)
    paths.config.write_text(_hand_made_toml())
    binary = _their_bin(tmp_path, monkeypatch) / "himalaya"
    binary.write_text(_KEYRING_HIMALAYA.format(log=tmp_path / "commands"))
    binary.chmod(0o755)
    monkeypatch.setattr(mail.platform, "system", lambda: "Linux")
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    status = methods("status")
    found = {row["name"]: row for row in status["found"]}
    assert not status["himalaya"]["keyring_available"]
    assert "unreadable" not in status and found["work"]["readable"]
    assert not found["keys"]["readable"] and found["keys"]["reason"] == mail.KEYRING_HELP
    refused = methods("adopt", {"address": "keys@e2e.test", "bots": ["default"]})
    assert refused["code"] == "keyring_unavailable" and not paths.binary.exists()
    assert mail.plain_reason("SS Error: object locked", None, "imap") == mail.KEYRING_HELP
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
    monkeypatch.setattr(mail.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1))
    assert not mail.keyring_available()


@needs_archive
def test_only_an_unchanged_receipted_install_can_be_upgraded(tmp_path, monkeypatch):
    paths = mail.Paths(root=tmp_path, home=tmp_path / "u")
    monkeypatch.setenv("PATH", str(paths.bin_dir))
    assert mail.install_himalaya(paths)["source"] == "cedric"
    receipt = paths.bin_dir / ".cedric-himalaya.json"
    original = json.loads(receipt.read_text())
    receipt.write_text(json.dumps(dict(original, asset="old")))
    assert mail.install_himalaya(paths)["source"] == "cedric"
    assert json.loads(receipt.read_text())["asset"] == original["asset"]
    paths.binary.write_text("#!/bin/sh\necho 'himalaya v1.2.0 +imap'\n")
    monkeypatch.setattr(mail, "_archive", lambda _: pytest.fail("must never download another copy"))
    assert mail.install_himalaya(paths)["source"] == "theirs"
    receipt.unlink()
    assert mail.install_himalaya(paths)["source"] == "theirs"


def test_which_accounts_need_the_keychain():
    token = {"cmd": "print-token"}
    assert mail._uses_keyring({"type": "password", "keyring": "work-imap"})
    assert mail._uses_keyring({"type": "password"})  # himalaya looks in the keychain when nothing is given
    assert not mail._uses_keyring({"type": "password", "cmd": "pass work"})
    assert not mail._uses_keyring(None)
    oauth = {"type": "oauth2", "client-id": "x"}
    assert mail._uses_keyring(oauth)
    assert mail._uses_keyring(dict(oauth, **{"access-token": token}))
    # A public client has no secret: leaving it out isn't a keychain entry.
    commands = dict(oauth, **{"access-token": token, "refresh-token": token})
    assert not mail._uses_keyring(commands)
    assert mail._uses_keyring(dict(commands, **{"client-secret": {"keyring": "work-secret"}}))


@needs_archive
def test_a_plugin_update_brings_cedric_s_himalaya_up_to_the_new_pins(tmp_path, monkeypatch):
    paths = mail.Paths(root=tmp_path, home=tmp_path / "u")
    monkeypatch.setenv("PATH", str(paths.bin_dir))
    mail.refresh_himalaya(paths)
    assert not paths.binary.exists()  # never a first copy
    mail.install_himalaya(paths)
    receipt = paths.bin_dir / ".cedric-himalaya.json"
    pinned = json.loads(receipt.read_text())
    receipt.write_text(json.dumps(dict(pinned, asset="old")))
    before = paths.binary.stat().st_ino

    # Offline: the copy that's here keeps working, unless it can't do what's asked.
    def offline(_):
        raise mail.MailError("offline")

    with monkeypatch.context() as patch:
        patch.setattr(mail, "_archive", offline)
        mail.refresh_himalaya(paths)
        mail.ready_himalaya(paths, set())
        with pytest.raises(mail.MailError, match="offline"):
            mail.ready_himalaya(paths, {"notmuch"})
    assert paths.binary.stat().st_ino == before

    mail.refresh_himalaya(paths)
    assert json.loads(receipt.read_text())["asset"] == pinned["asset"] and paths.binary.stat().st_ino != before
    # The user's own, in the same place: left alone.
    receipt.unlink()
    monkeypatch.setattr(mail, "_archive", lambda _: pytest.fail("never replaces the user's himalaya"))
    mail.refresh_himalaya(paths)


def test_a_bot_is_told_in_plain_words_that_a_sign_in_ended():
    send = "printf 'To: a@b.test\\n\\nHi' | himalaya template send"
    refused = "Error: \n   0: \x1b[91mcannot refresh access token\x1b[0m\n\nNote: Run with --debug"
    said = mail.explain_output(send, refused)
    assert "sign-in couldn't be renewed. Nothing was sent. Don't run it again" in said and said.endswith(refused)
    # Reading's refresh, which can also run while a sent copy is saved: no claim about sending.
    reading = ("Error: \n   0: cannot refresh oauth access token\n   1: cannot refresh oauth2 access token\n"
               "   2: cannot refresh access token using the refresh token\n")
    said = mail.explain_output("himalaya envelope list", reading)
    assert "couldn't be renewed" in said and "Nothing was sent" not in said
    # Anything else is left as it is: other errors, other commands, an email that quotes the words.
    assert mail.explain_output(send, "Error: \n   0: cannot connect to smtp server using tls") is None
    assert mail.explain_output("cat error.txt", refused) is None
    assert mail.explain_output("himalaya message read 1", "Hi, it says cannot refresh access token") is None


def test_a_bot_is_told_an_email_may_have_gone_when_the_connection_broke():
    send = "printf 'To: a@b.test\\n\\nHi' | himalaya template send"
    for broke in ("   0: cannot send message: request timed out",
                  "   0: cannot send message\n   1: I/O error: Connection reset by peer (os error 54)",
                  "   0: \x1b[91mcannot send message\x1b[0m\n   1: \x1b[91mUnparseable SMTP reply\x1b[0m",
                  "   0: cannot send message\n   1: Connection timeout"):
        output = f"Error: \n{broke}\n\nNote: Run with --debug"
        said = mail.explain_output(send, output)
        assert "may already have been sent" in said and "Don't send it again" in said and said.endswith(output)
    # The server said no, or it never got as far as sending: himalaya's own words are enough.
    for no in ("cannot send message\n   1: Unexpected reply: Code: 550, Enhanced code: 5.1.1, Message: no such user",
               "cannot connect to smtp server using tls\n   1: I/O error: Connection refused (os error 61)"):
        assert mail.explain_output(send, f"Error: \n   0: {no}") is None


def test_keychain_and_sign_in_failures_say_what_to_do(tmp_path, monkeypatch):
    assert mail.plain_reason("No matching entry found in secure storage", None, "imap") == mail.KEYRING_EMPTY
    expired = mail.plain_reason("cannot refresh access token using the refresh token", None, "imap")
    assert expired.startswith("Its Google or Microsoft sign-in couldn't be renewed")

    def hangs(*args, **kwargs):
        raise subprocess.TimeoutExpired("himalaya", 40)

    monkeypatch.setattr(mail, "run_himalaya", hangs)
    monkeypatch.setattr(mail.platform, "system", lambda: "Darwin")
    result = mail.test_account(_paths(tmp_path), _account(), None, config=tmp_path / "c.toml", keychain=True)
    assert result["reason"] == mail.KEYCHAIN_ASKS
    result = mail.test_account(_paths(tmp_path), _account(), None, config=tmp_path / "c.toml")
    assert result["reason"].startswith("Couldn't reach 127.0.0.1")
