"""Сумма в рублях → Stars / TON / одноразовый переход к оплате на сайте.

Сумма хранится в callback_data, платёж и реквизиты — в базе. Поэтому кнопки
счёта работают после перезапуска бота. Stars принимает отдельный платёжный бот;
TON переводится на кошелёк с уникальным комментарием.
"""

from __future__ import annotations

import logging
import re
from contextlib import suppress
from io import BytesIO
from decimal import Decimal

import qrcode

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, InputMediaPhoto,
    LabeledPrice, Message, PreCheckoutQuery,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import assets, common, keyboards, texts
from app.config import settings
from app.enums import PROVIDER_TITLES, LogSection, PaymentStatus
from app.integrations.pay import PayError
from app.models import Payment, User
from app.money import fmt_money, parse_rub, rub_to_kop
from app.services import payments, topup_login
from app.services.events import log_event

log = logging.getLogger("bot.topup")

router = Router(name="topup")

# «500», «500 р», «1 500,50 ₽» — сообщение, которое может быть только суммой.
# Значение достаём первой группой: money.parse_rub про «руб» не знает.
AMOUNT_RE = re.compile(
    r"^\s*(\d[\d\s.,]{0,12}?)\s*(?:р|руб\.?|рубл\w*|₽)?\s*$", re.IGNORECASE
)


class TopupStates(StatesGroup):
    amount = State()


# --------------------------------------------------------------------------- #
#  Экран суммы
# --------------------------------------------------------------------------- #
async def _root_screen(
    session: AsyncSession, user: User
) -> tuple[str, InlineKeyboardMarkup | None]:
    low, high = await payments.limits(session)
    text = texts.topup_root(balance=user.balance, minimum=low, maximum=high)
    return text, None


@router.message(F.text.in_(keyboards.BTN_ALIASES[keyboards.BTN_TOPUP]))
async def open_topup(
    message: Message, session: AsyncSession, user: User, state: FSMContext
) -> None:
    await log_event(LogSection.PAYMENT, "open", user_id=user.id, session=session)

    if user.restrict_topup:
        await state.clear()
        await common.answer(message, texts.TOPUP_RESTRICTED)
        return
    await state.set_state(TopupStates.amount)
    text, keyboard = await _root_screen(session, user)
    await session.commit()
    await common.answer_photo(message, assets.TOPUP, text, keyboard)


@router.callback_query(F.data == "tp:root")
async def back_to_root(
    cb: CallbackQuery, session: AsyncSession, user: User, state: FSMContext
) -> None:
    if user.restrict_topup:
        await state.clear()
        await common.edit(cb, texts.TOPUP_RESTRICTED, remove_photo=True)
        return
    await state.set_state(TopupStates.amount)
    text, keyboard = await _root_screen(session, user)
    await common.edit(cb, text, keyboard)


@router.message(TopupStates.amount, F.text)
async def enter_amount(
    message: Message, session: AsyncSession, user: User, state: FSMContext
) -> None:
    """Сумма из сообщения, когда бот её ждёт.

    Кнопки главного меню и команды сюда не доходят — состояние снимает
    StateResetMiddleware до хендлеров.
    """
    await _take_amount(message, session, user, state, expected=True)


@router.message(StateFilter(None), F.text.regexp(AMOUNT_RE))
async def loose_amount(
    message: Message, session: AsyncSession, user: User, state: FSMContext
) -> None:
    """Сумма, присланная без ожидания: «500» в любой момент — это пополнение.

    Состояние живёт в памяти процесса и снимается после первого же экрана, а
    человек пишет сумму когда захочет: после быстрой кнопки, после счёта, после
    перезапуска бота. Раньше такое сообщение уезжало в «не понял» — то есть своя
    сумма работала только в первые секунды после «Пополнить баланс».

    Фильтр по состоянию обязателен: иначе число перебьёт ввод отзыва.
    """
    await _take_amount(message, session, user, state, expected=False)


async def _take_amount(
    message: Message,
    session: AsyncSession,
    user: User,
    state: FSMContext,
    *,
    expected: bool,
) -> None:
    """Разобрать сумму и показать способы оплаты."""
    if user.restrict_topup:
        await state.clear()
        await common.answer(message, texts.TOPUP_RESTRICTED)
        return

    low, high = await payments.limits(session)
    raw = (message.text or "").strip()
    match = AMOUNT_RE.match(raw)
    amount = parse_rub(match.group(1) if match else raw)
    if amount is None or amount < low or amount > high:
        # Ждём исправленную сумму: следующее число разберёт этот же хендлер.
        await state.set_state(TopupStates.amount)
        note = texts.topup_bad_amount(minimum=low, maximum=high)
        if expected:
            await common.answer(message, note)
            return
        # Сумму прислали сами, границ человек мог не знать — показываем весь экран.
        text, keyboard = await _root_screen(session, user)
        await common.answer(message, f"{note}\n\n{text}", keyboard)
        return

    await state.clear()
    text, keyboard = await _methods_screen(session, user, amount)
    await common.answer(message, text, keyboard)


