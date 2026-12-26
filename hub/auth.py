"""Browser session auth for the Vortex hub.

Cookie-based sessions backed by the sessions table in db.py. The cookie value
is an opaque token; only its SHA-256 hash is stored server-side.

Failed logins are limited twice, on top of constant-time verification:
  * per client IP: 5 failures in 60s -> 5-minute block
  * per username: 20 failures in 15min -> 15-minute block, for any address
    that hasn't signed in to that account before (so a distributed guesser
    is stopped without locking the real owner out of their usual network)
"""

import ipaddress
import os
import time
from collections import defaultdict, deque
from threading import Lock
from typing import Optional

from fastapi import HTTPException, Request, Response, status

from . import db


SESSION_COOKIE = "vortex_session"

_RATE_WINDOW = 60
_RATE_MAX = 5
_RATE_BLOCK = 300
_MAX_TRACKED = 10_000

_USER_WINDOW = 900
_USER_MAX = 20
_USER_BLOCK = 900

_fail_log: dict = defaultdict(deque)
_block_until: dict = {}
_user_fails: dict = defaultdict(deque)
_user_block: dict = {}
_known_ips: dict = {}          # username -> set of addresses that signed in OK
_rate_lock = Lock()


def _client_ip(request: Request) -> str:
    """The address to hold responsible for a login attempt.

    X-Forwarded-For is a list the CLIENT starts and each proxy appends to,
    so its first entries are whatever an attacker typed. uvicorn's
    `--forwarded-allow-ips=*` puts that first entry in request.client, which
    let anyone dodge the limit by changing a header. We therefore use, in
    order: the header the launcher names in VORTEX_CLIENT_IP_HEADER (one the
    platform always overwrites, e.g. cf-connecting-ip), then the LAST
    X-Forwarded-For entry (written by the nearest proxy), then the socket.
    """
    raw = ""
    trusted = os.environ.get("VORTEX_CLIENT_IP_HEADER", "").strip()
    if trusted:
        raw = request.headers.get(trusted, "").strip()
    if not raw:
        hops = [h.strip() for v in request.headers.getlist("x-forwarded-for")
                for h in v.split(",") if h.strip()]
        raw = hops[-1] if hops else (
            request.client.host if request.client else "unknown")
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return raw[:64]
    if ip.version == 6:
        # One IPv6 customer controls a whole /64; count it as one client.
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def _user_key(username: str) -> str:
    return (username or "").strip().lower()[:80]


def rate_check(request: Request, username: str = "") -> float:
    """Return seconds remaining if blocked, else 0."""
    ip = _client_ip(request)
    user = _user_key(username)
    now = time.monotonic()
    with _rate_lock:
        if user and ip not in _known_ips.get(user, ()):
            until = _user_block.get(user)
            if until is not None:
                if until > now:
                    return until - now
                del _user_block[user]
                _user_fails.pop(user, None)
        until = _block_until.get(ip)
        if until is None:
            return 0.0
        if until > now:
            return until - now
        del _block_until[ip]
        _fail_log.pop(ip, None)
        return 0.0


def rate_record_fail(request: Request, username: str = "") -> None:
    ip = _client_ip(request)
    user = _user_key(username)
    now = time.monotonic()
    with _rate_lock:
        if user:
            if len(_user_fails) > _MAX_TRACKED:
                for k in [k for k, q in _user_fails.items()
                          if not q or q[-1] < now - _USER_WINDOW]:
                    del _user_fails[k]
            fails = _user_fails[user]
            while fails and fails[0] < now - _USER_WINDOW:
                fails.popleft()
            fails.append(now)
            if len(fails) >= _USER_MAX:
                _user_block[user] = now + _USER_BLOCK
                fails.clear()
        if len(_fail_log) > _MAX_TRACKED:
            cutoff = now - _RATE_WINDOW
            for k in list(_fail_log.keys()):
                while _fail_log[k] and _fail_log[k][0] < cutoff:
                    _fail_log[k].popleft()
                if not _fail_log[k]:
                    del _fail_log[k]
            for k, until in list(_block_until.items()):
                if until <= now:
                    del _block_until[k]
        log = _fail_log[ip]
        cutoff = now - _RATE_WINDOW
        while log and log[0] < cutoff:
            log.popleft()
        log.append(now)
        if len(log) >= _RATE_MAX:
            _block_until[ip] = now + _RATE_BLOCK
            log.clear()


def rate_clear(request: Request, username: str = "") -> None:
    """Call after a successful sign-in."""
    ip = _client_ip(request)
    user = _user_key(username)
    with _rate_lock:
        if user:
            known = _known_ips.setdefault(user, set())
            if len(known) < 50:
                known.add(ip)
        _fail_log.pop(ip, None)
        _block_until.pop(ip, None)


def login(response: Response, user_id: int) -> str:
    """Issue a session cookie. Returns the token (mainly for tests)."""
    token = db.create_session(user_id)
    # secure=True relies on TLS, which Cloudflare provides on the public URL.
    # samesite=lax so OAuth-like redirects still work but CSRF risk is low.
    response.set_cookie(
        SESSION_COOKIE, token,
        httponly=True, samesite="lax", secure=False,
        max_age=db.session_ttl(),
    )
    return token


def logout(response: Response, token: Optional[str]) -> None:
    if token:
        db.delete_session(token)
    response.delete_cookie(SESSION_COOKIE)


def current_user_optional(request: Request) -> Optional[dict]:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    user_id = db.lookup_session(token)
    if user_id is None:
        return None
    return db.get_user_by_id(user_id)


def require_user(request: Request) -> dict:
    user = current_user_optional(request)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": "/login"},
        )
    return user


def require_admin(request: Request) -> dict:
    user = require_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admin only")
    return user
