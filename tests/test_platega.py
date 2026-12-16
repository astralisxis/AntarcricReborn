"""Platega uses authenticated status reads, never client redirects as proof."""

from __future__ import annotations

import copy
import json
import os
import unittest
from decimal import Decimal
from unittest.mock import patch

import httpx

with patch.dict(os.environ, {"ENV": "local", "DATABASE_URL": "sqlite+aiosqlite:///:memory:"}):
    from app.integrations.pay import PayApiError, PayError
    from app.integrations.platega import Platega

MERCHANT_ID = "29ef6fa6-0d2b-466c-9604-0363a30436cc"
INVOICE_ID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
OTHER_ID = "3fa85f64-5717-4562-b3fc-2c963f66afa7"


class PlategaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.response = {
            "transactionId": INVOICE_ID,
            "merchantId": MERCHANT_ID,
            "status": "PENDING",
            "paymentDetails": "123.45 RUB",
            "redirect": "https://form.example/pay?id=provider-generated",
            "expiresIn": "00:15:00",
        }
        self.response_status = 200

        def handle(request):
            self.requests.append(request)
            return httpx.Response(self.response_status, json=self.response)

        self.client = Platega(MERCHANT_ID, "test-only-secret", max_retries=1)
        original = self.client._client
        self.client._client = httpx.AsyncClient(
            base_url="https://api.payplatform.cc",
            headers=dict(original.headers),
            transport=httpx.MockTransport(handle),
        )
        await original.aclose()

    async def asyncTearDown(self):
        await self.client.aclose()

    async def create(self, **extra):
        params = dict(amount=Decimal("123.45"), description="Пополнение", payload="topup:17", expires_in=1800,
                      user_email="123456789@telegram.org", user_id="123456789")
        params.update(extra)
        return await self.client.create_invoice(**params)

    def paid_response(self):
        return {"id": INVOICE_ID, "mechantId": MERCHANT_ID, "status": "CONFIRMED",
                "paymentDetails": {"amount": 123.45, "currency": "RUB"},
                "payload": "topup:17", "expiresIn": "00:15:00"}

    async def test_create_auth_headers_metadata_and_provider_url_are_preserved(self):
        invoice = await self.create()
        request = self.requests[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.path, "/transaction/process")
        self.assertEqual(request.headers["X-MerchantId"], MERCHANT_ID)
        self.assertEqual(request.headers["X-Secret"], "test-only-secret")
        body = json.loads(request.content)
        self.assertEqual(body["paymentMethod"], 2)
        self.assertEqual(body["paymentDetails"], {"amount": 123.45, "currency": "RUB"})
        self.assertEqual(body["metadata"], {"user_email": "123456789@telegram.org", "userId": "123456789"})
        self.assertEqual(body["orderId"], "topup:17")
        self.assertNotIn("id", body)
        self.assertNotIn("expiresIn", body)
        self.assertEqual(invoice["url"], self.response["redirect"])
        self.assertEqual(invoice["amount"], "123.45")
        self.assertEqual(invoice["payload"], "topup:17")
        self.assertEqual(invoice["expires_in"], 900)

    async def test_get_confirms_only_documented_status_for_exact_invoice_and_merchant(self):
        self.response = self.paid_response()
        invoice = await self.client.get_invoice(INVOICE_ID)
        self.assertEqual(invoice["status"], "paid")
        self.assertEqual(invoice["id"], INVOICE_ID)
        self.assertEqual(invoice["merchant_id"], MERCHANT_ID)
        self.assertEqual(self.requests[0].url.path, f"/transaction/{INVOICE_ID}")
        self.assertEqual(invoice["raw"], self.response)

    async def test_explicit_card_method_and_unsupported_crypto_method(self):
        await self.create(payment_method=11)
        self.assertEqual(json.loads(self.requests[0].content)["paymentMethod"], 11)
        with self.assertRaises(PayError):
            await self.create(payment_method=13)
        self.assertEqual(len(self.requests), 1)

    async def test_malformed_or_unrelated_confirmations_are_rejected(self):
        valid = self.paid_response()
        variants = [dict(valid, id=OTHER_ID), dict(valid, mechantId=OTHER_ID),
                    dict(valid, paymentDetails={"amount": 123.45, "currency": "USD"}),
                    dict(valid, paymentDetails={"amount": "NaN", "currency": "RUB"}),
                    dict(valid, paymentDetails={"amount": 123.451, "currency": "RUB"}),
                    dict(valid, payload=""), dict(valid, status="success")]
        absent_merchant = copy.deepcopy(valid)
        del absent_merchant["mechantId"]
        variants.append(absent_merchant)
        for variant in variants:
            with self.subTest(variant=variant):
                self.response = variant
                with self.assertRaises(PayError):
                    await self.client.get_invoice(INVOICE_ID)

    async def test_refunded_cancelled_and_pending_are_never_paid(self):
        for status, normalized in (("CHARGEBACKED", "refunded"), ("CANCELED", "cancelled"), ("PENDING", "pending"),
                                   ("PARTIALLY_REFUNDED", "refunded"), ("DISPUTED", "pending")):
            with self.subTest(status=status):
                self.response = dict(self.paid_response(), status=status)
                self.assertEqual((await self.client.get_invoice(INVOICE_ID))["status"], normalized)

    async def test_invalid_creation_response_and_amount_do_not_produce_invoice(self):
        valid = copy.deepcopy(self.response)
        for bad_url in ("http://form.example/pay", "javascript:alert(1)", "https://user:pass@form.example"):
            self.response = dict(valid, redirect=bad_url)
            with self.subTest(url=bad_url), self.assertRaises(PayError):
                await self.create()
        self.response = dict(valid, paymentDetails="1 RUB")
        with self.assertRaises(PayError):
            await self.create()
        count = len(self.requests)
        for amount in (Decimal("0"), Decimal("-1"), Decimal("NaN"), Decimal("Infinity"), Decimal("1.001")):
            with self.subTest(amount=amount), self.assertRaises(PayError):
                await self.create(amount=amount)
        self.assertEqual(len(self.requests), count)

    async def test_credentials_bad_ids_and_metadata_fail_before_network(self):
        with self.assertRaises(PayError):
            await self.client.get_invoice("../../other")
        with self.assertRaises(PayError):
            await self.create(user_email="missing-domain")
        self.client.merchant_id = ""
        with self.assertRaises(PayError):
            await self.create()
        self.assertFalse(self.requests)

    async def test_api_errors_and_missing_invoice(self):
        self.response = {"code": "Common:NF_0001", "message": "Transaction not found."}
        self.response_status = 404
        self.assertIsNone(await self.client.get_invoice(INVOICE_ID))
        self.response_status = 401
        with self.assertRaises(PayApiError) as raised:
            await self.client.get_invoice(INVOICE_ID)
        self.assertEqual(raised.exception.status, 401)

    async def test_unpaid_cancellation_never_calls_refund_api(self):
        self.assertFalse(await self.client.cancel_invoice(INVOICE_ID))
        self.assertFalse(self.requests)


if __name__ == "__main__":
    unittest.main()
