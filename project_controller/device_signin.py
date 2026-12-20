"""Scope-free GitHub OAuth device sign-in; credentials remain in memory."""

import re
from dataclasses import dataclass, field
from http.client import HTTPException
from time import monotonic
from typing import TypeGuard
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from .http_transport import NoRedirect as _NoRedirect
from .json_input import unambiguous_loads

_DEVICE_CODE = "https://github.com/login/device/code"
_ACTIVATE = "https://github.com/login/device"
_TOKEN = "https://github.com/login/oauth/access_token"
_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
_MAX_REPLY = 16384
_CLIENT_ID = re.compile(r"[A-Za-z0-9._-]{8,128}")
_TOKEN_VALUE = re.compile(r"gho_[A-Za-z0-9_-]{20,256}")


class SignInError(Exception):
    """Fixed, safe text only; never include credential or response text."""


def post_device_form(url, fields):
    if url not in (_DEVICE_CODE, _TOKEN):
        raise SignInError("Unrecognized GitHub sign-in destination.")
    request = Request(url, urlencode(fields).encode("ascii"), headers={
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "project-controller",
    })
    try:
        # Never resend a device code to a redirect target.
        with build_opener(_NoRedirect()).open(request, timeout=10) as response:
            payload = response.read(_MAX_REPLY + 1)
        if len(payload) > _MAX_REPLY:
            raise ValueError
        data = unambiguous_loads(payload)
        if isinstance(data, dict):
            return data
    except (OSError, HTTPException, ValueError):
        pass
    raise SignInError("GitHub sign-in is unavailable.")


@dataclass
class _Pending:
    code: str = field(repr=False)
    deadline: float
    interval: int
    next_poll: float


def _match(value: object, pattern: str | re.Pattern[str]) -> TypeGuard[str]:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def is_oauth_user_token(value: object) -> TypeGuard[str]:
    """Accept only the token kind supported by the read-only device flow."""
    return _match(value, _TOKEN_VALUE)


def _bounded_int(value: object, minimum: int, maximum: int) -> TypeGuard[int]:
    return type(value) is int and minimum <= value <= maximum


class DeviceSignIn:
    """One device challenge. Call poll serially from one worker, never from Tk."""

    def __init__(self, client_id, *, post=post_device_form, clock=monotonic):
        if not _match(client_id, _CLIENT_ID):
            raise SignInError("GitHub sign-in is not configured.")
        self._client_id = client_id
        self._post = post
        self._clock = clock
        self._pending: _Pending | None = None

    def start(self) -> tuple[str, str]:
        self.cancel()
        started = self._clock()
        data = self._post(_DEVICE_CODE, {"client_id": self._client_id, "scope": ""})
        code = data.get("device_code")
        user_code = data.get("user_code")
        expires = data.get("expires_in")
        interval = data.get("interval", 5)
        if (not _match(code, r"[A-Za-z0-9]{40}")
                or not _match(user_code, r"[A-Z0-9]{4}-[A-Z0-9]{4}")
                or data.get("verification_uri") != _ACTIVATE
                or not _bounded_int(expires, 1, 900)
                or not _bounded_int(interval, 1, 900)):
            raise SignInError("GitHub did not confirm the sign-in code.")
        now = self._clock()
        if now >= started + expires:
            raise SignInError("GitHub sign-in code expired.")
        self._pending = _Pending(code, started + expires, interval, now + interval)
        return user_code, _ACTIVATE

    def cancel(self) -> None:
        self._pending = None

    def _expire_if_late(self, pending: _Pending, now: float) -> None:
        if now >= pending.deadline:
            self.cancel()
            raise SignInError("GitHub sign-in code expired.")

    def poll(self) -> str | None:
        pending = self._pending
        if pending is None:
            return None
        now = self._clock()
        self._expire_if_late(pending, now)
        if now < pending.next_poll:
            return None
        try:
            data = self._post(_TOKEN, {
                "client_id": self._client_id,
                "device_code": pending.code,
                "grant_type": _DEVICE_GRANT,
            })
        except SignInError:
            self.cancel()
            raise
        if self._pending is not pending:
            return None
        now = self._clock()
        self._expire_if_late(pending, now)
        error = data.get("error")
        if error in ("authorization_pending", "slow_down"):
            if error == "slow_down":
                provided = data.get("interval")
                pending.interval = max(pending.interval + 5, provided) if _bounded_int(provided, 1, 900) else (
                    pending.interval + 5
                )
            pending.next_poll = now + pending.interval
            return None
        self.cancel()
        return _token_from_reply(data)


def _token_from_reply(data: dict[str, object]) -> str:
    error = data.get("error")
    if error == "access_denied":
        raise SignInError("GitHub authorization was denied.")
    if error in ("expired_token", "device_code_expired"):
        raise SignInError("GitHub sign-in code expired.")
    token = data.get("access_token")
    # GitHub App (ghu_) tokens can carry permissions even with an empty scope.
    if ("error" not in data and data.get("token_type") == "bearer"
            and data.get("scope") == "" and is_oauth_user_token(token)):
        return token
    raise SignInError("GitHub did not confirm a public-read-only OAuth session.")
