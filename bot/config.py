from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Final


@dataclass(slots=True)
class BotSettings:
    token: str
    database_path: Path
    economy_db_path: Path
    superuser_ids: tuple[int, ...]
    web_panel_domain: str | None = None


def load_settings() -> BotSettings:
    """Load settings from environment variables with convenient fallbacks."""

    import os
    from pathlib import Path

    from dotenv import load_dotenv

    # Load .env from project root
    env_path = Path(__file__).parent.parent / ".env"
    load_dotenv(dotenv_path=env_path)

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        msg: Final[str] = (
            "TELEGRAM_BOT_TOKEN is not set. Add it to your environment or .env file."
        )
        raise RuntimeError(msg)

    db_path = Path(os.getenv("TELEGRAM_DB_PATH", "data/moderation.db"))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    
    economy_db_path = Path(os.getenv("TELEGRAM_ECONOMY_DB_PATH", "data/economy.db"))
    economy_db_path.parent.mkdir(parents=True, exist_ok=True)

    # Загружаем superusers из .env (для начальной инициализации)
    raw_superusers = os.getenv("TELEGRAM_SUPERUSERS", "")
    superuser_ids = tuple(
        sorted(
            {
                int(user_id.strip())
                for user_id in raw_superusers.split(",")
                if user_id.strip().isdigit()
            }
        )
    )
    
    # Домен для Telegram Login Widget (опционально)
    web_panel_domain = os.getenv("WEB_PANEL_DOMAIN", None)

    return BotSettings(
        token=token,
        database_path=db_path,
        economy_db_path=economy_db_path,
        superuser_ids=superuser_ids,
        web_panel_domain=web_panel_domain,
    )


async def load_superusers_from_db(db_path: Path) -> tuple[int, ...]:
    """Загружает superusers из базы данных."""
    try:
        import aiosqlite
        async with aiosqlite.connect(db_path) as conn:
            cursor = await conn.execute("SELECT user_id FROM superusers")
            rows = await cursor.fetchall()
            db_superusers = tuple(sorted(row[0] for row in rows))
            if db_superusers:
                return db_superusers
    except Exception:
        pass
    # Fallback на .env, если в БД нет superusers
    return load_settings().superuser_ids


