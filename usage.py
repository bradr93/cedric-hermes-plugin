"""Plan usage windows as numbers (#64), for the app's usage bars (B4 model picker, S6 logins).

Hermes v0.23.6 gives the app two sources, neither complete:

- ``session.account_usage`` returns the session provider's limits as pre-written text lines
  (``agent/account_usage.py`` ``render_account_usage_lines``). The app parses the wording back.
- ``model.options`` attaches ``usage.windows`` per provider, but only from a cache, which it
  leaves out once the cache is older than its staleness bound (``hermes_cli/inventory.py``
  ``_apply_usage``), and it drops windows Hermes couldn't measure and the reason a login has no
  limits.

This reads the same snapshots Hermes builds (``fetch_account_usage``, the fetcher ``/usage``
uses, ``read_only`` so a read never rotates a credential) and returns them as structured data,
live, for any bot, with nothing dropped:

    {"providers": [{"provider": "anthropic", "plan": "Max", "fetched_at": "...Z",
                    "unavailable_reason": null,
                    "windows": [{"label": "Opus week", "used_percent": 81.0, "reset_at": "...Z",
                                 "scope": "model", "unavailable_reason": null}]}]}

A window Hermes couldn't measure has ``used_percent: null`` and an ``unavailable_reason``; the app
must never draw that as 0%. A provider with no credential in that bot's profile is left out. A read that failed carries
``read_failed: true`` beside its reason, so the app keeps the last numbers instead of treating the
login as one with no limits.
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

#: Logins with plan windows (Codex via ChatGPT, Claude via OAuth). The app may ask for others.
DEFAULT_PROVIDERS = ("openai-codex", "anthropic")
#: Each fetch has its own HTTP timeouts; this bounds the whole call so a stuck one can't hold
#: the RPC (it runs off the gateway's loop, ``gateway/session_plugin_rpc.py``).
DEADLINE_S = 12.0
UNMEASURED = "Hermes couldn't measure this window"


def _iso(value) -> str | None:
    if not isinstance(value, datetime):
        return None
    return value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _window(window) -> dict:
    used = window.used_percent
    return {
        "label": str(window.label),
        "used_percent": None if used is None else float(used),
        "reset_at": _iso(window.reset_at),
        "scope": "model" if getattr(window, "scope", "account") == "model" else "account",
        "unavailable_reason": None if used is not None else (getattr(window, "detail", None) or UNMEASURED),
    }


def snapshot_dict(provider: str, snapshot) -> dict:
    return {
        "provider": provider,
        "plan": snapshot.plan,
        "fetched_at": _iso(snapshot.fetched_at),
        "unavailable_reason": snapshot.unavailable_reason,
        "windows": [_window(w) for w in snapshot.windows],
    }


def _failed(provider: str, reason: str) -> dict:
    """The read failed (``read_failed``), as opposed to a login that has no limits to report."""
    return {"provider": provider, "plan": None, "fetched_at": None, "windows": [],
            "unavailable_reason": reason, "read_failed": True}


def _fetch(home: Path, provider: str) -> dict | None:
    """One provider's snapshot, read with ``home``'s credentials. Runs in a worker thread, so the
    home override is set here (context variables don't cross threads)."""
    from agent.account_usage import describe_fetch_error, fetch_account_usage
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    errors: list[BaseException] = []
    token = set_hermes_home_override(str(home))
    try:
        snapshot = fetch_account_usage(provider, read_only=True, on_error=errors.append)
    finally:
        reset_hermes_home_override(token)
    if snapshot is not None:
        return snapshot_dict(provider, snapshot)
    if errors:
        return _failed(provider, f"Couldn't read usage ({describe_fetch_error(errors[0])})")
    return None  # no credential for this provider in this bot


def windows(home: Path, providers=None) -> dict:
    wanted = [p for p in (providers or DEFAULT_PROVIDERS) if isinstance(p, str) and p.strip()]
    wanted = list(dict.fromkeys(p.strip().lower() for p in wanted))[:8]
    results: dict[str, dict | None] = {}
    pool = ThreadPoolExecutor(max_workers=max(1, len(wanted)), thread_name_prefix="cedric-usage")
    try:
        futures = {pool.submit(_fetch, home, p): p for p in wanted}
        done, _ = wait(futures, timeout=DEADLINE_S)
        for future, provider in futures.items():
            if future in done:
                try:
                    results[provider] = future.result()
                except Exception as e:
                    logger.debug("cedric: usage for %s failed: %s", provider, e)
                    results[provider] = _failed(provider, "Couldn't read usage")
            else:
                results[provider] = _failed(provider, "Usage took too long to read")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return {"providers": [results[p] for p in wanted if results.get(p) is not None]}
