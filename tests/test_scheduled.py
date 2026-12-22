"""Send later (#401): the queue, the sender's timing and the races, with no Hermes.

Delivery through a real gateway is covered by ``test_scheduled_hermes.py`` (control-socket
contract) and the app's E2E flow (``SendLaterE2ETests``) on both pinned versions."""
from __future__ import annotations

import threading
import time

import pytest

from conftest import plugin_module

scheduled = plugin_module("scheduled")

NOW = 1_800_000_000.0
SID = "local-abc"


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def store(tmp_path):
    return scheduled.ScheduledStore(scheduled.queue_path(tmp_path / "home"))


def make(store, *, at=NOW + 3600, text="Is the Eufy parcel out for delivery yet?", now=NOW, chat=""):
    return store.create(session_id=SID, text=text, send_at=at, profile="scout", chat_id=chat, now=now)


# MARK: Creating


def test_a_new_row_waits_with_an_id_hermes_keeps_on_the_message(store):
    item = make(store)
    assert item["status"] == "pending"
    assert item["submission_id"] == "cedric-sched-" + item["id"]
    assert item["chat_id"] == SID  # no chat id: the session is the chat


def test_a_time_in_the_past_is_refused(store):
    with pytest.raises(scheduled.ScheduleError) as e:
        make(store, at=NOW - 600)
    assert e.value.code == "in_the_past"


def test_a_phone_clock_a_minute_ahead_still_counts_as_now(store):
    """The phone said 09:00 for a time the server thinks just passed: it goes at once."""
    item = make(store, at=NOW - 60)
    assert item["send_at"] == NOW


def test_empty_text_and_far_future_are_refused(store):
    for kwargs, code in (({"text": "   "}, "invalid"), ({"at": NOW + 400 * 86400}, "too_far")):
        with pytest.raises(scheduled.ScheduleError) as e:
            make(store, **kwargs)
        assert e.value.code == code


def test_the_list_finds_rows_by_the_chat_even_after_its_tip_moved(store):
    item = make(store, chat="local-root")
    assert [i["id"] for i in store.list(chat="local-root", now=NOW)] == [item["id"]]
    assert [i["id"] for i in store.list(chat=SID, now=NOW)] == [item["id"]]
    assert store.list(chat="local-other", now=NOW) == []


def test_the_list_is_soonest_first_and_keeps_sent_rows_a_week(store):
    late = make(store, at=NOW + 7200)
    soon = make(store, at=NOW + 600)
    assert [i["id"] for i in store.list(chat=SID, now=NOW)] == [soon["id"], late["id"]]
    store.claim(soon["id"], now=NOW + 600)
    store.mark_sent(soon["id"], now=NOW + 600)
    assert soon["id"] in [i["id"] for i in store.list(chat=SID, now=NOW + 86400)]
    assert soon["id"] not in [i["id"] for i in store.list(chat=SID, now=NOW + 8 * 86400)]


# MARK: Edit, cancel, Send now


def test_edit_changes_words_and_time_and_a_failed_row_waits_again(store):
    item = make(store)
    store.claim(item["id"], now=NOW)
    store.mark_failed(item["id"], "server_offline", now=NOW)
    edited = store.update(item["id"], text="New words", send_at=NOW + 7200, now=NOW)
    assert (edited["text"], edited["send_at"], edited["status"], edited["error_code"]) == (
        "New words", NOW + 7200, "pending", None)


def test_cancel_drops_a_waiting_row(store):
    item = make(store)
    cancelled, after = store.cancel(item["id"], now=NOW)
    assert cancelled and after["status"] == "cancelled"
    assert store.list(chat=SID, now=NOW) == []
    assert store.due(NOW + 7200) == []


def test_cancel_after_the_sender_claimed_it_answers_with_the_sent_row(store):
    """Cancel racing with send: the sender won, so the app shows it as sent."""
    item = make(store, at=NOW)
    assert store.claim(item["id"], now=NOW) is not None
    cancelled, after = store.cancel(item["id"], now=NOW)
    assert not cancelled and after["status"] == "sending"
    store.mark_sent(item["id"], now=NOW)
    with pytest.raises(scheduled.ScheduleError) as e:
        store.update(item["id"], text="too late", now=NOW)
    assert e.value.code == "already_sent" and e.value.item["status"] == "sent"


def test_a_cancelled_row_is_never_claimed(store):
    item = make(store, at=NOW)
    store.cancel(item["id"], now=NOW)
    assert store.claim(item["id"], now=NOW) is None


