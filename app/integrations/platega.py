"""Platega payment forms, verified against the official API documentation.

Source index: https://docs.platega.io/llms.txt (links to docs.platega.com).
Current API host: https://api.payplatform.cc. Creation uses
POST /transaction/process; status uses GET /transaction/{id}.

The API's /transaction/{id}/cancel operation REFUNDS a completed payment. It
must never be used to dismiss an unpaid invoice; no such operation is exposed
by this client. Payment confirmation comes only from authenticated status GETs.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

import httpx

from app.config import settings
from app.integrations.pay import PayApiError, PayClient, PayError, PayHTTPError

STATUS_MAP = {
    "PENDING": "pending",
    "CONFIRMED": "paid",
    "CANCELED": "cancelled",
    "CHARGEBACKED": "refunded",
    "PARTIALLY_REFUNDED": "refunded",
    "DISPUTED": "pending",
}
METHODS = frozenset({2, 3, 5, 11, 12, 14})  # fiat only; 13 is cryptocurrency


def _uuid(value: Any) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise PayError("Platega: неверный идентификатор транзакции") from exc


def _amount(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise PayError("Platega: неверная сумма платежа") from exc
    if not number.is_finite() or number <= 0 or number > Decimal("1000000000"):
        raise PayError("Platega: неверная сумма платежа")
    if number != number.quantize(Decimal("0.01")):
        raise PayError("Platega: неверная сумма платежа")
    return number


def _expiry(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(\d{1,3}):(\d{2}):(\d{2})", value)
    if not match:
        return None
    hours, minutes, seconds = (int(part) for part in match.groups())
    if minutes >= 60 or seconds >= 60:
        return None
    return hours * 3600 + minutes * 60 + seconds


class Platega(PayClient):
    provider = "Platega"
    auth_header = "X-Secret"

    def __init__(
        self,
        merchant_id: str | None = None,
        secret: str | None = None,
        *,
        base_url: str | None = None,
        payment_method: int | None = None,
        timeout: float | None = None,
        proxy: str | None = None,
        max_retries: int = 1,
    ) -> None:
        self.merchant_id = (settings.platega_merchant_id if merchant_id is None else merchant_id).strip()
        self.payment_method = (
            getattr(settings, "platega_payment_method", 2) if payment_method is None else payment_method
        )
        super().__init__(
            settings.platega_secret if secret is None else secret,
            base_url=base_url or settings.platega_api_base,
            timeout=timeout,
            proxy=proxy,
            max_retries=max_retries,
        )
        self._client.headers["X-MerchantId"] = self.merchant_id

    @property
    def ready(self) -> bool:
        return bool(self.token and self.merchant_id and self.payment_method in METHODS)

    def unwrap(self, data: Any, response: httpx.Response) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise PayHTTPError(self.provider, response.status_code, data, str(response.url))
        if response.is_success and not data.get("code"):
            return data
        raise PayApiError(
            self.provider,
            str(data.get("message") or "Платёжный сервис отклонил запрос"),
            code=data.get("code"),
            status=response.status_code,
        )

    def _normalize(
        self,
        data: dict[str, Any],
        *,
        expected_id: str | None = None,
        expected_amount: Decimal | None = None,
        sent_payload: str | None = None,
    ) -> dict[str, Any]:
        invoice_id = _uuid(data.get("id") or data.get("transactionId"))
        if expected_id and invoice_id != expected_id:
            raise PayError("Platega: ответ относится к другому платежу")
        merchant_id = data.get("merchantId") or data.get("mechantId")
        if not isinstance(merchant_id, str) or merchant_id.lower() != self.merchant_id.lower():
            raise PayError("Platega: ответ относится к другому магазину")

        details = data.get("paymentDetails")
        if isinstance(details, dict):
            amount, currency = _amount(details.get("amount")), str(details.get("currency") or "").upper()
        elif isinstance(details, str) and len(details.split()) == 2:
            value, currency = details.split()
            amount, currency = _amount(value), currency.upper()
        else:
            raise PayError("Platega: в ответе отсутствует сумма платежа")
        if currency != "RUB" or (expected_amount is not None and amount != expected_amount):
            raise PayError("Platega: сумма или валюта платежа не совпадает")

        status = STATUS_MAP.get(str(data.get("status") or "").upper())
        if status is None:
            raise PayError("Platega: неизвестный статус платежа")
        payload = data.get("payload", sent_payload)
        if not isinstance(payload, str) or not payload:
            raise PayError("Platega: в ответе отсутствует назначение платежа")
        url = data.get("redirect") or data.get("url")
        if url is not None:
            parsed = urlparse(str(url))
            if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
                raise PayError("Platega: неверная ссылка оплаты")
        return {
            "id": invoice_id,
            "url": str(url) if url else None,
            "status": status,
            "amount": format(amount, "f"),
            "currency": currency,
            "payload": payload,
            "merchant_id": merchant_id,
            "expires_in": _expiry(data.get("expiresIn")),
            "raw": data,
        }

    async def create_invoice(
        self,
        *,
        amount: Decimal,
        description: str,
        payload: str,
        expires_in: int | None = None,
        user_email: str,
        user_id: str,
        user_name: str | None = None,
        payment_method: int | None = None,
    ) -> dict[str, Any]:
        """Create one RUB form; the provider controls the actual invoice TTL.

        `expires_in` is accepted for parity with other clients; Platega has no
        documented TTL request field. Use the returned `expires_in` instead.
        """
        if not self.ready:
            raise PayError("Platega: задайте MerchantId, API-ключ и способ оплаты")
        method = self.payment_method if payment_method is None else payment_method
        if method not in METHODS:
            raise PayError("Platega: этот способ оплаты недоступен на сайте")
        value = _amount(amount)
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", user_email) or not str(user_id).strip():
            raise PayError("Platega: укажите постоянный идентификатор покупателя")
        if not payload or len(payload) > 1000:
            raise PayError("Platega: неверное назначение платежа")
        callback = f"{settings.web_base_url.rstrip('/')}/topup"
        metadata = {"user_email": user_email, "userId": str(user_id)}
        if user_name:
            metadata["userName"] = user_name[:128]
        data = await self.request("POST", "/transaction/process", json={
            "paymentMethod": method,
            "paymentDetails": {"amount": float(value), "currency": "RUB"},
            "description": description[:1000],
            "return": callback,
            "failedUrl": callback,
            "payload": payload,
            "orderId": payload,
            "metadata": metadata,
        })
        invoice = self._normalize(data, expected_amount=value, sent_payload=payload)
        if not invoice["url"]:
            raise PayError("Platega: платёжный сервис не прислал ссылку оплаты")
        return invoice

    async def get_invoice(self, invoice_id: str) -> dict[str, Any] | None:
        if not self.ready:
            raise PayError("Platega: задайте MerchantId, API-ключ и способ оплаты")
        invoice_id = _uuid(invoice_id)
        try:
            data = await self.request("GET", f"/transaction/{invoice_id}")
        except PayApiError as exc:
            if exc.status == 404:
                return None
            raise
        return self._normalize(data, expected_id=invoice_id)

    async def cancel_invoice(self, invoice_id: str) -> bool:
        """Unpaid forms cannot be withdrawn through the documented API."""
        return False


_platega: Platega | None = None


def get_platega() -> Platega:
    global _platega
    if _platega is None:
        _platega = Platega()
    return _platega


async def close_platega() -> None:
    global _platega
    if _platega is not None:
        await _platega.aclose()
        _platega = None
