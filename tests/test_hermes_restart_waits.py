"""What Cedric's restart waits rely on in real Hermes (#278), checked on every pinned version.

- An update run inside the gateway leaves that gateway's restart pending and still counts as
  a success, so the old gateway keeps answering after the update ends: Server care's update
  waits for the new one (`RestartWatch`).
- The version `/api/status` reports is read once per process, so the old gateway never
  reports the update's version.
- Only the gateway's own listener binds a session authority, so a standalone dashboard's
  socket never says `session_authority` (GatewayMove's "on the gateway").
"""
from __future__ import annotations

import pytest

from conftest import hermes_available

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")

OLD_SHA = "9f1c2e0" + "0" * 33
NEW_SHA = "a6d60ed" + "0" * 33


def test_the_gateway_an_update_runs_in_is_left_restart_pending():
    from hermes_cli.update_receipt import _fleet_row

    row = _fleet_row("default", 812, OLD_SHA, "0.23.5", NEW_SHA, self_restart_pending={812})
    assert row["state"] == "restart_pending"
    # Any other gateway still on the old code is stale.
    assert _fleet_row("default", 813, OLD_SHA, "0.23.5", NEW_SHA)["state"] == "stale"


def test_a_pending_restart_does_not_fail_the_update(capsys):
    from hermes_cli.update_receipt import _fleet_row, print_fleet_version_matrix

    pending = _fleet_row("default", 812, OLD_SHA, "0.23.5", NEW_SHA, self_restart_pending={812})
    assert print_fleet_version_matrix([pending]) is False
    assert "restart pending" in capsys.readouterr().out
    stale = _fleet_row("default", 812, OLD_SHA, "0.23.5", NEW_SHA)
    assert print_fleet_version_matrix([stale]) is True


def test_the_receipt_summary_cedric_reads_says_restart_pending(monkeypatch):
    from hermes_cli.update_receipt import _fleet_row
    from hermes_cli.web_routers import actions

    pending = _fleet_row("default", 812, OLD_SHA, "0.23.5", NEW_SHA, self_restart_pending={812})
    receipt = {"outcome": "success", "action_id": "a1", "fleet": [pending], "followups": []}
    monkeypatch.setattr(actions, "_read_latest_receipt", lambda: receipt)
    summary = actions._latest_update_receipt_summary()
    assert summary["outcome"] == "success"
    assert summary["fleet_states"] == ["restart_pending"]


def test_the_version_is_read_once_per_process(monkeypatch):
    from hermes_cli import version_info

    version_info._reset_version_info_cache()
    first = version_info.get_version_info()
    # The checkout moving under a running process (what `hermes update` does) changes nothing.
    monkeypatch.setattr(version_info, "_stamp_or_none", lambda: (_ for _ in ()).throw(AssertionError("re-read")))
    monkeypatch.setattr(version_info, "_git_version_info", lambda *a, **k: (_ for _ in ()).throw(AssertionError("re-read")))
    assert version_info.get_version_info() is first
    version_info._reset_version_info_cache()


def test_a_standalone_dashboard_has_no_session_authority():
    from hermes_cli import web_server

    assert getattr(web_server.app.state, "session_authority", None) is None


def test_the_receipt_summary_says_when_the_update_started(monkeypatch):
    """Resume and Check again have no read from before the POST: Cedric tells the old gateway
    by a process that started before the update did (`started_at`, ISO in UTC from the
    receipt, against `/api/system/stats` `create_time`, epoch seconds)."""
    from datetime import datetime

    from hermes_cli import update_receipt
    from hermes_cli.web_routers import actions

    started = update_receipt._utc_now_iso()
    assert datetime.fromisoformat(started).utcoffset().total_seconds() == 0
    receipt = {"outcome": "success", "action_id": "a1", "started_at": started, "fleet": [], "followups": []}
    monkeypatch.setattr(actions, "_read_latest_receipt", lambda: receipt)
    assert actions._latest_update_receipt_summary()["started_at"] == started


def test_the_stats_say_when_the_answering_process_started():
    import inspect

    from hermes_cli.web_routers import status

    source = inspect.getsource(status.get_system_stats)
    assert '"create_time": int(proc.create_time())' in source