@router.callback_query(F.data.startswith("tp:a:"))
async def quick_amount(cb: CallbackQuery, session: AsyncSession, user: User, state: FSMContext) -> None:
    if user.restrict_topup:
        await common.answer_callback(cb, texts.TOPUP_RESTRICTED, show_alert=True)
        return
    amount = _tail_int(cb.data)
    low, high = await payments.limits(session)
    if amount is None or amount < low or amount > high:
        await common.answer_callback(cb, "Сумма больше не подходит", show_alert=True)
        return
    await state.clear()
    text, keyboard = await _methods_screen(session, user, amount)
    await common.edit(cb, text, keyboard)


# --------------------------------------------------------------------------- #
#  Экран способов
# --------------------------------------------------------------------------- #
async def _methods_screen(
    session: AsyncSession, user: User, amount: int
) -> tuple[str, InlineKeyboardMarkup | None]:
    ways = await payments.methods(session, channel="bot")
    hints = [f"{m.title} — {m.hint}" for m in ways if m.hint]
    site_url = await topup_login.create(session, user, amount)
    # The link must be redeemable as soon as Telegram displays it. Release the
    # SQLite writer before sending a message or uploading an image.
    await session.commit()
    return (
        texts.topup_methods(amount=amount, hints=hints),
        keyboards.topup_methods(
            [("stars", "⭐ Оплатить звёздами Telegram"), ("ton", "💎 Оплатить TON (Gram)")],
            amount, site_url=site_url,
        ),
    )


@router.callback_query(F.data.startswith("tp:p:"))
async def pick_method(
    cb: CallbackQuery, session: AsyncSession, user: User, state: FSMContext
) -> None:
    provider, amount = _method_args(cb.data)
    if provider is None or amount is None:
        await common.answer_callback(cb)
        return
    if provider not in {"stars", "ton"}:
        await common.answer_callback(cb, "Этот способ оплаты доступен только на сайте. Введите сумму заново.", show_alert=True)
        return
    low, high = await payments.limits(session)
    if not low <= amount <= high:
        await state.set_state(TopupStates.amount)
        text, keyboard = await _root_screen(session, user)
        await common.edit(cb, text, keyboard, photo=assets.TOPUP)
        return
    await state.clear()

    # Счёт выставляется через сеть. Сразу закрываем индикатор кнопки, чтобы он
    # не жил до ответа платёжного API и не превращался в просроченный callback.
    await common.answer_callback(cb)
    await common.edit(cb, texts.TOPUP_CREATING, answer=False)

    try:
        payment, calc = await payments.create(session, user, provider, amount, channel="bot")
    except payments.PaymentError as exc:
        if user.restrict_topup:
            await common.edit(cb, texts.TOPUP_RESTRICTED, answer=False)
            return
        text, keyboard = await _methods_screen(session, user, amount)
        await common.edit(cb, f"{texts.esc(exc)}\n\n{text}", keyboard, answer=False)
        return

    # Persist invoice before handing payment instructions to Telegram.
    await session.commit()
    if provider == "stars":
        from app.bot.main import build_bot
        target = None
        try:
            token = settings.stars_bot_token
            if token and (cb.bot is None or token != cb.bot.token):
                target = build_bot(token)
                from app.bot.stars_main import check_identity
                await check_identity(target)
            elif (settings.bot_username.lstrip("@").lower()
                  != settings.stars_bot_username.lstrip("@").lower()) and not token:
                raise payments.PaymentError("Платёжный бот Stars не подключён.")
            invoice_bot = target or cb.bot
            if invoice_bot is None:
                raise payments.PaymentError("Платёжный бот Stars не подключён.")
            url = await invoice_bot.create_invoice_link(
                title="Пополнение баланса",
                description=f"Зачисление {fmt_money(payment.amount)} на баланс Antarctic",
                payload=payments.stars_payload(payment),
                provider_token="", currency="XTR",
                prices=[LabeledPrice(label="Пополнение баланса", amount=int(calc.charge))],
            )
        except (TelegramAPIError, payments.PaymentError, ValueError, RuntimeError):
            payment.status = PaymentStatus.FAILED.value
            await session.commit()
            log.exception("не удалось создать счёт Stars payment=%s", payment.id)
            text, keyboard = await _methods_screen(session, user, amount)
            await common.edit(cb, "Не удалось создать счёт Stars. Попробуйте ещё раз.\n\n" + text,
                              keyboard, answer=False)
            return
        finally:
            if target is not None:
                await target.session.close()
        payment.invoice_url = url
        await session.commit()
        await common.edit(
            cb,
            texts.topup_stars_invoice(amount=payment.amount, charge=calc.charge_text,
                                     bot_username=settings.stars_bot_username),
            keyboards.topup_invoice(payment.id, url), answer=False, remove_photo=True,
        )
        return

    text, keyboard = await _invoice_screen(session, payment, calc)
    if provider == "ton" and isinstance(cb.message, Message):
        await cb.message.edit_media(
            InputMediaPhoto(media=_ton_qr(payment), caption=text), reply_markup=keyboard,
        )
    else:
        await common.edit(cb, text, keyboard, answer=False)


