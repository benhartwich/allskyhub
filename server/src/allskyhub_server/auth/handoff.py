"""From the app into a web page: the app signs in with its token, a page like the year in
review (devices/year_review.py) needs the browser's session cookie. The app asks for a link
(api/app_manage.py), the browser opens it and is signed in, once and within two minutes.

Only pages listed in PATHS: the link opens nothing else. It is stored as SHA-256 and
deleted when used.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from allskyhub_server.auth.tokens import hash_token, new_token
from allskyhub_server.models import WebHandoff

TTL = dt.timedelta(minutes=2)
PATHS = (re.compile(r"/cameras/[A-Za-z0-9_-]{1,64}/jahr/[0-9]{4}"),)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def allowed(path: str) -> bool:
    return any(p.fullmatch(path) for p in PATHS)


async def create(db: AsyncSession, user_id: uuid.UUID, path: str) -> str:
    """A link token for [path]; the caller commits."""
    if not allowed(path):
        raise ValueError(path)
    token = new_token()
    db.add(WebHandoff(token_hash=hash_token(token), user_id=user_id, path=path,
                      expires_at=_now() + TTL))  # fmt: skip
    await db.flush()
    return token


async def use(db: AsyncSession, token: str) -> WebHandoff | None:
    """The link, used up now; None when unknown, expired or used. The caller commits."""
    if not token or len(token) > 100:
        return None
    found = await db.get(WebHandoff, hash_token(token))
    if found is None:
        return None
    await db.delete(found)
    await db.flush()
    if found.expires_at <= _now() or not allowed(found.path):
        return None
    return found


async def purge(db: AsyncSession, now: dt.datetime) -> None:
    await db.execute(delete(WebHandoff).where(WebHandoff.expires_at < now))
