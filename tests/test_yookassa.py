"""Real provider client against a fake aiohttp transport; never public services."""

import unittest
from unittest.mock import AsyncMock, patch

import aiohttp

from scentory.config import ConfigurationError, Settings
from scentory.yookassa import ProviderError, YooKassaClient


class Response:
    def __init__(self, data, status=200):
        self.data, self.status = data, status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def json(self):
        return self.data


class ProviderClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_wire_contract_auth_fixed_url_idempotence_and_exact_decimal(self):
        client = YooKassaClient("100500", "test_synthetic")
        calls, sessions = [], []

        class Session:
            def __init__(self, **kwargs):
                sessions.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def request(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                return Response({"id": "synthetic"})

        with patch("scentory.yookassa.aiohttp.ClientSession", Session):
            await client.create_refund("payment-id", 1550001, "stable-key")
            await client.get_payment("payment-id")
            await client.get_refund("refund-id")
        method, url, args = calls[0]
        self.assertEqual((method, url), ("POST", "https://api.yookassa.ru/v3/refunds"))
        self.assertEqual(args["json"], {"payment_id": "payment-id", "amount": {
            "value": "15500.01", "currency": "RUB"}})
        self.assertEqual(args["headers"], {"Idempotence-Key": "stable-key"})
        self.assertIs(args["allow_redirects"], False)
        self.assertEqual(sessions[0]["auth"], aiohttp.BasicAuth("100500", "test_synthetic"))
        self.assertEqual(calls[1][1], "https://api.yookassa.ru/v3/payments/payment-id")
        self.assertEqual(calls[2][1], "https://api.yookassa.ru/v3/refunds/refund-id")
        self.assertNotIn("test_synthetic", str(calls))

    async def test_pagination_filters_by_payment_and_follows_all_pages(self):
        client = YooKassaClient("100500", "test_synthetic")
        client._request = AsyncMock(side_effect=[
            {"type": "list", "items": [{"id": "old"}], "next_cursor": "cursor-2"},
            {"type": "list", "items": [{"id": "new"}]},
        ])
        self.assertEqual(await client.list_refunds("payment-id"), [{"id": "old"}, {"id": "new"}])
        self.assertEqual(client._request.await_args_list[0].kwargs["params"],
                         {"payment_id": "payment-id", "limit": "100"})
        self.assertEqual(client._request.await_args_list[1].kwargs["params"]["cursor"], "cursor-2")

    async def test_incomplete_or_looping_list_never_means_no_refunds(self):
        client = YooKassaClient("100500", "test_synthetic")
        for data in ({}, {"type": "list", "items": None},
                     {"type": "list", "items": [], "next_cursor": "repeat"}):
            client._request = AsyncMock(return_value=data)
            with self.assertRaises(ProviderError):
                await client.list_refunds("payment-id")

    async def test_non_200_and_transport_failure_are_sanitized(self):
        class Session:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def request(self, *args, **kwargs):
                return Response({"error": "sensitive-provider-body"}, status)

        client = YooKassaClient("100500", "test_synthetic")
        with patch("scentory.yookassa.aiohttp.ClientSession", Session):
            for status in (400, 401, 403, 404, 500, 302):
                with self.assertRaises(ProviderError) as caught:
                    await client.get_payment("payment-id")
                self.assertEqual(str(caught.exception), "")
        with patch("scentory.yookassa.aiohttp.ClientSession",
                   side_effect=aiohttp.ClientConnectionError("sensitive-url")):
            with self.assertRaises(ProviderError) as caught:
                await client.get_payment("payment-id")
            self.assertEqual(str(caught.exception), "")

    def test_only_paired_test_credentials_and_safe_settings_repr(self):
        from pathlib import Path

        for data in ({"yookassa_shop_id": "100500"}, {"yookassa_secret_key": "test_synthetic"},
                     {"yookassa_shop_id": "wrong", "yookassa_secret_key": "test_synthetic"},
                     {"yookassa_shop_id": "100500", "yookassa_secret_key": "live_secret"}):
            with self.assertRaises(ConfigurationError):
                Settings("token", frozenset(), Path("unused"), **data)
        settings = Settings("token", frozenset(), Path("unused"),
                            yookassa_shop_id="100500", yookassa_secret_key="test_synthetic")
        self.assertNotIn("test_synthetic", repr(settings))
