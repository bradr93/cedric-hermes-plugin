"""Usage windows as numbers inside real Hermes (#64): ``plugin.cedric.usage.windows`` reads the
snapshots Hermes's own ``fetch_account_usage`` builds, with the asked bot's logins.

The provider HTTP calls are replaced with fakes at Hermes's fetcher table, so everything from
``fetch_account_usage`` on (read_only routing, error capture, the picker cache) is Hermes's code.
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from conftest import hermes_available

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")

RESET = datetime(2026, 12, 11, 16, 0, tzinfo=UTC)


@pytest.fixture
def hermes(hermes_home, monkeypatch):
    from agent import account_usage as au
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins, get_plugin_manager
    from hermes_constants import get_hermes_home

    scout = hermes_home / "profiles" / "scout"
    scout.mkdir(parents=True)
    (scout / "config.yaml").write_text("model: x\n")
    seen: list[tuple[str, str]] = []

    def claude(base_url=None, api_key=None):
        seen.append(("anthropic", str(get_hermes_home())))
        if get_hermes_home() != scout:
            return None  # only Scout is signed in to Claude
        return au._snapshot("anthropic", "oauth_usage_api", [
            au.AccountUsageWindow(label="Current week", used_percent=45, reset_at=RESET),
            au.AccountUsageWindow(label="Opus week", used_percent=81.4, reset_at=RESET, scope="model"),
            au.AccountUsageWindow(label="Sonnet week", used_percent=None),
        ], [], plan="Max")

    def codex(base_url=None, api_key=None):
        seen.append(("openai-codex", str(get_hermes_home())))
        raise au.UsageCredentialUnavailable()

    monkeypatch.setitem(au._USAGE_FETCHERS, "anthropic", claude)
    monkeypatch.setitem(au._READ_ONLY_USAGE_FETCHERS, "openai-codex", codex)
    _reset_plugin_managers_for_tests()
    discover_plugins(force=True)

    class H:
        home = hermes_home
        calls = seen

        @staticmethod
        def rpc(params=None):
            return get_plugin_manager()._plugin_rpc_methods["plugin.cedric.usage.windows"](params or {}, session_id=None)

    yield H
    _reset_plugin_managers_for_tests()


def test_windows_come_back_as_numbers_for_the_asked_bot(hermes):
    result = hermes.rpc({"profile": "scout", "providers": ["anthropic"]})
    [claude] = result["providers"]
    assert claude["provider"] == "anthropic" and claude["plan"] == "Max"
    assert claude["unavailable_reason"] is None
    assert claude["fetched_at"].endswith("Z")
    assert claude["windows"] == [
        {"label": "Current week", "used_percent": 45.0, "reset_at": "2026-12-11T16:00:00Z", "scope": "account",
         "unavailable_reason": None},
        {"label": "Opus week", "used_percent": 81.4, "reset_at": "2026-12-11T16:00:00Z", "scope": "model",
         "unavailable_reason": None},
        {"label": "Sonnet week", "used_percent": None, "reset_at": None, "scope": "account",
         "unavailable_reason": "Hermes couldn't measure this window"},
    ]
    assert ("anthropic", str(hermes.home / "profiles" / "scout")) in hermes.calls


def test_a_bot_without_the_login_gets_nothing_for_it(hermes):
    assert hermes.rpc({"providers": ["anthropic"]}) == {"providers": []}


def test_a_failed_read_says_why_without_secrets(hermes):
    result = hermes.rpc({"profile": "scout"})
    by = {p["provider"]: p for p in result["providers"]}
    assert set(by) == {"openai-codex", "anthropic"}
    assert by["openai-codex"]["windows"] == []
    assert by["openai-codex"]["read_failed"] is True
    assert "read_failed" not in by["anthropic"]
    assert by["openai-codex"]["unavailable_reason"] == "Couldn't read usage (every configured credential is cooling down or disabled)"


def test_bad_params_are_refused(hermes):
    with pytest.raises(ValueError):
        hermes.rpc({"profile": "../etc"})
    with pytest.raises(ValueError):
        hermes.rpc({"providers": "anthropic"})


def test_status_lists_the_feature(hermes):
    from hermes_cli.plugins import get_plugin_manager

    status = get_plugin_manager()._plugin_rpc_methods["plugin.cedric.status"]({}, session_id=None)
    assert "usage" in status["features"]
