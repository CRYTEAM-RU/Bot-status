import hashlib  # Отпечаток ошибки для группировки одинаковых
import json  # Контекст ошибки хранится как JSON
import re  # Нормализация текста ошибки
from datetime import datetime, timedelta, timezone  # Метки времени в UTC
from typing import Any  # Типизация записей

import aiosqlite  # Асинхронный драйвер SQLite

from db import SQLiteStorage  # Базовое хранилище услуг

LEVELS: dict[str, int] = {"warning": 1, "error": 2, "fatal": 3}
MAX_PER_SERVICE = 1000  # Максимум групп ошибок на одну услугу
RETENTION_DAYS = 30  # Через сколько дней без повторов запись удаляется

_NUM = re.compile(r"\d+")
_HEX = re.compile(r"0x[0-9a-fA-F]+")


def normalize_level(level: Any) -> str:
    """Приводит уровень к warning / error / fatal."""
    value = str(level or "error").strip().lower()
    if value in ("critical", "crit", "panic", "emerg", "alert"):
        return "fatal"
    if value == "warn":
        return "warning"
    return value if value in LEVELS else "error"


def make_fingerprint(message: str, stack: str) -> str:
    """Одинаковые ошибки (числа в тексте не важны) получают один отпечаток."""
    msg = _NUM.sub("N", _HEX.sub("0x", message))[:300]
    lines = [ln.strip() for ln in stack.splitlines() if ln.strip()]
    key_lines = lines[:2] + lines[-2:] if len(lines) > 4 else lines
    raw = msg + "\n" + "\n".join(key_lines)
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:16]


def _passed(last_iso: str | None, now: datetime, seconds: int) -> bool:
    if not last_iso:
        return True
    try:
        return (now - datetime.fromisoformat(last_iso)).total_seconds() >= seconds
    except ValueError:
        return True


