"""Passwords, sessions, roles and rate limits."""
import threading
import time
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import Depends, HTTPException, Request
from fastapi.requests import HTTPConnection

from .config import settings

COOKIE = "rehearsal_session"
ROLES = {"viewer": 0, "engineer": 1, "admin": 2}
hasher = PasswordHasher()
# Verified for unknown emails too, so response time does not reveal which accounts exist.
DUMMY = hasher.hash("no such account")


def verify(password: str, stored: str | None) -> bool:
    try:
        return hasher.verify(stored or DUMMY, password) and stored is not None
    except (VerificationError, InvalidHashError):
        return False


def issue(user_id: int) -> str:
    now = datetime.now(UTC)
    return jwt.encode({"sub": str(user_id), "iat": now, "exp": now + timedelta(minutes=settings().token_minutes)},
                      settings().jwt_secret.get_secret_value(), algorithm="HS256")


def user_from(request: HTTPConnection) -> dict | None:
    header = request.headers.get("authorization", "")
    token = header[7:] if header.lower().startswith("bearer ") else request.cookies.get(COOKIE)
    if not token:
        return None
    try:
        claims = jwt.decode(token, settings().jwt_secret.get_secret_value(), algorithms=["HS256"],
                            options={"require": ["exp", "sub"]})
    except jwt.InvalidTokenError:
        return None
    # The role is read each time, so a demotion takes effect at once instead of at token expiry.
    with request.app.state.pool.connection() as conn:
        return conn.execute("SELECT id, email, role FROM users WHERE id = %s", (int(claims["sub"]),)).fetchone()


def require(role: str):
    def dependency(request: Request) -> dict:
        user = user_from(request)
        if not user:
            raise HTTPException(401, "Sign in to continue.")
        if ROLES[user["role"]] < ROLES[role]:
            raise HTTPException(403, f"This needs the {role} role.")
        return user
    return Depends(dependency)


class RateLimit:
    """Sliding window per client, per API process."""

    def __init__(self, limit: int, seconds: float):
        self.limit, self.seconds = limit, seconds
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def __call__(self, request: Request) -> None:
        self.hit(request.client.host if request.client else "unknown")

    def hit(self, key: str) -> None:
        now = time.monotonic()
        with self.lock:
            if len(self.hits) > 10_000:
                self.hits = defaultdict(deque, {k: v for k, v in self.hits.items() if v[-1] > now - self.seconds})
            recent = self.hits[key]
            while recent and recent[0] <= now - self.seconds:
                recent.popleft()
            if len(recent) >= self.limit:
                raise HTTPException(429, "Too many requests. Try again shortly.",
                                    {"Retry-After": str(int(self.seconds))})
            recent.append(now)
