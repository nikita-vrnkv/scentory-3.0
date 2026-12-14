"""Small server-only client for the official v3 API. Never expose response bodies."""

import re
from urllib.parse import quote

import aiohttp


class ProviderError(Exception):
    pass


class ProviderMismatch(Exception):
    pass


def amount_value(kopecks):
    return f"{kopecks // 100}.{kopecks % 100:02d}"


def matches_amount(value, kopecks):
    if not isinstance(value, dict) or value.get("currency") != "RUB":
        return False
    amount = value.get("value")
    if not isinstance(amount, str) or not re.fullmatch(r"[0-9]{1,16}\.[0-9]{2}", amount):
        return False
    rubles, pennies = amount.split(".")
    return int(rubles) * 100 + int(pennies) == kopecks


class YooKassaClient:
    def __init__(self, shop_id, secret_key):
        self.shop_id = shop_id
        self._auth = aiohttp.BasicAuth(shop_id, secret_key)

    async def _request(self, method, path, **kwargs):
        try:
            async with aiohttp.ClientSession(
                auth=self._auth, timeout=aiohttp.ClientTimeout(total=12),
                raise_for_status=False,
            ) as session:
                async with session.request(
                    method, "https://api.yookassa.ru/v3/" + path, allow_redirects=False, **kwargs
                ) as response:
                    if response.status != 200:
                        raise ProviderError()
                    data = await response.json()
                    if not isinstance(data, dict):
                        raise ProviderError()
                    return data
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise ProviderError() from None

    async def get_payment(self, payment_id):
        return await self._request("GET", "payments/" + quote(payment_id, safe=""))

    async def get_refund(self, refund_id):
        return await self._request("GET", "refunds/" + quote(refund_id, safe=""))

    async def list_refunds(self, payment_id):
        items, seen, cursor = [], set(), None
        # Incomplete/broken pagination must never be interpreted as an empty list.
        for _ in range(100):
            params = {"payment_id": payment_id, "limit": "100"}
            if cursor:
                params["cursor"] = cursor
            page = await self._request("GET", "refunds", params=params)
            if page.get("type") != "list" or not isinstance(page.get("items"), list):
                raise ProviderError()
            items.extend(page["items"])
            cursor = page.get("next_cursor")
            if cursor is None:
                return items
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise ProviderError()
            seen.add(cursor)
        raise ProviderError()

    async def create_refund(self, payment_id, amount, key):
        return await self._request(
            "POST", "refunds", headers={"Idempotence-Key": key},
            json={"payment_id": payment_id, "amount": {
                "value": amount_value(amount), "currency": "RUB"}},
        )
