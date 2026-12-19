"""Skip one run of a repeating reminder (#404).

The app copies "remind me" jobs into Apple Reminders. Ticking a repeating copy before it's due
means "done for this time": Hermes shouldn't remind again for that run, but every later run stays.
Hermes has no call for that, so this moves the job's ``next_run_at`` past the ticked run with
Hermes's own cron store: its ``update_job`` (lock, normalising, ``pending_slot`` cleared) and its
``compute_next_run`` (the job's zone, DST).

    app tick ─► plugin.cedric.reminders.skip_occurrence {bot, job_id, expected_next_run_at}
                  ├─ next_run_at ≠ expected ─► already_advanced (Hermes ran it; nothing to do)
                  ├─ last run of a finite repeat ─► job removed (as a one-off tick does)
                  └─ next_run_at = the run after it, repeat.completed + 1
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

#: Kinds of schedule that repeat. ``once`` jobs are ticked with ``cron.manage remove`` instead.
_REPEATING = {"cron", "interval"}


def _instant(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def skip_occurrence(home: Path, job_id: str, expected: Optional[str] = None) -> dict[str, Any]:
    """Skip the run at ``expected`` (or the job's next run when not given) of job ``job_id`` in
    the bot at ``home``. Plain-word refusals come back as ``{ok: False, error}``."""
    from cron import jobs as cron_jobs

    with cron_jobs.use_cron_store(home):
        job = cron_jobs.get_job(job_id)
        if job is None:
            return {"ok": False, "error": "not_found"}
        if (job.get("schedule") or {}).get("kind") not in _REPEATING:
            return {"ok": False, "error": "not_repeating"}
        if not job.get("enabled", True) or job.get("state") == "paused":
            return {"ok": False, "error": "paused"}
        current = _instant(job.get("next_run_at"))
        wanted = _instant(expected)
        # The app sends whole seconds; an interval job's next run can carry microseconds.
        if current is None or (wanted is not None and abs((current - wanted).total_seconds()) >= 1):
            # Hermes already ran it (or moved it): the tick is for a run that's gone.
            return {"ok": True, "skipped": False, "already_advanced": True,
                    "next_run_at": job.get("next_run_at")}

        updates: dict[str, Any] = {}
        repeat = job.get("repeat") or {}
        times = repeat.get("times")
        if times:
            completed = int(repeat.get("completed") or 0) + 1
            if completed >= times:
                cron_jobs.remove_job(job_id)
                return {"ok": True, "skipped": True, "next_run_at": None}
            updates["repeat"] = {"times": times, "completed": completed}

        # From the later of the skipped run and now, so a run that's overdue isn't re-armed.
        base = max(current, datetime.now(timezone.utc))
        following = cron_jobs.compute_next_run(job["schedule"], base.isoformat(),
                                               timezone=job.get("timezone"))
        if following is None:
            return {"ok": False, "error": "no_next_run"}
        updates["next_run_at"] = following
        updated = cron_jobs.update_job(job_id, updates)
        if updated is None:
            return {"ok": False, "error": "not_found"}
        return {"ok": True, "skipped": True, "next_run_at": updated.get("next_run_at")}
