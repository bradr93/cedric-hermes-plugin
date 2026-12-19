"""Skipping one run of a repeating reminder (#404), inside real Hermes.

A tick in Apple Reminders on a repeating copy before it's due means "done for this time":
``plugin.cedric.reminders.skip_occurrence`` moves that job's ``next_run_at`` past the ticked run,
through Hermes's own cron store (its lock, its schedule maths), and leaves every later run alone.
Jobs are made with Hermes's ``create_job``, so the records are the shape Hermes writes.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from conftest import hermes_available

pytestmark = pytest.mark.skipif(not hermes_available(), reason="needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")


@pytest.fixture
def hermes(hermes_home):
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins, get_plugin_manager

    scout = hermes_home / "profiles" / "scout"
    scout.mkdir(parents=True)
    (scout / "config.yaml").write_text("model: x\n")
    _reset_plugin_managers_for_tests()
    discover_plugins(force=True)

    class H:
        home = hermes_home

        @staticmethod
        def rpc(params):
            return get_plugin_manager()._plugin_rpc_methods["plugin.cedric.reminders.skip_occurrence"](
                params, session_id=None)

        @staticmethod
        def make(profile_home, **kwargs):
            from cron.jobs import create_job, use_cron_store

            with use_cron_store(profile_home):
                return create_job(**kwargs)

        @staticmethod
        def job(profile_home, job_id):
            from cron.jobs import get_job, use_cron_store

            with use_cron_store(profile_home):
                return get_job(job_id)

    yield H
    _reset_plugin_managers_for_tests()


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def test_skips_the_next_run_of_a_daily_reminder(hermes):
    job = hermes.make(hermes.home, prompt="Remind me to take my vitamins", schedule="0 9 * * *",
                      name="Vitamins")
    first = job["next_run_at"]
    result = hermes.rpc({"job_id": job["id"], "expected_next_run_at": first})
    assert result["ok"] is True and result["skipped"] is True
    after = hermes.job(hermes.home, job["id"])
    assert _at(after["next_run_at"]) - _at(first) == timedelta(days=1)
    assert result["next_run_at"] == after["next_run_at"]
    assert after["enabled"] is True and after["state"] == "scheduled"


def test_a_tick_for_a_run_hermes_already_moved_past_changes_nothing(hermes):
    job = hermes.make(hermes.home, prompt="Remind me to stretch", schedule="0 9 * * *")
    earlier = (_at(job["next_run_at"]) - timedelta(days=1)).isoformat()
    result = hermes.rpc({"job_id": job["id"], "expected_next_run_at": earlier})
    assert result == {"ok": True, "skipped": False, "already_advanced": True,
                      "next_run_at": job["next_run_at"]}
    assert hermes.job(hermes.home, job["id"])["next_run_at"] == job["next_run_at"]


def test_the_same_instant_in_another_zone_still_matches(hermes):
    job = hermes.make(hermes.home, prompt="Remind me to call Mum", schedule="30 18 * * 0")
    first = _at(job["next_run_at"])
    in_utc = first.astimezone(UTC).isoformat().replace("+00:00", "Z")
    result = hermes.rpc({"job_id": job["id"], "expected_next_run_at": in_utc})
    assert result["skipped"] is True
    assert _at(result["next_run_at"]) - first == timedelta(days=7)


def _wire(value: str) -> str:
    """How the app sends a time: whole seconds, UTC, ``Z`` (ISO8601DateFormatter .withInternetDateTime)."""
    return _at(value).astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def test_an_interval_job_matches_the_apps_whole_second_time(hermes):
    job = hermes.make(hermes.home, prompt="Remind me to water the plants", schedule="every 2d")
    first = job["next_run_at"]
    result = hermes.rpc({"job_id": job["id"], "expected_next_run_at": _wire(first)})
    assert result["skipped"] is True, "a sub-second difference is the same run"
    assert _at(result["next_run_at"]) - _at(first) >= timedelta(days=2) - timedelta(seconds=1)


def test_skipping_the_last_run_of_a_finite_repeat_retires_it(hermes):
    job = hermes.make(hermes.home, prompt="Remind me to water the seedlings", schedule="0 8 * * *",
                      repeat=1)
    result = hermes.rpc({"job_id": job["id"], "expected_next_run_at": job["next_run_at"]})
    assert result["ok"] is True and result["skipped"] is True and result["next_run_at"] is None
    assert hermes.job(hermes.home, job["id"]) is None


def test_a_finite_repeat_counts_the_skipped_run(hermes):
    job = hermes.make(hermes.home, prompt="Remind me to log my weight", schedule="0 7 * * *", repeat=3)
    hermes.rpc({"job_id": job["id"], "expected_next_run_at": job["next_run_at"]})
    assert hermes.job(hermes.home, job["id"])["repeat"] == {"times": 3, "completed": 1}


def test_works_on_the_named_bot(hermes):
    scout = hermes.home / "profiles" / "scout"
    job = hermes.make(scout, prompt="Remind me to feed the cat", schedule="0 18 * * *")
    result = hermes.rpc({"bot": "scout", "job_id": job["id"],
                         "expected_next_run_at": job["next_run_at"]})
    assert result["skipped"] is True
    assert _at(hermes.job(scout, job["id"])["next_run_at"]) - _at(job["next_run_at"]) == timedelta(days=1)


def test_the_root_bot_is_named_default(hermes):
    job = hermes.make(hermes.home, prompt="Remind me to stretch", schedule="0 9 * * *")
    result = hermes.rpc({"bot": "default", "job_id": job["id"], "expected_next_run_at": job["next_run_at"]})
    assert result["skipped"] is True


def test_a_missing_job_says_not_found(hermes):
    assert hermes.rpc({"job_id": "nope"}) == {"ok": False, "error": "not_found"}


def test_a_one_off_is_refused(hermes):
    run_at = (datetime.now().astimezone() + timedelta(hours=2)).replace(microsecond=0).isoformat()
    job = hermes.make(hermes.home, prompt="Remind me to leave", schedule=run_at)
    assert hermes.rpc({"job_id": job["id"]}) == {"ok": False, "error": "not_repeating"}
    assert hermes.job(hermes.home, job["id"])["next_run_at"] == job["next_run_at"]


def test_a_paused_job_is_left_alone(hermes):
    from cron.jobs import pause_job, use_cron_store

    job = hermes.make(hermes.home, prompt="Remind me to stretch", schedule="0 9 * * *")
    with use_cron_store(hermes.home):
        pause_job(job["id"])
    assert hermes.rpc({"job_id": job["id"]}) == {"ok": False, "error": "paused"}


def test_job_id_is_required(hermes):
    with pytest.raises(ValueError):
        hermes.rpc({})


def test_status_lists_the_feature(hermes):
    from hermes_cli.plugins import get_plugin_manager

    status = get_plugin_manager()._plugin_rpc_methods["plugin.cedric.status"]({}, session_id=None)
    assert "apple-reminders" in status["features"]