def _ton_qr(payment: Payment) -> BufferedInputFile:
    """Generate a QR locally; payment details never leave the application."""
    stream = BytesIO()
    qrcode.make(payment.invoice_url).save(stream, format="PNG")
    return BufferedInputFile(stream.getvalue(), filename=f"ton-{payment.id}.png")


async def _invoice_screen(
    session: AsyncSession, payment: Payment, calc: payments.Quote
) -> tuple[str, InlineKeyboardMarkup | None]:
    if payment.provider == "ton":
        invoice = (payment.raw or {})["invoice"]
        return texts.topup_ton_invoice(
            amount=payment.amount, charge=calc.charge_text,
            wallet=invoice["wallet"], comment=invoice["comment"],
            minutes=await payments.invoice_ttl(session) // 60,
        ), keyboards.topup_invoice(payment.id)
    rate = None
    if calc.rate is not None:
        rate = f"1 {calc.asset} ≈ {fmt_money(rub_to_kop(calc.rate))}"
        if calc.markup:
            rate += f", наценка {calc.markup}%"
    text = texts.topup_invoice(
        amount=payment.amount,
        method=PROVIDER_TITLES.get(payment.provider, payment.provider),
        charge=calc.charge_text,
        minutes=await payments.invoice_ttl(session) // 60,
        rate=rate,
    )
    if not payment.invoice_url:
        return text, keyboards.topup_invoice(
            payment.id, allow_cancel=payment.provider != "platega"
            and payment.provider != "platega_card",
        )
    return text, keyboards.topup_invoice(
        payment.id, payment.invoice_url,
        allow_cancel=payment.provider not in {"platega", "platega_card"},
    )


@router.pre_checkout_query()
async def stars_checkout(query: PreCheckoutQuery, session: AsyncSession, user: User) -> None:
    if user.is_banned or user.restrict_topup:
        await query.answer(ok=False, error_message="Пополнение для вашего аккаунта ограничено.")
        return
    try:
        await payments.validate_stars_checkout(
            session, user, query.invoice_payload, query.currency, query.total_amount,
        )
    except payments.PaymentError as exc:
        await query.answer(ok=False, error_message=str(exc)[:250])
        return
    await session.commit()
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def stars_paid(message: Message, session: AsyncSession, user: User) -> None:
    paid = message.successful_payment
    if paid is None:
        return
    item = await payments.complete_stars(
        session, user, paid.invoice_payload, paid.currency,
        paid.total_amount, paid.telegram_payment_charge_id,
    )
    await session.commit()
    if item is not None:
        await common.answer(message, texts.topup_paid(amount=item.amount, balance=item.balance),
                            keyboards.topup_done())
        await announce(message.bot, item, to_payer=False)


