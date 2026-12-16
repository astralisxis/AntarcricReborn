"""Single-use Telegram deep links shared by the website and bot processes.

Only hashes of the code and browser secret are stored. All terminal transitions
use conditional UPDATEs, so two processes cannot consume the same approval.
The caller owns the transaction and must commit before sending a response.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import TelegramLoginChallenge, User
from app.services import users

TTL_SECONDS = 300
CODE_RE = re.compile(r"^[A-Fa-f0-9]{24}$")


class LoginError(ValueError):
    pass


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _allowed(user: User) -> bool:
    return user.tg_id > 0 and (not user.is_banned or users.ban_until_passed(user))


async def create(
    session: AsyncSession,
    *,
    browser_secret: str,
    site_host: str,
) -> tuple[TelegramLoginChallenge, str]:
    now = int(time.time())
    browser_hash = _digest(browser_secret)
    # Invalidate all codes for this browser, including ones created from a
    # second tab that still carries a stale challenge id in its signed cookie.
    await session.execute(
        update(TelegramLoginChallenge)
        .where(
            TelegramLoginChallenge.browser_hash == browser_hash,
            TelegramLoginChallenge.status.in_(("pending", "claimed", "approved")),
        )
        .values(status="denied")
    )
    # Keep a short audit window without accumulating expired secrets forever.
    await session.execute(
        delete(TelegramLoginChallenge).where(TelegramLoginChallenge.expires_at < now - 86400)
    )
    code = secrets.token_hex(12).upper()
    challenge = TelegramLoginChallenge(
        token_hash=_digest(code),
        browser_hash=browser_hash,
        status="pending",
        site_host=site_host[:255],
        created_at=now,
        expires_at=now + TTL_SECONDS,
    )
    session.add(challenge)
    await session.flush()
    return challenge, code


async def claim(session: AsyncSession, code: str, user: User) -> TelegramLoginChallenge:
    if not CODE_RE.fullmatch(code) or not _allowed(user):
        raise LoginError("Код входа недействителен. Получите новый код на сайте.")
    now = int(time.time())
    token_hash = _digest(code.upper())
    # Claim before reading, so simultaneous /start messages cannot bind a code
    # to two Telegram accounts, including on SQLite with separate processes.
    await session.execute(
        update(TelegramLoginChallenge)
        .where(
            TelegramLoginChallenge.token_hash == token_hash,
            TelegramLoginChallenge.status == "pending",
            TelegramLoginChallenge.expires_at > now,
        )
        .values(status="claimed", user_id=user.id)
        .execution_options(synchronize_session=False)
    )
    challenge = await session.scalar(
        select(TelegramLoginChallenge)
        .where(TelegramLoginChallenge.token_hash == token_hash)
        .execution_options(populate_existing=True)
    )
    if (
        challenge is None
        or challenge.status != "claimed"
        or challenge.user_id != user.id
        or challenge.expires_at <= now
    ):
        raise LoginError("Код истёк или уже использован. Получите новый код на сайте.")
    return challenge


async def decide(
    session: AsyncSession, challenge_id: int, user: User, *, approve: bool
) -> None:
    if not _allowed(user):
        raise LoginError("Вход для этого аккаунта недоступен.")
    result = await session.execute(
        update(TelegramLoginChallenge)
        .where(
            TelegramLoginChallenge.id == challenge_id,
            TelegramLoginChallenge.user_id == user.id,
            TelegramLoginChallenge.status == "claimed",
            TelegramLoginChallenge.expires_at > int(time.time()),
        )
        .values(status="approved" if approve else "denied")
    )
    if result.rowcount != 1:
        raise LoginError("Этот запрос уже закрыт или срок кода истёк.")


async def status(session: AsyncSession, challenge_id: int, browser_secret: str) -> str:
    challenge = await session.get(TelegramLoginChallenge, challenge_id, populate_existing=True)
    if challenge is None or not hmac.compare_digest(challenge.browser_hash, _digest(browser_secret)):
        raise LoginError("Запрос входа не найден. Получите новый код.")
    if challenge.status in ("denied", "consumed"):
        return "denied" if challenge.status == "denied" else "expired"
    if challenge.expires_at <= int(time.time()):
        return "expired"
    return challenge.status


async def cancel(session: AsyncSession, challenge_id: int, browser_secret: str) -> None:
    await session.execute(
        update(TelegramLoginChallenge)
        .where(
            TelegramLoginChallenge.id == challenge_id,
            TelegramLoginChallenge.browser_hash == _digest(browser_secret),
            TelegramLoginChallenge.status.in_(("pending", "claimed", "approved")),
        )
        .values(status="denied")
    )


async def consume(session: AsyncSession, challenge_id: int, browser_secret: str) -> User:
    result = await session.execute(
        update(TelegramLoginChallenge)
        .where(
            TelegramLoginChallenge.id == challenge_id,
            TelegramLoginChallenge.browser_hash == _digest(browser_secret),
            TelegramLoginChallenge.status == "approved",
            TelegramLoginChallenge.expires_at > int(time.time()),
        )
        .values(status="consumed")
        .returning(TelegramLoginChallenge.user_id)
        .execution_options(synchronize_session=False)
    )
    user_id = result.scalar_one_or_none()
    if user_id is None:
        raise LoginError("Код истёк, уже использован или вход ещё не подтверждён.")
    user = await session.get(User, user_id, populate_existing=True)
    if user is None or not _allowed(user):
        raise LoginError("Вход для этого аккаунта недоступен.")
    await users.unban_if_expired(session, user)
    user.auth_provider = "telegram"
    user.auth_subject = str(user.tg_id)
    return user
