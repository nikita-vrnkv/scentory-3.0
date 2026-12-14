"""Server-side Telegram Mini App authentication; no browser bypass."""

import hmac
import json
import re
from urllib.parse import parse_qsl


class AuthenticationError(ValueError):
    def __init__(self, code: str = "unauthorized"):
        self.code = code


def unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("Duplicate field")
        fields[key] = value
    return fields


def validate_init_data(raw: str, bot_token: str, now: int, ttl: int = 3600) -> int:
    """HMAC per https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app."""
    try:
        if not raw or len(raw) > 8000 or re.search(r"%(?![0-9a-fA-F]{2})", raw):
            raise ValueError
        fields = unique_fields(
            parse_qsl(
                raw,
                keep_blank_values=True,
                strict_parsing=True,
                encoding="utf-8",
                errors="strict",
                max_num_fields=50,
            )
        )
        signature = fields.pop("hash")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", signature):
            raise ValueError
        check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        secret = hmac.digest(b"WebAppData", bot_token.encode(), "sha256")
        expected = hmac.digest(secret, check.encode(), "sha256").hex()
        if not hmac.compare_digest(expected, signature.lower()):
            raise ValueError
        if not re.fullmatch(r"[0-9]{1,12}", fields["auth_date"]):
            raise ValueError
        auth_date = int(fields["auth_date"])
        user = json.loads(fields["user"], object_pairs_hook=unique_fields)
        user_id = user["id"]
        if type(user_id) is not int or not 0 < user_id < 2**52:
            raise ValueError
        if auth_date > now + 30:
            raise ValueError
        if now - auth_date > ttl:
            raise AuthenticationError("expired")
        return user_id
    except (ValueError, KeyError, TypeError, UnicodeError) as error:
        if isinstance(error, AuthenticationError):
            raise
        raise AuthenticationError() from None
