"""Short-lived, single-use links from the bot into website payments.

Only the token's hash is persisted. The caller must commit before sharing a
new URL, and commit a successful consumption before setting the login cookie.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from urllib.parse import urlencode

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import TopupLoginToken, User
from app.services import payments, users

TTL_SECONDS = 600
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")


class LoginError(ValueError):
    pass


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _allowed(user: User) -> bool:
    return (
        user.tg_id > 0
        and (not user.is_banned or users.ban_until_passed(user))
        and not user.restrict_topup
    )


async def create(session: AsyncSession, user: User, amount: int) -> str:
    """Return a website URL for this Telegram account and amount in kopecks."""
    if not _allowed(user):
        raise LoginError("Пополнение для этого аккаунта недоступно.")
    low, high = await payments.limits(session)
    if not isinstance(amount, int) or isinstance(amount, bool) or not low <= amount <= high:
        raise LoginError("Укажите сумму в пределах лимитов пополнения.")
    now = int(time.time())
    await session.execute(delete(TopupLoginToken).where(TopupLoginToken.expires_at < now - 86400))
    token = secrets.token_urlsafe(32)
    session.add(TopupLoginToken(
        token_hash=_digest(token),
        user_id=user.id,
        amount=amount,
        created_at=now,
        expires_at=now + TTL_SECONDS,
    ))
    await session.flush()
    return f"{settings.web_base_url.rstrip('/')}/auth/topup?{urlencode({'token': token})}"


async def consume(session: AsyncSession, token: str) -> tuple[User, int]:
    """Atomically redeem a token; concurrent requests cannot both log in."""
    if not TOKEN_RE.fullmatch(token):
        raise LoginError("Ссылка недействительна. Получите новую ссылку в боте.")
    now = int(time.time())
    result = await session.execute(
        update(TopupLoginToken)
        .where(
            TopupLoginToken.token_hash == _digest(token),
            TopupLoginToken.used_at.is_(None),
            TopupLoginToken.expires_at > now,
        )
        .values(used_at=now)
        .returning(TopupLoginToken.user_id, TopupLoginToken.amount)
        .execution_options(synchronize_session=False)
    )
    row = result.one_or_none()
    if row is None:
        raise LoginError("Ссылка истекла или уже использована. Получите новую ссылку в боте.")
    user = await session.get(User, row.user_id, populate_existing=True)
    if user is None or not _allowed(user):
        raise LoginError("Пополнение для этого аккаунта недоступно.")
    await users.unban_if_expired(session, user)
    user.auth_provider = "telegram"
    user.auth_subject = str(user.tg_id)
    return user, row.amount
