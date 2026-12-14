"""Настройки загружаются только при явном вызове load_settings."""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from aiogram.utils.token import TokenValidationError, validate_token
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class ConfigurationError(ValueError):
    """Ошибка настройки с безопасным для вывода сообщением."""


@dataclass(frozen=True)
class Settings:
    bot_token: str = field(repr=False)
    admin_ids: frozenset[int]
    database_path: Path
    yookassa_provider_token: str = field(default="", repr=False)
    mini_app_url: str = ""
    http_host: str = "127.0.0.1"
    http_port: int = 8080
    mini_app_auth_ttl: int = 3600
    yookassa_shop_id: str = ""
    yookassa_secret_key: str = field(default="", repr=False)
    reservation_seconds: int = 120
    reservation_check_seconds: int = 5

    def __post_init__(self) -> None:
        if (type(self.reservation_check_seconds) is not int
                or not 1 <= self.reservation_check_seconds <= 3600):
            raise ConfigurationError("RESERVATION_CHECK_SECONDS: целое число от 1 до 3600 секунд.")
        if type(self.reservation_seconds) is not int or not 1 <= self.reservation_seconds <= 86400:
            raise ConfigurationError("RESERVATION_SECONDS: целое число от 1 до 86400 секунд.")
        if bool(self.yookassa_shop_id) != bool(self.yookassa_secret_key):
            raise ConfigurationError("Для возвратов заполните YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY.")
        if self.yookassa_shop_id and (
            not re.fullmatch(r"[0-9]+", self.yookassa_shop_id)
            or not re.fullmatch(r"test_[A-Za-z0-9_-]+", self.yookassa_secret_key)
        ):
            raise ConfigurationError("Для возвратов нужны shopId и API-ключ test_ тестового магазина.")
        if self.mini_app_url:
            try:
                url = urlsplit(self.mini_app_url)
                valid_url = (
                    url.scheme == "https"
                    and url.hostname
                    and not url.username
                    and not url.password
                    and not url.query
                    and not url.fragment
                )
                url.port
            except ValueError:
                valid_url = False
            if not valid_url:
                raise ConfigurationError("MINI_APP_URL: нужен публичный HTTPS URL без параметров.")
        if (
            not self.http_host
            or type(self.http_port) is not int
            or not 0 <= self.http_port <= 65535
        ):
            raise ConfigurationError("HTTP_HOST/HTTP_PORT: проверьте адрес и порт сервера.")
        if type(self.mini_app_auth_ttl) is not int or not 1 <= self.mini_app_auth_ttl <= 3600:
            raise ConfigurationError("MINI_APP_AUTH_TTL: целое число от 1 до 3600 секунд.")
        if self.yookassa_provider_token and not re.fullmatch(
            r"[0-9]+:TEST:[A-Za-z0-9_-]+", self.yookassa_provider_token
        ):
            raise ConfigurationError(
                "YOOKASSA_PROVIDER_TOKEN: нужен тестовый токен с :TEST: из BotFather."
            )

    def is_admin(self, telegram_id: int) -> bool:
        return telegram_id in self.admin_ids


def load_settings(env_file: Path = PROJECT_ROOT / ".env") -> Settings:
    # Явный путь исключает поиск чужих .env в родительских каталогах.
    # Уже заданные переменные окружения имеют приоритет.
    load_dotenv(dotenv_path=env_file, override=False, encoding="utf-8-sig")
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise ConfigurationError("Заполните BOT_TOKEN в локальном .env.")
    try:
        validate_token(token)
    except TokenValidationError:
        raise ConfigurationError(
            "BOT_TOKEN имеет неверный формат. Проверьте локальный .env."
        ) from None

    raw_ids = os.getenv("ADMIN_IDS", "").strip()
    admin_ids: set[int] = set()
    if raw_ids:
        for part in raw_ids.split(","):
            value = part.strip()
            if not value.isascii() or not value.isdecimal() or int(value) <= 0:
                raise ConfigurationError(
                    "ADMIN_IDS: нужны положительные числовые ID через запятую."
                )
            admin_ids.add(int(value))
    if len(admin_ids) > 1:
        raise ConfigurationError("ADMIN_IDS: укажите ID единственного менеджера.")

    path = Path(
        os.getenv("DATABASE_PATH", "data/scentory-v2.sqlite3").strip() or "data/scentory-v2.sqlite3"
    )
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    try:
        port = int(os.getenv("HTTP_PORT", "8080"))
        ttl = int(os.getenv("MINI_APP_AUTH_TTL", "3600"))
        reservation_seconds = int(os.getenv("RESERVATION_SECONDS", "120"))
        reservation_check_seconds = int(os.getenv("RESERVATION_CHECK_SECONDS", "5"))
    except ValueError:
        raise ConfigurationError(
            "HTTP_PORT, MINI_APP_AUTH_TTL, RESERVATION_SECONDS и RESERVATION_CHECK_SECONDS "
            "должны быть целыми числами."
        ) from None
    return Settings(
        token,
        frozenset(admin_ids),
        path,
        os.getenv("YOOKASSA_PROVIDER_TOKEN", "").strip(),
        mini_app_url=os.getenv("MINI_APP_URL", "").strip(),
        http_host=os.getenv("HTTP_HOST", "127.0.0.1").strip(),
        http_port=port,
        mini_app_auth_ttl=ttl,
        yookassa_shop_id=os.getenv("YOOKASSA_SHOP_ID", "").strip(),
        yookassa_secret_key=os.getenv("YOOKASSA_SECRET_KEY", "").strip(),
        reservation_seconds=reservation_seconds,
        reservation_check_seconds=reservation_check_seconds,
    )
