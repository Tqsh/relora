from __future__ import annotations

import hashlib
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .config import Settings
from .models import Admin, AdminSession


COOKIE_NAME = "relora_session"
_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2)
_dummy_hash = _hasher.hash("relora-timing-equalization-not-a-password")


class LoginLimiter:
    def __init__(self, attempts: int = 8, window_seconds: int = 300) -> None:
        self.attempts = attempts
        self.window = window_seconds
        self._entries: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str) -> None:
        now = time.monotonic()
        values = self._entries[key]
        while values and now - values[0] > self.window:
            values.popleft()
        if len(values) >= self.attempts:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many login attempts")
        values.append(now)

    def reset(self, key: str) -> None:
        self._entries.pop(key, None)


login_limiter = LoginLimiter()


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def admin_exists(session: AsyncSession) -> bool:
    return bool(await session.scalar(select(func.count(Admin.id))))


async def create_admin(
    session: AsyncSession, username: str, password: str, request: Request
) -> Admin:
    if not _is_loopback(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Initial setup is loopback-only")
    if await admin_exists(session):
        raise HTTPException(status.HTTP_409_CONFLICT, "Administrator is already configured")
    admin = Admin(username=username, password_hash=_hasher.hash(password))
    session.add(admin)
    await session.commit()
    await session.refresh(admin)
    return admin


async def login(
    session: AsyncSession,
    settings: Settings,
    username: str,
    password: str,
    request: Request,
    response: Response,
) -> str:
    key = f"{request.client.host if request.client else 'unknown'}:{username}"
    login_limiter.check(key)
    admin = await session.scalar(select(Admin).where(Admin.username == username, Admin.disabled.is_(False)))
    if admin is None:
        try:
            _hasher.verify(_dummy_hash, password)
        except VerifyMismatchError:
            pass
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid credentials")
    try:
        _hasher.verify(admin.password_hash, password)
    except VerifyMismatchError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid credentials") from exc
    if _hasher.check_needs_rehash(admin.password_hash):
        admin.password_hash = _hasher.hash(password)
    login_limiter.reset(key)

    token = secrets.token_urlsafe(48)
    csrf = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    item = AdminSession(
        id=secrets.token_hex(16),
        admin_id=admin.id,
        token_hash=digest(token),
        csrf_hash=digest(csrf),
        csrf_token=csrf,
        expires_at=now + timedelta(hours=settings.session_ttl_hours),
    )
    session.add(item)
    await session.commit()
    response.set_cookie(
        COOKIE_NAME,
        token,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
        max_age=settings.session_ttl_hours * 3600,
        path="/",
    )
    return csrf


async def authenticate(request: Request, session: AsyncSession) -> tuple[Admin, AdminSession]:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")
    row = await session.execute(
        select(Admin, AdminSession)
        .join(AdminSession, AdminSession.admin_id == Admin.id)
        .where(AdminSession.token_hash == digest(token), Admin.disabled.is_(False))
    )
    value = row.first()
    if value is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid session")
    admin, auth_session = value
    expires = _aware(auth_session.expires_at)
    if expires <= datetime.now(timezone.utc):
        await session.delete(auth_session)
        await session.commit()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired")
    auth_session.last_seen_at = datetime.now(timezone.utc)
    return admin, auth_session


async def require_csrf(request: Request, session: AsyncSession) -> tuple[Admin, AdminSession]:
    admin, auth_session = await authenticate(request, session)
    header = request.headers.get("x-csrf-token")
    if not header or not secrets.compare_digest(digest(header), auth_session.csrf_hash):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid CSRF token")
    origin = request.headers.get("origin")
    if origin:
        configured = str(request.app.state.settings.frontend_origin).rstrip("/")
        allowed = {configured, "http://127.0.0.1:5173", "http://localhost:5173"}
        if origin.rstrip("/") not in allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Untrusted request origin")
    return admin, auth_session


async def logout(session: AsyncSession, request: Request, response: Response) -> None:
    token = request.cookies.get(COOKIE_NAME)
    if token:
        await session.execute(delete(AdminSession).where(AdminSession.token_hash == digest(token)))
        await session.commit()
    response.delete_cookie(COOKIE_NAME, path="/")


def _is_loopback(request: Request) -> bool:
    host = request.client.host if request.client else ""
    return host in {"127.0.0.1", "::1", "localhost", "testclient"}


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
