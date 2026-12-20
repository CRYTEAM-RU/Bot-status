import asyncio  # Асинхронная блокировка для безопасной работы с SQLite
from datetime import datetime, timezone  # Метки времени в UTC
from pathlib import Path  # Путь к файлу базы данных
import secrets  # Генерация криптостойких API-ключей
from typing import Any  # Типизация записей

import aiosqlite  # Асинхронный драйвер SQLite


def generate_service_api_key() -> str:
    """Генерирует уникальный ключ вида svc_<random> для сервиса."""
    return f"svc_{secrets.token_urlsafe(24)}"


class SQLiteStorage:
    """Хранилище услуг, ключей услуг, пользователей и привязок."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = asyncio.Lock()

    async def init_db(self) -> None:
        """Создаёт таблицы и выполняет безопасную миграцию старых схем SQLite."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        chat_id INTEGER PRIMARY KEY,
                        username TEXT,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                await db.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_users_username
                    ON users (LOWER(username))
                    """
                )
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS services (
                        service_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        api_key TEXT,
                        owner_chat_id INTEGER,
                        status TEXT NOT NULL DEFAULT 'unknown',
                        message TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    )
                    """
                )

                cur = await db.execute("PRAGMA table_info(services)")
                columns = {row[1] for row in await cur.fetchall()}
                if "api_key" not in columns:
                    await db.execute("ALTER TABLE services ADD COLUMN api_key TEXT")
                if "owner_chat_id" not in columns:
                    await db.execute("ALTER TABLE services ADD COLUMN owner_chat_id INTEGER")

                await db.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_services_api_key
                    ON services (api_key)
                    WHERE api_key IS NOT NULL
                    """
                )

                cur_nulls = await db.execute(
                    "SELECT service_id FROM services WHERE api_key IS NULL OR TRIM(api_key) = ''"
                )
                for (sid,) in await cur_nulls.fetchall():
                    await db.execute(
                        "UPDATE services SET api_key = ? WHERE service_id = ?",
                        (generate_service_api_key(), sid),
                    )

                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS client_services (
                        service_id TEXT NOT NULL,
                        chat_id INTEGER NOT NULL,
                        assigned_at TEXT NOT NULL,
                        PRIMARY KEY (service_id, chat_id)
                    )
                    """
                )
                await db.commit()

    async def register_user(self, chat_id: int, username: str | None) -> None:
        """Сохраняет или обновляет chat_id и username пользователя."""
        clean_username = username.lstrip("@").lower().strip() if username else None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    """
                    INSERT INTO users (chat_id, username, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        username = COALESCE(excluded.username, users.username),
                        updated_at = excluded.updated_at
                    """,
                    (chat_id, clean_username, now_iso),
                )
                await db.commit()

    async def resolve_chat_id(self, identifier: str) -> int | None:
        """Находит chat_id по числовому ID или по @username."""
        token = identifier.strip()
        if not token:
            return None
        if token.isdigit():
            return int(token)
        clean_username = token.lstrip("@").lower()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    "SELECT chat_id FROM users WHERE LOWER(username) = ?",
                    (clean_username,),
                )
                row = await cur.fetchone()
                return int(row[0]) if row else None

    async def create_service(
        self,
        service_id: str,
        name: str,
        owner_chat_id: int | None = None,
        auto_bind_owner: bool = True,
        status: str = "online",
        message: str = "Услуга подключена",
    ) -> dict[str, Any]:
        """Создаёт услугу с автогенерацией API-ключа и привязывает создателя."""
        now_iso = datetime.now(timezone.utc).isoformat()
        generated_key = generate_service_api_key()
        clean_id = service_id.strip()
        clean_name = name.strip()

        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                await db.execute(
                    """
                    INSERT INTO services (service_id, name, api_key, owner_chat_id, status, message, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_id,
                        clean_name,
                        generated_key,
                        owner_chat_id,
                        status.strip(),
                        message.strip(),
                        now_iso,
                    ),
                )
                if owner_chat_id is not None and auto_bind_owner:
                    await db.execute(
                        """
                        INSERT OR IGNORE INTO client_services (service_id, chat_id, assigned_at)
                        VALUES (?, ?, ?)
                        """,
                        (clean_id, owner_chat_id, now_iso),
                    )
                await db.commit()
                cur = await db.execute("SELECT * FROM services WHERE service_id = ?", (clean_id,))
                return dict(await cur.fetchone())

    async def rotate_service_api_key(self, service_id: str) -> dict[str, Any] | None:
        """Перевыпускает (генерирует новый) API-ключ для услуги."""
        now_iso = datetime.now(timezone.utc).isoformat()
        new_key = generate_service_api_key()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    """
                    UPDATE services
                    SET api_key = ?, updated_at = ?
                    WHERE service_id = ?
                    """,
                    (new_key, now_iso, service_id),
                )
                await db.commit()
                if cur.rowcount == 0:
                    return None
                res = await db.execute("SELECT * FROM services WHERE service_id = ?", (service_id,))
                return dict(await res.fetchone())

    async def set_custom_service_api_key(self, service_id: str, custom_key: str) -> dict[str, Any] | None:
        """Устанавливает заданный вручную API-ключ для услуги."""
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    """
                    UPDATE services
                    SET api_key = ?, updated_at = ?
                    WHERE service_id = ?
                    """,
                    (custom_key.strip(), now_iso, service_id),
                )
                await db.commit()
                if cur.rowcount == 0:
                    return None
                res = await db.execute("SELECT * FROM services WHERE service_id = ?", (service_id,))
                return dict(await res.fetchone())

    async def upsert_service_from_api(
        self,
        service_id: str,
        status: str,
        message: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Обновляет статус существующей услуги по API."""
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute("SELECT * FROM services WHERE service_id = ?", (service_id,))
                row = await cur.fetchone()
                if row is None:
                    raise KeyError(f"Service '{service_id}' not found")

                final_name = name.strip() if name else row["name"]
                final_msg = message.strip() if message is not None else row["message"]
                await db.execute(
                    """
                    UPDATE services
                    SET name = ?, status = ?, message = ?, updated_at = ?
                    WHERE service_id = ?
                    """,
                    (final_name, status.strip(), final_msg, now_iso, service_id),
                )
                await db.commit()
                res = await db.execute("SELECT * FROM services WHERE service_id = ?", (service_id,))
                return dict(await res.fetchone())

    async def get_service_by_api_key(self, api_key: str) -> dict[str, Any] | None:
        """Находит услугу по её персональному API-ключу."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute("SELECT * FROM services WHERE api_key = ?", (api_key.strip(),))
                row = await cur.fetchone()
                return dict(row) if row else None

    async def get_service(self, service_id: str) -> dict[str, Any] | None:
        """Возвращает услугу по service_id."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute("SELECT * FROM services WHERE service_id = ?", (service_id,))
                row = await cur.fetchone()
                return dict(row) if row else None

    async def list_all_services(self) -> list[dict[str, Any]]:
        """Возвращает общую базу всех услуг (для админов)."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute("SELECT * FROM services ORDER BY service_id ASC")
                return [dict(r) for r in await cur.fetchall()]

    async def delete_service(self, service_id: str) -> bool:
        """Удаляет услугу и её привязки к клиентам."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute("DELETE FROM services WHERE service_id = ?", (service_id,))
                await db.execute("DELETE FROM client_services WHERE service_id = ?", (service_id,))
                await db.commit()
                return cur.rowcount > 0

    async def assign_service_to_client(self, service_id: str, chat_id: int) -> bool:
        """Привязывает услугу к клиенту."""
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    """
                    INSERT OR IGNORE INTO client_services (service_id, chat_id, assigned_at)
                    VALUES (?, ?, ?)
                    """,
                    (service_id, chat_id, now_iso),
                )
                await db.commit()
                return cur.rowcount > 0

    async def unassign_service_from_client(self, service_id: str, chat_id: int) -> bool:
        """Снимает привязку услуги с клиента."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    "DELETE FROM client_services WHERE service_id = ? AND chat_id = ?",
                    (service_id, chat_id),
                )
                await db.commit()
                return cur.rowcount > 0

    async def get_client_services(self, chat_id: int) -> list[dict[str, Any]]:
        """Возвращает все услуги, доступные клиенту (привязанные к нему или созданные им)."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    """
                    SELECT DISTINCT
                        s.service_id,
                        s.name,
                        s.api_key,
                        s.owner_chat_id,
                        s.status,
                        s.message,
                        s.updated_at
                    FROM services AS s
                    LEFT JOIN client_services AS cs ON cs.service_id = s.service_id
                    WHERE cs.chat_id = ? OR s.owner_chat_id = ?
                    ORDER BY s.service_id ASC
                    """,
                    (chat_id, chat_id),
                )
                return [dict(r) for r in await cur.fetchall()]

    async def get_service_clients(self, service_id: str) -> list[int]:
        """Возвращает chat_id всех получателей уведомлений услуги."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    "SELECT chat_id FROM client_services WHERE service_id = ? ORDER BY chat_id ASC",
                    (service_id,),
                )
                return [int(r[0]) for r in await cur.fetchall()]

    async def get_stats(self) -> dict[str, int]:
        """Возвращает статистику для админ-панели."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                srv = (await (await db.execute("SELECT COUNT(*) FROM services")).fetchone())[0]
                links = (await (await db.execute("SELECT COUNT(*) FROM client_services")).fetchone())[0]
                clients = (await (await db.execute("SELECT COUNT(DISTINCT chat_id) FROM client_services")).fetchone())[0]
                return {
                    "services_count": int(srv),
                    "links_count": int(links),
                    "clients_count": int(clients),
                }