"""Read-only TON mainnet payments via TonAPI's indexed blockchain transactions.

No private keys or external signing service. Only incoming, successful native
Toncoin transfers with the exact text comment are eligible for a payment.
Primary API: https://docs.tonapi.io/tonapi/rest-api/blockchain
"""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import re
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode

import httpx

from app.config import settings
from app.integrations.pay import PayError

NANO = Decimal(1_000_000_000)


def raw_address(address: str) -> str:
    """Validate mainnet friendly address (including CRC) or raw 0:/-1: address."""
    value = address.strip()
    if re.fullmatch(r"(?:0|-1):[a-fA-F0-9]{64}", value):
        return value.lower()
    try:
        if len(value) != 48:
            raise ValueError("wrong address length")
        data = base64.b64decode(value.translate(str.maketrans("-_", "+/")), validate=True)
        if len(data) != 36 or data[0] not in (0x11, 0x51):
            raise ValueError("not a mainnet wallet")
        if binascii.crc_hqx(data[:34], 0).to_bytes(2, "big") != data[34:]:
            raise ValueError("invalid checksum")
        workchain = int.from_bytes(data[1:2], "big", signed=True)
        if workchain not in (0, -1):
            raise ValueError("unsupported workchain")
        return f"{workchain}:{data[2:34].hex()}"
    except (ValueError, binascii.Error) as exc:
        raise ValueError("Некорректный адрес кошелька основной сети TON.") from exc


def transfer_url(wallet: str, amount_nano: int, comment: str) -> str:
    raw_address(wallet)
    return f"ton://transfer/{wallet}?{urlencode({'amount': amount_nano, 'text': comment})}"


def positive_decimal(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value).replace(",", "."))
        return number if number.is_finite() and number > 0 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


async def _get(path: str, params: dict | None = None) -> dict:
    headers = {"Accept": "application/json"}
    if settings.ton_api_key.strip():
        headers["Authorization"] = f"Bearer {settings.ton_api_key.strip()}"
    try:
        async with httpx.AsyncClient(
            base_url=settings.ton_api_base.rstrip("/"),
            headers=headers, timeout=settings.pay_timeout,
            proxy=settings.pay_proxy,
        ) as client:
            response = await client.get(path, params=params)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("expected JSON object")
            return data
    except (httpx.HTTPError, ValueError) as exc:
        raise PayError("TON: сервис проверки сети временно недоступен.") from exc


async def rub_rate() -> Decimal:
    data = await _get("/v2/rates", {"tokens": "ton", "currencies": "rub"})
    rate = positive_decimal(data.get("rates", {}).get("TON", {}).get("prices", {}).get("RUB"))
    if rate is None:
        raise PayError("TON: сервис не вернул курс TON/RUB.")
    return rate


def matching_transfer(
    transaction: dict, *, wallet: str, comment: str, amount_nano: int,
    since: int, until: int,
) -> bool:
    """Fail closed on missing fields, wrong recipient, bounce, amount or comment."""
    try:
        if transaction.get("success") is not True or transaction.get("aborted") is not False:
            return False
        stamp = int(transaction["utime"])
        if not since <= stamp <= until or not re.fullmatch(r"[a-fA-F0-9]{64}", transaction["hash"]):
            return False
        msg = transaction["in_msg"]
        if msg.get("msg_type") != "int_msg" or msg.get("bounced") is not False:
            return False
        if raw_address(msg["destination"]["address"]) != raw_address(wallet):
            return False
        if raw_address(transaction["account"]["address"]) != raw_address(wallet):
            return False
        return (
            int(msg["value"]) >= amount_nano
            and msg.get("decoded_op_name") == "text_comment"
            and msg.get("decoded_body", {}).get("text") == comment
        )
    except (KeyError, TypeError, ValueError):
        return False


async def find_transfer(
    *, wallet: str, comment: str, amount_nano: int,
    since: dt.datetime, until: dt.datetime,
) -> dict | None:
    """Walk newest to oldest. Never expire an invoice after an incomplete scan."""
    address = raw_address(wallet)
    start = int(since.replace(tzinfo=since.tzinfo or dt.UTC).timestamp())
    end = int(until.replace(tzinfo=until.tzinfo or dt.UTC).timestamp())
    before: int | None = None
    for _ in range(20):
        params: dict[str, Any] = {"limit": 100}
        if before is not None:
            params["before_lt"] = before
        data = await _get(f"/v2/blockchain/accounts/{address}/transactions", params)
        transactions = data.get("transactions")
        if not isinstance(transactions, list):
            raise PayError("TON: неполный ответ сервиса проверки сети.")
        for transaction in transactions:
            if matching_transfer(transaction, wallet=address, comment=comment,
                                 amount_nano=amount_nano, since=start, until=end):
                return transaction
        if not transactions or len(transactions) < 100:
            return None
        try:
            oldest = min(int(item["utime"]) for item in transactions)
            next_before = min(int(item["lt"]) for item in transactions)
        except (KeyError, TypeError, ValueError) as exc:
            raise PayError("TON: не удалось прочитать историю переводов.") from exc
        if oldest < start:
            return None
        if before is not None and next_before >= before:
            raise PayError("TON: сервис не отдал следующую страницу переводов.")
        before = next_before
    raise PayError("TON: история слишком большая, проверка будет повторена позже.")
