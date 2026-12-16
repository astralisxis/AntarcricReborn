"""Static banners used by the main Telegram bot screens."""

from __future__ import annotations

from pathlib import Path

from app.config import MEDIA_DIR

BOT_MEDIA_DIR = MEDIA_DIR / "bot"

# Баннеры Antarctic: приветствие, пополнение, профиль, поддержка,
# информация о выбранном товаре и каталог стран. Исходные JPEG сохранены
# без перекодирования; после первой отправки используется file_id Telegram.
WELCOME: Path = BOT_MEDIA_DIR / "welcome.jpg"
TOPUP: Path = BOT_MEDIA_DIR / "topup.jpg"
PROFILE: Path = BOT_MEDIA_DIR / "profile.jpg"
SUPPORT: Path = BOT_MEDIA_DIR / "support.jpg"
SHOP: Path = BOT_MEDIA_DIR / "shop.jpg"
COUNTRIES: Path = BOT_MEDIA_DIR / "countries.jpg"
