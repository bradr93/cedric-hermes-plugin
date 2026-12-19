"""The cedric plugin's REST routes: the phone registers its push tokens with the push relay.

Hermes mounts this router at ``/api/plugins/cedric/`` behind its own sign-in gate, on the same
listener and with the same ``Authorization: Bearer`` token Cedric already uses (#50). The relay
itself listens on the VM's loopback only and runs as its own OS user; this file just forwards.

    GET    /push                                        relay address and health (no secrets)
    GET    /push/install                                this install at the relay: devices, never tokens
    PUT    /push/install                                register the install before /pair
    PUT    /push/devices/{device_id}                    {apns_token?, environment?, push_to_start_token?, muted_sessions?}
    DELETE /push/devices/{device_id}
    PUT    /push/devices/{device_id}/activities/{id}    {push_token}
    DELETE /push/devices/{device_id}/activities/{id}

Install-scoped routes take the install key in ``X-Cedric-Install-Key``. It goes to the relay as
``Authorization: Bearer``, the same proof the connector uses, and is never stored or logged here.
Tokens only go one way: nothing here returns one.

The relay address is ``plugins.entries.cedric.settings.relay_url`` in config.yaml, else
``CEDRIC_RELAY_URL``, else ``http://127.0.0.1:8651``. It's also what Cedric pairs Nous's
connector with, so both talk to the same relay.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Request

router = APIRouter()

DEFAULT_RELAY_URL = "http://127.0.0.1:8651"
TIMEOUT_SECONDS = 4.0
MAX_BODY = 16_000
_KEY = re.compile(r"^[A-Za-z0-9_-]{32,256}$")
_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_DEVICE_FIELDS = {"apns_token", "environment", "push_to_start_token", "muted_sessions"}


def relay_url() -> str:
    try:
        from hermes_cli.config import load_config_readonly

        config = load_config_readonly() or {}
    except Exception:
        config = {}
    entry = ((config.get("plugins") or {}).get("entries") or {}).get("cedric") or {}
    value = (entry.get("settings") or {}).get("relay_url") or (entry.get("config") or {}).get("relay_url")
    value = value or os.environ.get("CEDRIC_RELAY_URL") or DEFAULT_RELAY_URL
    return str(value).rstrip("/")


def _relay(method: str, path: str, *, key: Optional[str] = None, body: Optional[dict] = None):
    """(status, json) from the relay. Raises 424 when it can't be reached."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(relay_url() + path, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, _json(response.read())
    except urllib.error.HTTPError as e:
        return e.code, _json(e.read())
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise HTTPException(424, {"error": "relay_unreachable",
                                  "message": "Cedric's push relay isn't answering on this server.",
                                  "detail": type(e).__name__}) from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The install key must never follow a redirect somewhere else."""

    def redirect_request(self, *args, **kwargs):
        return None


def _json(raw: bytes):
    try:
        value = json.loads(raw or b"{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _install_key(value: Optional[str]) -> str:
    if not value or not _KEY.match(value):
        raise HTTPException(400, {"error": "invalid", "field": "X-Cedric-Install-Key"})
    return value


def _check_id(value: str, field: str) -> str:
    if not _ID.match(value):
        raise HTTPException(400, {"error": "invalid", "field": field})
    return value


async def _body(request: Request) -> dict:
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise HTTPException(413, {"error": "too_large"})
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(400, {"error": "bad_json"}) from None
    if not isinstance(body, dict):
        raise HTTPException(400, {"error": "bad_json"})
    return body


def _passthrough(status: int, body: dict) -> dict:
    if status >= 400:
        raise HTTPException(status, body or {"error": "relay_error"})
    return body


# MARK: routes


@router.get("/push")
def push_status():
    """Where push goes and whether the relay answers. The app shows this per server in Settings."""
    url = relay_url()
    try:
        status, health = _relay("GET", "/health")
    except HTTPException:
        return {"relay_url": url, "relay": {"reachable": False}}
    return {"relay_url": url, "relay": {"reachable": status == 200, "mode": health.get("mode"),
                                        "version": health.get("version")}}


@router.get("/push/install")
def get_install(x_cedric_install_key: Optional[str] = Header(default=None)):
    return _passthrough(*_relay("GET", "/installs/self", key=_install_key(x_cedric_install_key)))


@router.put("/push/install")
def put_install(x_cedric_install_key: Optional[str] = Header(default=None)):
    return _passthrough(*_relay("PUT", "/installs/self", key=_install_key(x_cedric_install_key), body={}))


@router.put("/push/devices/{device_id}")
async def put_device(device_id: str, request: Request,
                     x_cedric_install_key: Optional[str] = Header(default=None)):
    key = _install_key(x_cedric_install_key)
    _check_id(device_id, "device_id")
    body = {k: v for k, v in (await _body(request)).items() if k in _DEVICE_FIELDS}
    from starlette.concurrency import run_in_threadpool

    return _passthrough(*await run_in_threadpool(_relay, "PUT", f"/installs/self/devices/{device_id}",
                                                 key=key, body=body))


@router.delete("/push/devices/{device_id}")
def delete_device(device_id: str, x_cedric_install_key: Optional[str] = Header(default=None)):
    key = _install_key(x_cedric_install_key)
    return _passthrough(*_relay("DELETE", f"/installs/self/devices/{_check_id(device_id, 'device_id')}", key=key))


@router.put("/push/devices/{device_id}/activities/{activity_id}")
async def put_activity(device_id: str, activity_id: str, request: Request,
                       x_cedric_install_key: Optional[str] = Header(default=None)):
    key = _install_key(x_cedric_install_key)
    path = f"/installs/self/devices/{_check_id(device_id, 'device_id')}/activities/{_check_id(activity_id, 'activity_id')}"
    body = await _body(request)
    from starlette.concurrency import run_in_threadpool

    return _passthrough(*await run_in_threadpool(_relay, "PUT", path, key=key,
                                                 body={"push_token": body.get("push_token")}))


@router.delete("/push/devices/{device_id}/activities/{activity_id}")
def delete_activity(device_id: str, activity_id: str, x_cedric_install_key: Optional[str] = Header(default=None)):
    key = _install_key(x_cedric_install_key)
    path = f"/installs/self/devices/{_check_id(device_id, 'device_id')}/activities/{_check_id(activity_id, 'activity_id')}"
    return _passthrough(*_relay("DELETE", path, key=key))
