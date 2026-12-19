"""The sign-in provider that turns a pairing code into a device sign-in.

Hermes has no plugin API to mint a gateway token directly. What it has (v0.23.6) is
``ctx.register_dashboard_auth_provider``: a plugin can add a sign-in provider to the gateway's
auth gate (``hermes_cli/dashboard_auth``). This provider is a *password* provider whose password
is the pairing code, so the app runs Hermes's own native sign-in (RFC 8252) without a browser:

    GET  /auth/native/authorize?provider=cedric&code_challenge=…   → 302 /login + broker cookie
    POST /auth/password-login {provider: cedric, username: <device name>, password: <code>}
                                                                    → {"next": "<loopback>?code=…"}
    POST /auth/native/token {code, code_verifier}                   → access + refresh tokens

The tokens come out of ``/auth/native/token``, which matters: on the gateway's Webapp listener
Hermes only lets a bearer token work on its own if that route (or ``/auth/native/refresh``) gave
it out (``hermes_cli/webapp_sign_in.py``). Everything after that is the same as a Safari sign-in:
``Authorization: Bearer`` on REST, one-use socket tickets, refresh on ``/auth/native/refresh``.

The provider only counts as an *interactive* sign-in while a pairing code is waiting (the
pairing window, 5 minutes after ``hermes cedric pair``). The rest of the time Hermes's login page,
provider list and native chooser look exactly as they did without the plugin.
"""
from __future__ import annotations

import threading
import time
from typing import Optional

from hermes_cli.dashboard_auth import (
    DashboardAuthProvider,
    InvalidCredentialsError,
    LoginStart,
    ProviderError,
    RefreshExpiredError,
    Session,
)

from .store import DeviceStore, Grant, WrongCode

PROVIDER_NAME = "cedric"

#: How long ``interactive_login`` trusts its last look at the database.
_WINDOW_CACHE_SECONDS = 1.0


class CedricDeviceProvider(DashboardAuthProvider):
    name = PROVIDER_NAME
    display_name = "Cedric pairing code"
    supports_password = True
    supports_session = True
    supports_token = False
    # Rotated refresh tokens die at once, so Hermes must not replay a cached refresh result.
    refresh_reuse_detection = True

    def __init__(self, store: DeviceStore) -> None:
        self.store = store
        self._window_lock = threading.Lock()
        self._window_checked = 0.0
        self._window_open = False

    # MARK: the pairing window

    @property
    def interactive_login(self) -> bool:  # type: ignore[override]
        """True only while a pairing code waits. Hermes reads this attribute every time it
        builds the login page or picks a native provider, so the provider appears and
        disappears with the window."""
        now = time.monotonic()
        with self._window_lock:
            if now - self._window_checked >= _WINDOW_CACHE_SECONDS:
                try:
                    self._window_open = self.store.has_waiting_code()
                except Exception:  # an unreadable store must never break Hermes's login page
                    self._window_open = False
                self._window_checked = now
            return self._window_open

    def forget_window(self) -> None:
        """Tests: look at the database again on the next read."""
        with self._window_lock:
            self._window_checked = 0.0

    # MARK: the pairing code is the password

    def complete_password_login(self, *, username: str, password: str) -> Session:
        try:
            grant = self.store.redeem(password, device_name=username)
        except WrongCode:
            raise InvalidCredentialsError("pairing code not recognised") from None
        except Exception as e:  # database locked or unreadable
            raise ProviderError(f"cedric device store: {e}") from e
        self.forget_window()
        return _session(grant)

    # MARK: verify, refresh, revoke

    def verify_session(self, *, access_token: str) -> Optional[Session]:
        try:
            found = self.store.verify_access(access_token)
        except Exception as e:
            raise ProviderError(f"cedric device store: {e}") from e
        if found is None:
            return None
        device, expires_at = found
        return Session(user_id=device.id, email="", display_name=device.name, org_id="",
                       provider=self.name, expires_at=expires_at, access_token=access_token,
                       refresh_token="")

    def refresh_session(self, *, refresh_token: str) -> Session:
        try:
            grant = self.store.refresh(refresh_token)
        except Exception as e:
            raise ProviderError(f"cedric device store: {e}") from e
        if grant is None:
            raise RefreshExpiredError("not a current cedric device token")
        return _session(grant)

    def revoke_session(self, *, refresh_token: str) -> None:
        try:
            self.store.revoke_by_refresh(refresh_token)
        except Exception:
            pass  # best effort; must not raise

    # MARK: no OAuth round trip (a password provider never reaches these)

    def start_login(self, *, redirect_uri: str) -> LoginStart:
        raise ProviderError("cedric pairs with a code, not a browser redirect")

    def complete_login(self, *, code: str, state: str, code_verifier: str, redirect_uri: str) -> Session:
        raise ProviderError("cedric pairs with a code, not a browser redirect")


def _session(grant: Grant) -> Session:
    return Session(user_id=grant.device.id, email="", display_name=grant.device.name, org_id="",
                   provider=PROVIDER_NAME, expires_at=grant.expires_at,
                   access_token=grant.access_token, refresh_token=grant.refresh_token)