# --------------------------------------------------------------------------- #
#  Счёт: проверка и отмена
# --------------------------------------------------------------------------- #
@router.callback_query(F.data.startswith("tp:c:"))
async def check_invoice(cb: CallbackQuery, session: AsyncSession, user: User) -> None:
    payment = await _owned(session, cb.data, user)
    if payment is None:
        await common.answer_callback(cb, "Счёт не найден", show_alert=True)
        return

    if payment.status == PaymentStatus.PAID.value:
        # Опрос успел раньше кнопки — просто показываем итог.
        await session.refresh(user, ["balance"])
        await common.edit(
            cb,
            texts.topup_paid(amount=payment.credited or payment.amount, balance=user.balance),
            keyboards.topup_done(),
            remove_photo=True,
        )
        return
    if payment.status != PaymentStatus.PENDING.value:
        await common.edit(cb, texts.TOPUP_STALE, remove_photo=True)
        return

    await common.answer_callback(cb)
    try:
        credited = await payments.refresh(session, payment)
    except PayError as exc:
        log.warning("проверка счёта %s не удалась: %s", payment.id, exc)
        if payment.provider == "ton":
            await common.answer_callback(cb, "Сервис проверки временно недоступен. Повторите позже.", show_alert=True)
            return
        await common.edit(
            cb,
            "ℹ️ Платёжный сервис не ответил. Попробуйте ещё раз.\n\n"
            + texts.TOPUP_WAIT,
            keyboards.topup_invoice(payment.id),
            answer=False,
        )
        return

    # A Telegram delivery failure must not roll back a verified payment.
    await session.commit()
    if credited is not None:
        await common.edit(
            cb,
            texts.topup_paid(amount=credited.amount, balance=credited.balance),
            keyboards.topup_done(),
            answer=False,
            remove_photo=True,
        )
        # Пригласившему сообщаем сами: фоновая задача этот счёт уже не увидит.
        if cb.bot is not None:
            await announce(cb.bot, credited, to_payer=False)
        return

    if payment.status == PaymentStatus.EXPIRED.value:
        await common.edit(cb, texts.TOPUP_STALE, answer=False, remove_photo=True)
        return
    # Keep TON wallet/comment/amount visible while waiting for confirmation.
    if payment.provider == "ton":
        raw = (payment.raw or {})["quote"]
        calc = payments.Quote(payment.provider, payment.amount, payment.asset,
                              Decimal(raw["charge"]))
        text, keyboard = await _invoice_screen(session, payment, calc)
        await common.edit(cb, text, keyboard, answer=False)
    else:
        await common.edit(cb, texts.TOPUP_WAIT, keyboards.topup_invoice(payment.id), answer=False)


@router.callback_query(F.data.startswith("tp:x:"))
async def cancel_invoice(
    cb: CallbackQuery, session: AsyncSession, user: User, state: FSMContext
) -> None:
    payment = await _owned(session, cb.data, user)
    if payment is None:
        await common.answer_callback(cb, "Счёт не найден", show_alert=True)
        return
    if payment.status != PaymentStatus.PENDING.value:
        await common.edit(cb, texts.TOPUP_STALE)
        return

    await common.answer_callback(cb)
    if not await payments.cancel(session, payment):
        # Не говорим, что счёт отменён, пока провайдер этого не подтвердил:
        # он мог принять оплату прямо перед сетевым сбоем. Pending-счёт
        # останется доступен для фоновой проверки оплаты.
        await common.edit(
            cb,
            "Не удалось подтвердить отмену у платёжного сервиса. "
            "Счёт оставлен активным, попробуйте проверить оплату позже.",
            answer=False,
        )
        return
    await state.set_state(TopupStates.amount)
    text, keyboard = await _root_screen(session, user)
    await common.edit(cb, f"{texts.TOPUP_CANCELLED}\n\n{text}", keyboard, answer=False, photo=assets.TOPUP)


# --------------------------------------------------------------------------- #
#  Уведомления об оплате
# --------------------------------------------------------------------------- #
async def announce(bot: Bot, item: payments.Credited, *, to_payer: bool = True) -> None:
    """Сообщить об оплате плательщику и пригласившему.

    Вызывается из фоновой задачи (там нужны оба сообщения) и из кнопки
    «Проверить оплату» (там плательщик уже видит экран, нужен только реферал).
    Заблокировавший бота клиент — не повод ронять зачисление, поэтому ошибки
    отправки только пишем в лог.
    """
    if to_payer:
        try:
            await bot.send_message(
                item.tg_id,
                texts.topup_paid(amount=item.amount, balance=item.balance),
                reply_markup=keyboards.topup_done(),
            )
        except Exception:
            log.info("не удалось сообщить об оплате tg=%s", item.tg_id)

    if item.ref_tg_id and item.ref_amount:
        with suppress(Exception):
            await bot.send_message(
                item.ref_tg_id,
                texts.topup_referral(amount=item.ref_amount, balance=item.ref_balance),
            )


# --------------------------------------------------------------------------- #
#  Разбор callback_data
# --------------------------------------------------------------------------- #
def _tail_int(data: str | None) -> int | None:
    if not data:
        return None
    tail = data.rsplit(":", 1)[-1]
    return int(tail) if tail.isdigit() and len(tail) < 12 else None


def _method_args(data: str | None) -> tuple[str | None, int | None]:
    """«tp:p:<провайдер>:<копейки>» → (провайдер, сумма)."""
    parts = (data or "").split(":")
    if len(parts) != 4 or not parts[3].isdigit() or len(parts[3]) > 11:
        return None, None
    return parts[2], int(parts[3])


async def _owned(session: AsyncSession, data: str | None, user: User) -> Payment | None:
    """Счёт из callback_data, только свой: id в кнопке можно подделать."""
    payment_id = _tail_int(data)
    if payment_id is None:
        return None
    payment = await session.get(Payment, payment_id)
    if payment is None or payment.user_id != user.id:
        return None
    return payment
