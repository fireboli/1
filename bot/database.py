from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import AsyncIterator

import aiosqlite

logger = logging.getLogger(__name__)


class ModerationDatabase:
    """
    Оптимизированная асинхронная база данных с connection pooling,
    кэшированием и улучшенной производительностью.
    """

    def __init__(self, path: Path, pool_size: int = 5) -> None:
        self._path = path
        self._pool_size = pool_size
        self._pool: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue(maxsize=pool_size)
        self._pool_initialized = False
        self._init_lock = asyncio.Lock()
        
        # Кэш для часто используемых данных
        self._blacklist_cache: set[int] = set()
        self._admin_level_cache: dict[tuple[int, int], int] = {}
        self._cache_lock = asyncio.Lock()
        self._cache_ttl = 60  # TTL кэша в секундах
        self._cache_timestamps: dict[str, float] = {}

    async def _init_pool(self) -> None:
        """Инициализирует пул соединений с retry логикой."""
        if self._pool_initialized:
            return
        
        async with self._init_lock:
            if self._pool_initialized:
                return
            
            # Создаём соединения последовательно с retry для избежания блокировок
            connections = []
            max_retries = 5
            retry_delay = 0.5
            
            for i in range(self._pool_size):
                for attempt in range(max_retries):
                    try:
                        conn = await aiosqlite.connect(
                            self._path,
                            timeout=30.0,  # Увеличен таймаут для хостинга
                            isolation_level=None,
                        )
                        conn.row_factory = aiosqlite.Row
                        await self._setup_connection(conn)
                        connections.append(conn)
                        break
                    except Exception as e:
                        if attempt < max_retries - 1:
                            logger.warning(f"Failed to create connection {i+1}/{self._pool_size}, attempt {attempt+1}/{max_retries}: {e}. Retrying...")
                            await asyncio.sleep(retry_delay * (attempt + 1))
                        else:
                            logger.error(f"Failed to create connection {i+1}/{self._pool_size} after {max_retries} attempts: {e}")
                            raise
            
            # Добавляем в пул
            for conn in connections:
                await self._pool.put(conn)
            
            self._pool_initialized = True
            logger.info(f"Database pool initialized with {self._pool_size} connections")
    
    async def _setup_connection(self, conn: aiosqlite.Connection) -> None:
        """Настраивает одно соединение с обработкой ошибок."""
        try:
            # Устанавливаем busy_timeout ПЕРВЫМ для обработки блокировок
            await conn.execute("PRAGMA busy_timeout=10000")  # 10 секунд для хостинга
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.execute("PRAGMA synchronous=NORMAL")
            await conn.execute("PRAGMA cache_size=-64000")  # 64MB кэш
            await conn.execute("PRAGMA temp_store=MEMORY")
            await conn.execute("PRAGMA mmap_size=268435456")  # 256MB mmap
            await conn.execute("PRAGMA foreign_keys=ON")
            await conn.commit()
        except Exception as e:
            logger.error(f"Error setting up connection: {e}")
            await conn.close()
            raise

    @asynccontextmanager
    async def _get_connection(self) -> AsyncIterator[aiosqlite.Connection]:
        """Получает соединение из пула с обработкой ошибок."""
        await self._init_pool()
        conn = await self._pool.get()
        try:
            # Проверяем, что соединение живое
            try:
                await conn.execute("SELECT 1")
            except Exception:
                # Если соединение мертвое, создаём новое
                logger.warning("Connection is dead, creating new one")
                try:
                    await conn.close()
                except Exception:
                    pass
                conn = await aiosqlite.connect(
                    self._path,
                    timeout=30.0,
                    isolation_level=None,
                )
                conn.row_factory = aiosqlite.Row
                await self._setup_connection(conn)
            yield conn
        finally:
            try:
                await self._pool.put(conn)
            except Exception as e:
                logger.error(f"Error returning connection to pool: {e}")
                try:
                    await conn.close()
                except Exception:
                    pass

    async def init(self) -> None:
        """Инициализирует базу данных и создает таблицы с индексами."""
        async with self._get_connection() as conn:
            await conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;
                PRAGMA cache_size=-64000;
                PRAGMA temp_store=MEMORY;
                PRAGMA foreign_keys=ON;
                PRAGMA busy_timeout=5000;

                -- Чёрный список
                CREATE TABLE IF NOT EXISTS blacklist (
                    user_id INTEGER PRIMARY KEY,
                    reason TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                -- Муты
                CREATE TABLE IF NOT EXISTS mutes (
                    user_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    until_timestamp INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (user_id, chat_id)
                );

                -- Логи действий
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    target_user_id INTEGER NOT NULL,
                    moderator_id INTEGER NOT NULL,
                    metadata TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                -- Уровни администраторов
                CREATE TABLE IF NOT EXISTS admin_levels (
                    user_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    level INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (user_id, chat_id)
                );

                -- Логи ошибок
                CREATE TABLE IF NOT EXISTS error_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    error_type TEXT NOT NULL,
                    error_message TEXT NOT NULL,
                    command TEXT,
                    user_id INTEGER,
                    chat_id INTEGER,
                    traceback TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                -- Тикеты поддержки
                CREATE TABLE IF NOT EXISTS support_tickets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    chat_id INTEGER,
                    subject TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    priority TEXT NOT NULL DEFAULT 'normal',
                    assigned_to INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    closed_at TIMESTAMP
                );

                -- Сообщения в тикетах
                CREATE TABLE IF NOT EXISTS ticket_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    message_text TEXT NOT NULL,
                    is_internal BOOLEAN DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (ticket_id) REFERENCES support_tickets(id) ON DELETE CASCADE
                );

                -- Суперпользователи
                CREATE TABLE IF NOT EXISTS superusers (
                    user_id INTEGER PRIMARY KEY,
                    added_by INTEGER,
                    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    notes TEXT
                );

                -- Индексы для ускорения запросов
                CREATE INDEX IF NOT EXISTS idx_mutes_chat_id ON mutes(chat_id);
                CREATE INDEX IF NOT EXISTS idx_mutes_until_timestamp ON mutes(until_timestamp);
                CREATE INDEX IF NOT EXISTS idx_audit_log_created_at ON audit_log(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_audit_log_target_user ON audit_log(target_user_id);
                CREATE INDEX IF NOT EXISTS idx_audit_log_moderator ON audit_log(moderator_id);
                CREATE INDEX IF NOT EXISTS idx_admin_levels_chat_id ON admin_levels(chat_id);
                CREATE INDEX IF NOT EXISTS idx_admin_levels_level ON admin_levels(level);
                CREATE INDEX IF NOT EXISTS idx_error_log_created_at ON error_log(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_error_log_user_id ON error_log(user_id);
                CREATE INDEX IF NOT EXISTS idx_error_log_command ON error_log(command);
                CREATE INDEX IF NOT EXISTS idx_support_tickets_user_id ON support_tickets(user_id);
                CREATE INDEX IF NOT EXISTS idx_support_tickets_status ON support_tickets(status);
                CREATE INDEX IF NOT EXISTS idx_support_tickets_assigned_to ON support_tickets(assigned_to);
                CREATE INDEX IF NOT EXISTS idx_support_tickets_created_at ON support_tickets(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_ticket_messages_ticket_id ON ticket_messages(ticket_id);
                CREATE INDEX IF NOT EXISTS idx_ticket_messages_created_at ON ticket_messages(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_superusers_user_id ON superusers(user_id);
                """
            )
            await conn.commit()
            
            # Миграция: добавляем колонку updated_at в admin_levels, если её нет
            try:
                cursor = await conn.execute("PRAGMA table_info(admin_levels)")
                columns = [row["name"] for row in await cursor.fetchall()]
                if "updated_at" not in columns:
                    logger.info("Adding updated_at column to admin_levels table")
                    await conn.execute("ALTER TABLE admin_levels ADD COLUMN updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
                    await conn.commit()
            except Exception as e:
                logger.warning(f"Error checking/adding updated_at column: {e}")
        
        # Загружаем кэш при инициализации
        await self._refresh_cache()

    async def _refresh_cache(self) -> None:
        """Обновляет кэш часто используемых данных."""
        try:
            async with self._get_connection() as conn:
                # Кэш чёрного списка
                cursor = await conn.execute("SELECT user_id FROM blacklist")
                blacklist_ids = {row["user_id"] for row in await cursor.fetchall()}
                
                async with self._cache_lock:
                    self._blacklist_cache = blacklist_ids
                    self._cache_timestamps["blacklist"] = asyncio.get_event_loop().time()
        except Exception as e:
            logger.warning(f"Failed to refresh cache: {e}")

    async def _is_cache_valid(self, key: str) -> bool:
        """Проверяет, валиден ли кэш."""
        timestamp = self._cache_timestamps.get(key, 0)
        return (asyncio.get_event_loop().time() - timestamp) < self._cache_ttl

    # ========== Чёрный список ==========

    async def add_to_blacklist(self, user_id: int, reason: str) -> None:
        """Добавляет пользователя в чёрный список."""
        async with self._get_connection() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO blacklist (user_id, reason, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                """,
                (user_id, reason),
            )
            await conn.commit()
        
        async with self._cache_lock:
            self._blacklist_cache.add(user_id)

    async def remove_from_blacklist(self, user_id: int) -> None:
        """Удаляет пользователя из чёрного списка."""
        async with self._get_connection() as conn:
            await conn.execute("DELETE FROM blacklist WHERE user_id = ?", (user_id,))
            await conn.commit()
        
        async with self._cache_lock:
            self._blacklist_cache.discard(user_id)

    async def is_blacklisted(self, user_id: int) -> bool:
        """Проверяет, находится ли пользователь в чёрном списке."""
        # Используем кэш для быстрой проверки
        async with self._cache_lock:
            if await self._is_cache_valid("blacklist"):
                return user_id in self._blacklist_cache
        
        # Если кэш устарел, проверяем БД и обновляем кэш
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                "SELECT 1 FROM blacklist WHERE user_id = ? LIMIT 1", (user_id,)
            )
            result = await cursor.fetchone() is not None
        
        async with self._cache_lock:
            if result:
                self._blacklist_cache.add(user_id)
            else:
                self._blacklist_cache.discard(user_id)
        
        return result

    async def list_blacklist(self) -> list[tuple[int, str]]:
        """Получает список чёрного списка."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                "SELECT user_id, reason FROM blacklist ORDER BY user_id ASC"
            )
            return [(row["user_id"], row["reason"]) for row in await cursor.fetchall()]

    async def remove_multiple_from_blacklist(self, user_ids: Iterable[int]) -> None:
        """Удаляет несколько пользователей из чёрного списка."""
        ids = tuple(set(user_ids))
        if not ids:
            return
        
        placeholders = ",".join("?" for _ in ids)
        async with self._get_connection() as conn:
            await conn.execute(
                f"DELETE FROM blacklist WHERE user_id IN ({placeholders})", ids
            )
            await conn.commit()
        
        async with self._cache_lock:
            for user_id in ids:
                self._blacklist_cache.discard(user_id)

    # ========== Муты ==========

    async def add_mute(self, user_id: int, chat_id: int, until_timestamp: int | None) -> None:
        """Добавляет мут."""
        async with self._get_connection() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO mutes (user_id, chat_id, until_timestamp)
                VALUES (?, ?, ?)
                """,
                (user_id, chat_id, until_timestamp),
            )
            await conn.commit()

    async def remove_mute(self, user_id: int, chat_id: int) -> None:
        """Удаляет мут."""
        async with self._get_connection() as conn:
            await conn.execute(
                "DELETE FROM mutes WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            )
            await conn.commit()

    async def get_mutes(self) -> list[tuple[int, int, int | None]]:
        """Получает все муты."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                "SELECT user_id, chat_id, until_timestamp FROM mutes"
            )
            return [
                (row["user_id"], row["chat_id"], row["until_timestamp"])
                for row in await cursor.fetchall()
            ]

    async def get_active_mutes_for_chat(self, chat_id: int) -> list[tuple[int, int | None]]:
        """Получает активные муты для чата (оптимизированный запрос)."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT user_id, until_timestamp 
                FROM mutes 
                WHERE chat_id = ? 
                AND (until_timestamp IS NULL OR until_timestamp > ?)
                """,
                (chat_id, int(asyncio.get_event_loop().time())),
            )
            return [(row["user_id"], row["until_timestamp"]) for row in await cursor.fetchall()]

    # ========== Логи действий ==========

    async def log_action(
        self,
        action: str,
        target_user_id: int,
        moderator_id: int,
        metadata: str | None = None,
    ) -> None:
        """Логирует действие модерации."""
        async with self._get_connection() as conn:
            await conn.execute(
                """
                INSERT INTO audit_log (action, target_user_id, moderator_id, metadata)
                VALUES (?, ?, ?, ?)
                """,
                (action, target_user_id, moderator_id, metadata),
            )
            await conn.commit()

    async def get_audit_log(self, limit: int = 20) -> list[dict[str, str | int]]:
        """Получает логи действий (оптимизировано с индексом)."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT action, target_user_id, moderator_id, metadata, created_at
                FROM audit_log
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            )
            return [dict(row) for row in await cursor.fetchall()]

    # ========== Уровни администраторов ==========

    async def set_admin_level(self, user_id: int, chat_id: int, level: int) -> None:
        """Устанавливает уровень администратора."""
        async with self._get_connection() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO admin_levels (user_id, chat_id, level, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (user_id, chat_id, level),
            )
            await conn.commit()
        
        async with self._cache_lock:
            self._admin_level_cache[(user_id, chat_id)] = level

    async def get_admin_level(self, user_id: int, chat_id: int) -> int:
        """Получает уровень администратора (с кэшированием)."""
        cache_key = (user_id, chat_id)
        
        async with self._cache_lock:
            if cache_key in self._admin_level_cache:
                return self._admin_level_cache[cache_key]
        
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                "SELECT level FROM admin_levels WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            )
            row = await cursor.fetchone()
            level = row["level"] if row else 0
        
        async with self._cache_lock:
            self._admin_level_cache[cache_key] = level
        
        return level

    async def remove_admin_level(self, user_id: int, chat_id: int) -> None:
        """Удаляет уровень администратора."""
        async with self._get_connection() as conn:
            await conn.execute(
                "DELETE FROM admin_levels WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            )
            await conn.commit()
        
        async with self._cache_lock:
            self._admin_level_cache.pop((user_id, chat_id), None)

    async def get_all_admins(self, chat_id: int) -> list[tuple[int, int]]:
        """Получает всех администраторов чата (оптимизировано с индексом)."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT user_id, level 
                FROM admin_levels 
                WHERE chat_id = ? 
                ORDER BY level DESC, user_id ASC
                """,
                (chat_id,),
            )
            return [(row["user_id"], row["level"]) for row in await cursor.fetchall()]

    async def get_all_chat_ids(self) -> list[int]:
        """Получает все chat_id из admin_levels."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                "SELECT DISTINCT chat_id FROM admin_levels ORDER BY chat_id"
            )
            return [row["chat_id"] for row in await cursor.fetchall()]

    # ========== Статистика администраторов ==========

    async def get_admin_statistics(self, admin_id: int) -> dict:
        """Получает статистику администратора."""
        async with self._get_connection() as conn:
            # Количество выданных банов
            cursor = await conn.execute(
                """
                SELECT COUNT(*) as count
                FROM audit_log
                WHERE moderator_id = ? AND action IN ('ban', 'ban_user', 'unban')
                """,
                (admin_id,),
            )
            bans_count = (await cursor.fetchone())["count"] or 0

            # Количество выданных мутов
            cursor = await conn.execute(
                """
                SELECT COUNT(*) as count
                FROM audit_log
                WHERE moderator_id = ? AND action IN ('mute', 'mute_user', 'unmute')
                """,
                (admin_id,),
            )
            mutes_count = (await cursor.fetchone())["count"] or 0

            # Количество предупреждений
            cursor = await conn.execute(
                """
                SELECT COUNT(*) as count
                FROM audit_log
                WHERE moderator_id = ? AND action IN ('warn', 'warn_user')
                """,
                (admin_id,),
            )
            warns_count = (await cursor.fetchone())["count"] or 0

            # Количество удалённых сообщений
            cursor = await conn.execute(
                """
                SELECT COUNT(*) as count
                FROM audit_log
                WHERE moderator_id = ? AND action IN ('delete_message', 'purge')
                """,
                (admin_id,),
            )
            deleted_messages_count = (await cursor.fetchone())["count"] or 0

            # Количество действий с чёрным списком
            cursor = await conn.execute(
                """
                SELECT COUNT(*) as count
                FROM audit_log
                WHERE moderator_id = ? AND action IN ('blacklist_add', 'blacklist_remove')
                """,
                (admin_id,),
            )
            blacklist_actions_count = (await cursor.fetchone())["count"] or 0

            # Количество действий с экономикой
            cursor = await conn.execute(
                """
                SELECT COUNT(*) as count
                FROM audit_log
                WHERE moderator_id = ? AND action IN ('give_currency', 'set_balance')
                """,
                (admin_id,),
            )
            economy_actions_count = (await cursor.fetchone())["count"] or 0

            # Общее количество действий
            cursor = await conn.execute(
                """
                SELECT COUNT(*) as count
                FROM audit_log
                WHERE moderator_id = ?
                """,
                (admin_id,),
            )
            total_actions_count = (await cursor.fetchone())["count"] or 0

            # Первое действие
            cursor = await conn.execute(
                """
                SELECT MIN(created_at) as first_action
                FROM audit_log
                WHERE moderator_id = ?
                """,
                (admin_id,),
            )
            first_action_row = await cursor.fetchone()
            first_action = first_action_row["first_action"] if first_action_row else None

            # Последнее действие
            cursor = await conn.execute(
                """
                SELECT MAX(created_at) as last_action
                FROM audit_log
                WHERE moderator_id = ?
                """,
                (admin_id,),
            )
            last_action_row = await cursor.fetchone()
            last_action = last_action_row["last_action"] if last_action_row else None

            return {
                "bans_count": bans_count,
                "mutes_count": mutes_count,
                "warns_count": warns_count,
                "deleted_messages_count": deleted_messages_count,
                "blacklist_actions_count": blacklist_actions_count,
                "economy_actions_count": economy_actions_count,
                "total_actions_count": total_actions_count,
                "first_action": first_action,
                "last_action": last_action,
            }

    async def get_all_admins_statistics(self) -> list[dict]:
        """Получает статистику всех администраторов."""
        async with self._get_connection() as conn:
            # Получаем всех уникальных администраторов из audit_log
            cursor = await conn.execute(
                """
                SELECT DISTINCT moderator_id
                FROM audit_log
                ORDER BY moderator_id
                """
            )
            admin_ids = [row["moderator_id"] for row in await cursor.fetchall()]

        # Получаем статистику для каждого администратора
        stats_list = []
        for admin_id in admin_ids:
            stats = await self.get_admin_statistics(admin_id)
            stats["admin_id"] = admin_id
            stats_list.append(stats)

        return sorted(stats_list, key=lambda x: x["total_actions_count"], reverse=True)

    async def delete_admin_profile(self, admin_id: int) -> dict:
        """
        Удаляет профиль администратора: все записи из audit_log для этого администратора.
        Возвращает статистику удалённых записей.
        """
        async with self._get_connection() as conn:
            # Получаем статистику перед удалением
            cursor = await conn.execute(
                """
                SELECT 
                    COUNT(*) as total_actions,
                    SUM(CASE WHEN action = 'ban' THEN 1 ELSE 0 END) as bans,
                    SUM(CASE WHEN action = 'mute' THEN 1 ELSE 0 END) as mutes,
                    SUM(CASE WHEN action = 'warn' THEN 1 ELSE 0 END) as warns,
                    SUM(CASE WHEN action = 'delete_message' THEN 1 ELSE 0 END) as deleted_messages,
                    SUM(CASE WHEN action LIKE 'blacklist%' THEN 1 ELSE 0 END) as blacklist_actions,
                    SUM(CASE WHEN action LIKE 'economy%' OR action LIKE 'give%' OR action LIKE 'setbalance%' THEN 1 ELSE 0 END) as economy_actions
                FROM audit_log
                WHERE moderator_id = ?
                """,
                (admin_id,),
            )
            stats = dict(await cursor.fetchone())
            
            # Удаляем все записи из audit_log
            cursor = await conn.execute(
                "DELETE FROM audit_log WHERE moderator_id = ?",
                (admin_id,),
            )
            deleted_count = cursor.rowcount
            
            # Также удаляем уровни администратора (опционально)
            await conn.execute(
                "DELETE FROM admin_levels WHERE user_id = ?",
                (admin_id,),
            )
            
            await conn.commit()
            
            # Инвалидируем кэш
            await self.invalidate_cache("admin_level")
            
            return {
                "success": True,
                "deleted_actions": deleted_count,
                "stats": stats,
            }

    # ========== Логи ошибок ==========

    async def log_error(
        self,
        error_type: str,
        error_message: str,
        command: str | None = None,
        user_id: int | None = None,
        chat_id: int | None = None,
        traceback: str | None = None,
    ) -> int:
        """Сохраняет ошибку в базу данных."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO error_log (error_type, error_message, command, user_id, chat_id, traceback)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (error_type, error_message, command, user_id, chat_id, traceback),
            )
            await conn.commit()
            return cursor.lastrowid or 0

    async def get_error_logs(self, limit: int = 50) -> list[dict]:
        """Получает логи ошибок (оптимизировано с индексом)."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT id, error_type, error_message, command, user_id, chat_id, created_at
                FROM error_log
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            )
            return [dict(row) for row in await cursor.fetchall()]

    async def get_error_by_id(self, error_id: int) -> dict | None:
        """Получает ошибку по ID."""
        async with self._get_connection() as conn:
            cursor = await conn.execute("SELECT * FROM error_log WHERE id = ?", (error_id,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    # ========== Тикеты поддержки ==========

    async def create_ticket(
        self,
        user_id: int,
        subject: str,
        message_text: str,
        chat_id: int | None = None,
        priority: str = "normal",
    ) -> int:
        """Создаёт новый тикет поддержки."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO support_tickets (user_id, chat_id, subject, priority)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, chat_id, subject, priority),
            )
            ticket_id = cursor.lastrowid or 0
            if ticket_id:
                await conn.execute(
                    """
                    INSERT INTO ticket_messages (ticket_id, user_id, message_text)
                    VALUES (?, ?, ?)
                    """,
                    (ticket_id, user_id, message_text),
                )
            await conn.commit()
            return ticket_id

    async def get_ticket(self, ticket_id: int) -> dict | None:
        """Получает тикет по ID."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM support_tickets WHERE id = ?
                """,
                (ticket_id,),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_user_tickets(self, user_id: int, status: str | None = None) -> list[dict]:
        """Получает тикеты пользователя."""
        async with self._get_connection() as conn:
            if status:
                cursor = await conn.execute(
                    """
                    SELECT * FROM support_tickets
                    WHERE user_id = ? AND status = ?
                    ORDER BY created_at DESC
                    """,
                    (user_id, status),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT * FROM support_tickets
                    WHERE user_id = ?
                    ORDER BY created_at DESC
                    """,
                    (user_id,),
                )
            return [dict(row) for row in await cursor.fetchall()]

    async def get_all_tickets(
        self,
        status: str | None = None,
        assigned_to: int | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Получает все тикеты (для администраторов)."""
        async with self._get_connection() as conn:
            query = "SELECT * FROM support_tickets WHERE 1=1"
            params = []
            if status:
                query += " AND status = ?"
                params.append(status)
            if assigned_to:
                query += " AND assigned_to = ?"
                params.append(assigned_to)
            query += " ORDER BY created_at DESC LIMIT ?"
            params.append(limit)
            cursor = await conn.execute(query, params)
            return [dict(row) for row in await cursor.fetchall()]

    async def add_ticket_message(
        self,
        ticket_id: int,
        user_id: int,
        message_text: str,
        is_internal: bool = False,
    ) -> int:
        """Добавляет сообщение в тикет."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO ticket_messages (ticket_id, user_id, message_text, is_internal)
                VALUES (?, ?, ?, ?)
                """,
                (ticket_id, user_id, message_text, 1 if is_internal else 0),
            )
            await conn.execute(
                """
                UPDATE support_tickets SET updated_at = CURRENT_TIMESTAMP WHERE id = ?
                """,
                (ticket_id,),
            )
            await conn.commit()
            return cursor.lastrowid or 0

    async def get_ticket_messages(self, ticket_id: int, include_internal: bool = False) -> list[dict]:
        """Получает сообщения тикета."""
        async with self._get_connection() as conn:
            if include_internal:
                cursor = await conn.execute(
                    """
                    SELECT * FROM ticket_messages
                    WHERE ticket_id = ?
                    ORDER BY created_at ASC
                    """,
                    (ticket_id,),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT * FROM ticket_messages
                    WHERE ticket_id = ? AND is_internal = 0
                    ORDER BY created_at ASC
                    """,
                    (ticket_id,),
                )
            return [dict(row) for row in await cursor.fetchall()]

    async def update_ticket_status(
        self,
        ticket_id: int,
        status: str,
        assigned_to: int | None = None,
    ) -> bool:
        """Обновляет статус тикета."""
        async with self._get_connection() as conn:
            if status == "closed":
                await conn.execute(
                    """
                    UPDATE support_tickets
                    SET status = ?, assigned_to = ?, updated_at = CURRENT_TIMESTAMP, closed_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (status, assigned_to, ticket_id),
                )
            else:
                await conn.execute(
                    """
                    UPDATE support_tickets
                    SET status = ?, assigned_to = ?, updated_at = CURRENT_TIMESTAMP, closed_at = NULL
                    WHERE id = ?
                    """,
                    (status, assigned_to, ticket_id),
                )
            await conn.commit()
            return True

    async def assign_ticket(self, ticket_id: int, admin_id: int) -> bool:
        """Назначает тикет администратору."""
        async with self._get_connection() as conn:
            await conn.execute(
                """
                UPDATE support_tickets
                SET assigned_to = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (admin_id, ticket_id),
            )
            await conn.commit()
            return True

    # ========== Суперпользователи ==========

    async def get_superusers(self) -> list[int]:
        """Получает список всех суперпользователей."""
        async with self._get_connection() as conn:
            cursor = await conn.execute("SELECT user_id FROM superusers")
            rows = await cursor.fetchall()
            return [row[0] for row in rows]

    async def is_superuser(self, user_id: int) -> bool:
        """Проверяет, является ли пользователь суперпользователем."""
        async with self._get_connection() as conn:
            cursor = await conn.execute("SELECT 1 FROM superusers WHERE user_id = ?", (user_id,))
            return cursor.fetchone() is not None

    async def add_superuser(self, user_id: int, added_by: int | None = None, notes: str | None = None) -> bool:
        """Добавляет суперпользователя."""
        async with self._get_connection() as conn:
            try:
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO superusers (user_id, added_by, notes)
                    VALUES (?, ?, ?)
                    """,
                    (user_id, added_by, notes),
                )
                await conn.commit()
                return True
            except Exception:
                return False

    async def remove_superuser(self, user_id: int) -> bool:
        """Удаляет суперпользователя."""
        async with self._get_connection() as conn:
            cursor = await conn.execute("DELETE FROM superusers WHERE user_id = ?", (user_id,))
            await conn.commit()
            return cursor.rowcount > 0

    async def get_superuser_info(self, user_id: int) -> dict | None:
        """Получает информацию о суперпользователе."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM superusers WHERE user_id = ?", (user_id,)
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def invalidate_cache(self, cache_type: str | None = None) -> None:
        """Инвалидирует кэш."""
        async with self._cache_lock:
            if cache_type == "blacklist":
                self._blacklist_cache.clear()
            elif cache_type == "admin":
                self._admin_level_cache.clear()
            else:
                self._blacklist_cache.clear()
                self._admin_level_cache.clear()
                self._cache_timestamps.clear()

    async def close(self) -> None:
        """Закрывает все соединения в пуле."""
        while not self._pool.empty():
            try:
                conn = await asyncio.wait_for(self._pool.get(), timeout=1.0)
                await conn.close()
            except asyncio.TimeoutError:
                break
        self._pool_initialized = False
