"""#405. Real plugin registration and dispatch, with synthetic phone snapshots only."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import hermes_available, plugin_module

apple = plugin_module("apple_reminders")
LISTS = [{"list_id": "a", "title": "Home"}, {"list_id": "b", "title": "Work"}]
ITEM = {"list_id": "a", "item_id": "milk", "title": "Milk", "editable": True, "due_at": 123.5}
PHONE = "bb64d067-d8b3-4e58-9d2b-dcbe59c093c1"
SNAP = {"phone_id": PHONE, "lists": LISTS, "items": [ITEM]}
EMPTY = {"phone_id": PHONE, "lists": [], "items": []}
COMPLETE = {"action": "complete", "title": "Milk"}


@pytest.mark.skipif(not hermes_available(), reason="needs Tools/plugin-tests.sh")
def test_real_hermes_reconnect(hermes_home, monkeypatch):
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins, get_plugin_manager
    from hermes_cli.lifecycle import invoke_hook
    from tools.registry import registry, check_fn_cache_epoch
    import tui_gateway.server as server

    events = []
    monkeypatch.setattr(server, "_broadcast_global_event", lambda name, payload: events.append((name, payload)))

    def restart():
        _reset_plugin_managers_for_tests()
        discover_plugins(force=True)
        return get_plugin_manager()._plugin_rpc_methods

    def tool(**args):
        return json.loads(registry.dispatch("apple_reminders", args, session_id="chat"))

    def notes(chat):
        return str(invoke_hook("pre_llm_call", session_id=chat, user_message="next", conversation_history=[]))

    sync, ack = "plugin.cedric.reminders.sync", "plugin.cedric.reminders.ack_action"
    receipts = "plugin.cedric.reminders.receipts"
    changed = ("plugin.cedric.reminders.receipts_changed", {})
    try:
        methods = restart()
        assert methods[receipts]({}) == {"actions": []}
        assert "apple-reminder-lists" in methods["plugin.cedric.status"]({})["features"]
        assert not registry.get_definitions({"apple_reminders"})
        epoch = check_fn_cache_epoch()
        assert methods[sync](SNAP, session_id=None) == {"actions": []}
        assert check_fn_cache_epoch() > epoch
        assert registry.get_definitions({"apple_reminders"})
        item = tool(action="list")["items"][0]
        assert item["title"] == "Milk" and item["due_at"] == 123.5
        result = tool(action="complete", item_id=item["item_id"])
        assert result["status"] == "waiting_for_phone"
        assert tool(**COMPLETE)["status"] == "waiting_for_phone"
        assert tool(action="list")["items"] == []
        assert events.count(("plugin.cedric.reminders.action_queued", {})) == 1
        methods = restart()
        action, = methods[sync](SNAP)["actions"]
        key = result["action_id"]
        assert action == dict(action_id=key, session_id="chat", profile="default", status="pending",
                              created_at=action["created_at"], item_id="milk", title="Milk",
                              list_id="a", list_title="Home")
        summary = {k: action[k] for k in ("action_id", "list_title", "profile", "session_id", "status", "created_at")}
        assert methods[receipts]({}) == {"actions": [summary]}
        assert key not in notes("chat")
        assert changed not in events
        for _ in range(2):
            assert methods[ack]({"phone_id": PHONE, "action_id": key, "status": "done"})["status"] == "done"
        assert "error" in methods[ack]({"phone_id": PHONE, "action_id": key, "status": "failed"})
        assert methods[receipts]({}) == {"actions": [dict(summary, status="done")]}
        assert events.count(changed) == 1
        assert key not in notes("other")
        assert f"{key} done" in notes("chat")
        assert key not in notes("chat")
        assert "error" in tool(**COMPLETE)
        assert methods[sync]({"phone_id": PHONE, "lists": LISTS, "items": []})["actions"] == [dict(action, status="done")]
        epoch = check_fn_cache_epoch()
        assert methods[sync](EMPTY) == {"actions": []}
        assert methods[sync](EMPTY) == {"actions": []}
        assert methods[receipts]({}) == {"actions": []}
        assert events.count(changed) == 2
        assert check_fn_cache_epoch() > epoch
        assert not registry.get_definitions({"apple_reminders"})
        assert "error" in tool(action="list")
        assert methods[ack]({"phone_id": PHONE, "action_id": key, "status": "done"})["obsolete"] is True
    finally:
        _reset_plugin_managers_for_tests()


def test_ambiguous_stale_and_read_only(tmp_path):
    store = apple.Store(tmp_path)
    store.sync(dict(SNAP, items=[ITEM, dict(ITEM, item_id="two", list_id="b", editable=False)]))
    with pytest.raises(apple.Refused, match="Several"):
        store.tool(COMPLETE, "s")
    with pytest.raises(apple.Refused, match="read-only"):
        store.tool(dict(COMPLETE, list="work"), "s")
    handle = store.tool({"action": "list", "list": "Home"}, "s")["items"][0]["item_id"]
    store.sync(dict(SNAP, items=[dict(ITEM, title="Tea")]))
    for args in ({"action": "complete", "item_id": handle}, COMPLETE, {"action": "delete"},
                 {"action": "complete"}, dict(COMPLETE, title="Tea", list="Work")):
        with pytest.raises(apple.Refused):
            store.tool(args, "s")
    assert store.sync(SNAP)["actions"] == []


@pytest.mark.parametrize("items", [[], [dict(ITEM, list_id="b")], [dict(ITEM, title="Tea")],
                                    [dict(ITEM, editable=False)]])
def test_pending_invalidated(tmp_path, items, monkeypatch):
    events = []
    monkeypatch.setattr(apple, "_broadcast", events.append)
    store = apple.Store(tmp_path)
    store.sync(SNAP)
    key = store.tool(COMPLETE, "s")["action_id"]
    assert store.sync(dict(SNAP, items=items))["actions"][0]["status"] == "failed"
    with pytest.raises(apple.Refused):
        store.ack({"phone_id": PHONE, "action_id": key, "status": "done"})
    assert "failed" in store.note("s")["context"]
    store.sync(dict(SNAP, items=items))
    store.sync(dict(SNAP, lists=LISTS[:1], items=[]))
    store.sync(dict(SNAP, lists=LISTS[:1], items=[]))
    assert events == ["action_queued", "receipts_changed", "receipts_changed"]


def test_concurrent_profiles_and_revocation(tmp_path):
    store = apple.Store(tmp_path)
    bot = apple.Store(tmp_path / "profiles" / "pip")
    store.sync(SNAP)
    assert store.path.stat().st_mode & 0o777 == 0o600
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: bot.tool(COMPLETE, "s"), range(8)))
    assert sum("action_id" in r for r in results) == 1
    action, = store.sync(SNAP)["actions"]
    assert action["profile"] == "pip"
    store.ack({"phone_id": PHONE, "action_id": action["action_id"], "status": "failed"})
    assert store.note("s") is None
    assert bot.note("s")
    bot.tool(COMPLETE, "s")
    assert store.sync({"phone_id": PHONE, "lists": LISTS[1:], "items": []}) == {"actions": []}
    assert not bot.tool({"action": "list"}, "s")["items"]
    assert store.sync(SNAP)["actions"] == []


@pytest.mark.parametrize("params", [{}, {"lists": []}, dict(SNAP, lists=[]), dict(SNAP, items=[ITEM, ITEM]),
                                     dict(SNAP, items=[dict(ITEM, editable="true")])])
def test_invalid_sync_is_atomic(tmp_path, params):
    store = apple.Store(tmp_path)
    store.sync(SNAP)
    with pytest.raises(apple.Refused):
        store.sync(params)
    assert store.tool({"action": "list"}, "s")["items"][0]["title"] == "Milk"


def test_phone_isolation_with_identical_eventkit_ids(tmp_path):
    store = apple.Store(tmp_path)
    other = dict(SNAP, phone_id="another-phone")
    store.sync(SNAP)
    first = store.tool({"action": "list"}, "s")["items"][0]["item_id"]
    store.sync(other)
    union = store.tool({"action": "list"}, "s")
    assert len(union["items"]) == 2 and "phone_id" not in json.dumps(union)
    with pytest.raises(apple.Refused, match="Several"):
        store.tool(dict(COMPLETE, list="Home"), "s")
    key = store.tool(dict(COMPLETE, item_id=first), "s")["action_id"]
    assert store.sync(other)["actions"] == []
    second, = store.tool({"action": "list"}, "s")["items"]
    assert second["item_id"] != first
    with pytest.raises(apple.Obsolete):
        store.ack({"phone_id": other["phone_id"], "action_id": key, "status": "done"})
    assert store.sync(SNAP)["actions"][0]["status"] == "pending"
    second_key = store.tool(dict(COMPLETE, item_id=second["item_id"]), "s")["action_id"]
    assert [r["action_id"] for r in store.receipts({})["actions"]] == [key, second_key]
    store.ack({"phone_id": PHONE, "action_id": key, "status": "done"})
    assert store.sync(EMPTY)["actions"] == []
    assert store.available()
    assert [r["action_id"] for r in store.receipts({})["actions"]] == [second_key]
    assert store.sync(other)["actions"][0]["status"] == "pending"
    store.ack({"phone_id": other["phone_id"], "action_id": second_key, "status": "failed"})
    assert store.tool({"action": "list"}, "s")["items"] == [second]


def test_missing_phone_cannot_revoke_or_ack(tmp_path):
    store = apple.Store(tmp_path)
    store.sync(SNAP)
    key = store.tool(COMPLETE, "s")["action_id"]
    with pytest.raises(apple.Refused, match="phone_id"):
        store.sync({"lists": [], "items": []})
    with pytest.raises(apple.Refused, match="phone_id"):
        store.ack({"action_id": key, "status": "done"})
    assert store.sync(SNAP)["actions"][0]["status"] == "pending"


def test_duplicate_in_another_chat_or_profile(tmp_path):
    store = apple.Store(tmp_path)
    store.sync(SNAP)
    store.tool(COMPLETE, "s")
    with pytest.raises(apple.Refused, match="Another chat"):
        store.tool(COMPLETE, "other")
    with pytest.raises(apple.Refused, match="Another chat"):
        apple.Store(tmp_path / "profiles" / "pip").tool(COMPLETE, "s")
    assert len(store.receipts({})["actions"]) == 1


@pytest.mark.parametrize("first_access", ["receipts", "ack", "note"])
def test_offline_expiry(tmp_path, monkeypatch, first_access):
    events = []
    monkeypatch.setattr(apple, "_broadcast", events.append)
    now = 1700000000.125
    monkeypatch.setattr(apple.time, "time", lambda: now)
    store = apple.Store(tmp_path)
    store.sync(SNAP)
    key = store.tool(COMPLETE, "s")["action_id"]
    ack = {"phone_id": PHONE, "action_id": key, "status": "done"}
    assert store.receipts({})["actions"][0]["created_at"] == now
    now += 86399.875
    assert store.receipts({})["actions"][0]["status"] == "pending"
    now += 0.125
    if first_access == "ack":
        with pytest.raises(apple.Obsolete):
            store.ack(ack)
    elif first_access == "note":
        assert f"{key} failed" in store.note("s")["context"]
    assert store.receipts({})["actions"][0]["status"] == "failed"
    assert store.sync(SNAP)["actions"][0]["status"] == "failed"
    with pytest.raises(apple.Obsolete):
        store.ack(ack)
    if first_access != "note":
        assert f"{key} failed" in store.note("s")["context"]
    assert store.note("s") is None
    assert events == ["action_queued", "receipts_changed"]
    now += 7 * 86400 + 1
    assert store.receipts({}) == {"actions": []}


@pytest.mark.parametrize("lost,reason", [(True, "access"), (False, "unshared")])
def test_revoke_pending_scrubs_content_but_reports_failure(tmp_path, lost, reason):
    store = apple.Store(tmp_path)
    store.sync(SNAP)
    key = store.tool(COMPLETE, "s")["action_id"]
    for _ in range(2):
        assert store.sync(dict(EMPTY, access_lost=lost)) == {"actions": []}
        receipt, = store.receipts({})["actions"]
        assert receipt == dict(action_id=key, session_id="s", profile="default", list_title="",
                               status="failed", created_at=receipt["created_at"], reason=reason)
    with store.transaction() as db:
        row, = db.execute("SELECT phone_id, list_id, item_id, title FROM actions")
        assert tuple(row) == ("", None, None, None)
    assert not store.available()
    assert f"{key} failed" in store.note("s")["context"]
    assert store.note("s") is None
    with pytest.raises(apple.Obsolete):
        store.ack(dict(phone_id=PHONE, action_id=key, status="done"))


def test_failed_write_never_becomes_an_expiry(tmp_path, monkeypatch):
    store = apple.Store(tmp_path)
    store.sync(SNAP)
    key = store.tool(COMPLETE, "s")["action_id"]
    store.ack(dict(phone_id=PHONE, action_id=key, status="failed"))
    later = apple.time.time() + 90000
    monkeypatch.setattr(apple.time, "time", lambda: later)
    assert store.receipts({})["actions"][0]["reason"] == "write"