class ErrorStorage(SQLiteStorage):
    """SQLiteStorage + лог ошибок с группировкой, антиспамом и статусами."""

    _last_purge: float = 0.0

    async def init_db(self) -> None:
        await super().init_db()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS errors (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        service_id TEXT NOT NULL,
                        fingerprint TEXT NOT NULL,
                        level TEXT NOT NULL,
                        message TEXT NOT NULL,
                        stack TEXT NOT NULL DEFAULT '',
                        context TEXT NOT NULL DEFAULT '{}',
                        runtime TEXT NOT NULL DEFAULT '',
                        count INTEGER NOT NULL DEFAULT 1,
                        unnotified INTEGER NOT NULL DEFAULT 0,
                        status TEXT NOT NULL DEFAULT 'open',
                        first_seen TEXT NOT NULL,
                        last_seen TEXT NOT NULL,
                        last_notified TEXT,
                        UNIQUE (service_id, fingerprint)
                    )
                    """
                )
                await db.execute(
                    "CREATE INDEX IF NOT EXISTS idx_errors_service_seen ON errors (service_id, last_seen)"
                )
                await db.commit()

    async def record_error(
        self,
        service_id: str,
        message: str,
        stack: str = "",
        level: str = "error",
        context: dict[str, Any] | None = None,
        runtime: str = "",
        cooldown_sec: int = 300,
        allow_notify: bool = True,
    ) -> dict[str, Any]:
        """Сохраняет ошибку, группируя дубли. Возвращает запись и решение: слать ли оповещение."""
        level = normalize_level(level)
        fp = make_fingerprint(message, stack)
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        ctx_json = json.dumps(context or {}, ensure_ascii=False, default=str)

        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    "SELECT * FROM errors WHERE service_id = ? AND fingerprint = ?",
                    (service_id, fp),
                )
                row = await cur.fetchone()
                is_new = row is None
                reopened = False
                notify = False
                suppressed = 0

                if row is None:
                    notify = allow_notify
                    ins = await db.execute(
                        """
                        INSERT INTO errors
                            (service_id, fingerprint, level, message, stack, context, runtime,
                             count, unnotified, status, first_seen, last_seen, last_notified)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, 'open', ?, ?, ?)
                        """,
                        (service_id, fp, level, message, stack, ctx_json, runtime,
                         now_iso, now_iso, now_iso if notify else None),
                    )
                    error_id = ins.lastrowid
                    await db.execute(
                        """
                        DELETE FROM errors WHERE service_id = ? AND id IN (
                            SELECT id FROM errors WHERE service_id = ?
                            ORDER BY last_seen DESC, id DESC LIMIT -1 OFFSET ?
                        )
                        """,
                        (service_id, service_id, MAX_PER_SERVICE),
                    )
                else:
                    error_id = row["id"]
                    status = row["status"]
                    reopened = status == "resolved"
                    unnotified = row["unnotified"]
                    last_notified = row["last_notified"]
                    if status == "muted":
                        unnotified += 1
                    elif allow_notify:
                        if reopened or _passed(last_notified, now, cooldown_sec):
                            notify = True
                            suppressed = unnotified
                            unnotified = 0
                            last_notified = now_iso
                        else:
                            unnotified += 1
                    new_level = level if LEVELS[level] > LEVELS.get(row["level"], 2) else row["level"]
                    await db.execute(
                        """
                        UPDATE errors
                        SET level = ?, message = ?, stack = ?, context = ?, runtime = ?,
                            count = count + 1, unnotified = ?, status = ?,
                            last_seen = ?, last_notified = ?
                        WHERE id = ?
                        """,
                        (new_level, message, stack, ctx_json, runtime, unnotified,
                         "open" if reopened else status, now_iso, last_notified, error_id),
                    )
                await db.commit()
                res = await db.execute("SELECT * FROM errors WHERE id = ?", (error_id,))
                saved = dict(await res.fetchone())

        return {
            "error": saved,
            "is_new": is_new,
            "reopened": reopened,
            "notify": notify,
            "suppressed": suppressed,
        }

    async def get_error(self, error_id: int) -> dict[str, Any] | None:
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute("SELECT * FROM errors WHERE id = ?", (error_id,))
                row = await cur.fetchone()
                return dict(row) if row else None

    async def list_errors(
        self, service_id: str, status: str = "open", limit: int = 10
    ) -> list[dict[str, Any]]:
        """status: open | resolved | muted | closed (resolved+muted) | all."""
        where = {
            "open": "AND status = 'open'",
            "resolved": "AND status = 'resolved'",
            "muted": "AND status = 'muted'",
            "closed": "AND status IN ('resolved', 'muted')",
        }.get(status, "")
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    f"SELECT * FROM errors WHERE service_id = ? {where} "
                    "ORDER BY last_seen DESC, id DESC LIMIT ?",
                    (service_id, max(1, min(limit, 100))),
                )
                return [dict(r) for r in await cur.fetchall()]

    async def count_open(self, service_ids: list[str]) -> dict[str, int]:
        if not service_ids:
            return {}
        marks = ",".join("?" for _ in service_ids)
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    f"SELECT service_id, COUNT(*) FROM errors WHERE status = 'open' "
                    f"AND service_id IN ({marks}) GROUP BY service_id",
                    service_ids,
                )
                return {r[0]: int(r[1]) for r in await cur.fetchall()}

    async def set_error_status(self, error_id: int, status: str) -> dict[str, Any] | None:
        if status not in ("open", "resolved", "muted"):
            raise ValueError("bad status")
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    "UPDATE errors SET status = ?, unnotified = 0 WHERE id = ?", (status, error_id)
                )
                await db.commit()
                if cur.rowcount == 0:
                    return None
                res = await db.execute("SELECT * FROM errors WHERE id = ?", (error_id,))
                return dict(await res.fetchone())

    async def resolve_all(self, service_id: str) -> int:
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    "UPDATE errors SET status = 'resolved', unnotified = 0 "
                    "WHERE service_id = ? AND status = 'open'",
                    (service_id,),
                )
                await db.commit()
                return cur.rowcount

    async def purge_old(self, days: int = RETENTION_DAYS) -> int:
        """Удаляет ошибки без повторов дольше days дней. Не чаще раза в час."""
        import time

        if time.monotonic() - self._last_purge < 3600:
            return 0
        self._last_purge = time.monotonic()
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute("DELETE FROM errors WHERE last_seen < ?", (cutoff,))
                await db.commit()
                return cur.rowcount

    async def delete_service(self, service_id: str) -> bool:
        deleted = await super().delete_service(service_id)
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute("DELETE FROM errors WHERE service_id = ?", (service_id,))
                await db.commit()
        return deleted