def test_only_one_of_many_claimers_gets_a_row(store):
    item = make(store, at=NOW)
    wins = []
    start = threading.Barrier(8)

    def claimer():
        start.wait()
        if store.claim(item["id"], now=NOW):
            wins.append(1)

    threads = [threading.Thread(target=claimer) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(wins) == 1


# MARK: The sender


def sender(tmp_path, clock, outcome=None):
    sent = []

    def fake_deliver(item, *, home, root):
        if outcome is not None:
            raise outcome
        sent.append((item["id"], home))
        return {}

    notes = []
    return scheduled.Scheduler(tmp_path, clock=clock, deliver_fn=fake_deliver,
                               notify=lambda home, item: notes.append(item["status"])), sent, notes


def root_and_bot(tmp_path):
    root = scheduled.ScheduledStore(scheduled.queue_path(tmp_path))
    bot = scheduled.ScheduledStore(scheduled.queue_path(tmp_path / "profiles" / "scout"))
    return root, bot


def test_the_sender_sends_every_bots_due_rows_once(tmp_path):
    clock = Clock()
    root, bot = root_and_bot(tmp_path)
    a = make(root, at=NOW + 60)
    b = make(bot, at=NOW + 60)
    later = make(bot, at=NOW + 3600)
    s, sent, notes = sender(tmp_path, clock)
    assert s.tick() == NOW + 60 and sent == []
    clock.now = NOW + 61
    assert s.tick() == NOW + 3600
    assert sorted(i for i, _ in sent) == sorted([a["id"], b["id"]])
    assert dict(sent)[b["id"]] == tmp_path / "profiles" / "scout"
    assert notes == ["sent", "sent"]
    s.tick()
    assert len(sent) == 2  # never twice
    assert bot.get(later["id"])["status"] == "pending"


def test_hermes_down_through_the_time_fails_it_as_offline(tmp_path):
    """SL6: the gateway came back 3 hours late. The row doesn't go: the app offers Try again."""
    clock = Clock()
    root, _ = root_and_bot(tmp_path)
    item = make(root, at=NOW + 60)
    clock.now = NOW + 60 + 3 * 3600
    s, sent, _ = sender(tmp_path, clock)
    s.tick()
    after = root.get(item["id"])
    assert sent == [] and after["status"] == "failed"
    assert (after["error_code"], after["error_text"]) == ("server_offline", "Hermes was offline")


def test_a_short_restart_still_sends(tmp_path):
    clock = Clock()
    root, _ = root_and_bot(tmp_path)
    item = make(root, at=NOW + 60)
    clock.now = NOW + 60 + scheduled.GRACE_S - 30
    s, sent, _ = sender(tmp_path, clock)
    s.tick()
    assert [i for i, _ in sent] == [item["id"]]


def test_an_unreachable_gateway_is_tried_again_within_the_grace_window(tmp_path):
    clock = Clock(NOW + 60)
    root, _ = root_and_bot(tmp_path)
    item = make(root, at=NOW + 60, now=NOW)
    s, _, _ = sender(tmp_path, clock, outcome=scheduled.DeliveryError("server_offline", transient=True))
    assert s.tick() == NOW + 60 + scheduled.RETRY_S
    assert root.get(item["id"])["status"] == "pending"
    clock.now = NOW + 60 + scheduled.GRACE_S + 1
    s.tick()
    assert root.get(item["id"])["error_code"] == "server_offline"


def test_a_gone_chat_fails_at_once_in_plain_words(tmp_path):
    clock = Clock(NOW + 60)
    root, _ = root_and_bot(tmp_path)
    item = make(root, at=NOW + 60, now=NOW)
    s, _, _ = sender(tmp_path, clock, outcome=scheduled.DeliveryError("session_not_found"))
    s.tick()
    assert root.get(item["id"])["error_text"] == "the chat isn't on Hermes any more"


def test_a_row_cut_off_mid_send_fails_as_interrupted_not_resent(tmp_path):
    clock = Clock(NOW)
    root, _ = root_and_bot(tmp_path)
    item = make(root, at=NOW)
    root.claim(item["id"], now=NOW)  # the gateway died here
    clock.now = NOW + scheduled.STUCK_S + 1
    s, sent, notes = sender(tmp_path, clock)
    s.tick()
    assert sent == [] and root.get(item["id"])["error_code"] == "interrupted"
    assert notes == ["failed"]


def test_send_now_sends_a_late_row_without_the_grace_check(tmp_path):
    clock = Clock(NOW + 5 * 3600)
    root, _ = root_and_bot(tmp_path)
    item = make(root, at=NOW + 60, now=NOW)
    sent = []
    root.retime_now(item["id"], now=clock.now)
    after = scheduled.send_one(root, item["id"], home=tmp_path, root=tmp_path, clock=clock,
                               deliver_fn=lambda i, **_: sent.append(i["id"]) or {}, late_ok=True)
    assert after["status"] == "sent" and sent == [item["id"]]


def test_only_the_lock_holder_sends(tmp_path):
    clock = Clock()
    root, _ = root_and_bot(tmp_path)
    first, _, _ = sender(tmp_path, clock)
    second, _, _ = sender(tmp_path, clock)
    assert first._take_lock()
    assert not second._take_lock()
    first._release_lock()
    assert second._take_lock()
    second._release_lock()


def test_the_thread_starts_and_stops(tmp_path):
    s, _, _ = sender(tmp_path, Clock())
    s.start()
    s.stop()
    assert not s._thread.is_alive()


# MARK: The rendezvous


def test_no_socket_means_hermes_is_offline(tmp_path):
    with pytest.raises(scheduled.DeliveryError) as e:
        scheduled.resolve(tmp_path / "profiles" / "scout", tmp_path)
    assert e.value.code == "server_offline" and e.value.transient


def test_a_named_bot_falls_back_to_the_roots_socket(tmp_path):
    bot = tmp_path / "profiles" / "scout"
    assert scheduled._candidates(bot, tmp_path) == [bot, tmp_path]
    assert scheduled._candidates(tmp_path, tmp_path) == [tmp_path]


def test_a_pointer_must_name_a_private_hermes_socket(tmp_path):
    home = tmp_path / "h"
    home.mkdir(mode=0o700)
    pointer = home / "gateway.sock.path"
    pointer.write_text("/etc/passwd\n")
    pointer.chmod(0o600)
    assert scheduled._control_socket(home) is None


def test_the_copy_that_leads_runs_its_startup_work_once(tmp_path):
    ran = threading.Event()
    runs = []
    first = scheduled.Scheduler(tmp_path, on_lead=lambda: (runs.append("first"), ran.set()))
    second = scheduled.Scheduler(tmp_path, on_lead=lambda: runs.append("second"))
    first.start()
    assert ran.wait(5)
    second.start()
    first.wake()
    second.wake()
    time.sleep(0.2)
    second.stop()
    first.stop()
    assert runs == ["first"]
