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
MAX_EVENTS_PER_ISSUE = 100  # Сколько последних событий хранить на issue
DEFAULT_RULES: dict[str, int] = {
    "on_new": 1, "on_regression": 1, "notify_warnings": 0, "spike_per_hour": 0, "cooldown_sec": 300,
}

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


_PY_FRAME = re.compile(r'File "([^"]+)", line (\d+), in (\S+)')
_JS_FRAME = re.compile(r"^\s*at (?:(.+?) \()?(.+?):(\d+)(?::\d+)?\)?\s*$")
_VENDOR = ("site-packages", "node_modules", "/usr/lib", "<frozen", "dist-packages")


def extract_culprit(stack: str) -> str:
    """Функция и файл:строка, где упало (первый «свой» кадр, как culprit в Sentry)."""
    if not stack:
        return ""
    py = _PY_FRAME.findall(stack)
    if py:
        own = [f for f in py if not any(v in f[0] for v in _VENDOR)] or py
        path, line, func = own[-1]
        return f"{func} ({path.replace(chr(92), '/').rsplit('/', 1)[-1]}:{line})"
    frames = [m for ln in stack.splitlines() if (m := _JS_FRAME.match(ln))]
    if frames:
        own = [m for m in frames if not any(v in m.group(2) for v in _VENDOR)] or frames
        m = own[0]
        return f"{m.group(1) or '<anonymous>'} ({m.group(2).replace(chr(92), '/').rsplit('/', 1)[-1]}:{m.group(3)})"
    return ""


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
                cur = await db.execute("PRAGMA table_info(errors)")
                cols = {r[1] for r in await cur.fetchall()}
                for name, ddl in (
                    ("release_first", "TEXT NOT NULL DEFAULT ''"),
                    ("release_last", "TEXT NOT NULL DEFAULT ''"),
                    ("environment", "TEXT NOT NULL DEFAULT ''"),
                    ("culprit", "TEXT NOT NULL DEFAULT ''"),
                    ("assignee", "TEXT NOT NULL DEFAULT ''"),
                    ("regressions", "INTEGER NOT NULL DEFAULT 0"),
                ):
                    if name not in cols:
                        await db.execute(f"ALTER TABLE errors ADD COLUMN {name} {ddl}")
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        error_id INTEGER NOT NULL,
                        service_id TEXT NOT NULL,
                        ts TEXT NOT NULL,
                        level TEXT NOT NULL,
                        message TEXT NOT NULL,
                        stack TEXT NOT NULL DEFAULT '',
                        context TEXT NOT NULL DEFAULT '{}',
                        runtime TEXT NOT NULL DEFAULT '',
                        release TEXT NOT NULL DEFAULT '',
                        environment TEXT NOT NULL DEFAULT '',
                        user_id TEXT NOT NULL DEFAULT '',
                        tags TEXT NOT NULL DEFAULT '{}'
                    )
                    """
                )
                await db.execute("CREATE INDEX IF NOT EXISTS idx_events_err ON events (error_id, ts)")
                await db.execute("CREATE INDEX IF NOT EXISTS idx_events_srv ON events (service_id, ts)")
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS notes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        error_id INTEGER NOT NULL, ts TEXT NOT NULL,
                        author TEXT NOT NULL DEFAULT '', text TEXT NOT NULL
                    )
                    """
                )
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS alert_rules (
                        service_id TEXT PRIMARY KEY,
                        on_new INTEGER NOT NULL DEFAULT 1,
                        on_regression INTEGER NOT NULL DEFAULT 1,
                        notify_warnings INTEGER NOT NULL DEFAULT 0,
                        spike_per_hour INTEGER NOT NULL DEFAULT 0,
                        cooldown_sec INTEGER NOT NULL DEFAULT 300
                    )
                    """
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
        release: str = "",
        environment: str = "",
        user_id: str = "",
        tags: dict[str, Any] | None = None,
        fingerprint: str | None = None,
    ) -> dict[str, Any]:
        """Сохраняет событие, группируя дубли в issue (как Sentry). Возвращает issue и решение об оповещении."""
        level = normalize_level(level)
        fp = (fingerprint or "").strip()[:64] or make_fingerprint(message, stack)
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        ctx_json = json.dumps(context or {}, ensure_ascii=False, default=str)
        tags_json = json.dumps(tags or {}, ensure_ascii=False, default=str)[:2000]
        culprit = extract_culprit(stack)
        release, environment, user_id = release[:100], environment[:50], user_id[:100]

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
                             count, unnotified, status, first_seen, last_seen, last_notified,
                             release_first, release_last, environment, culprit)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, 'open', ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (service_id, fp, level, message, stack, ctx_json, runtime,
                         now_iso, now_iso, now_iso if notify else None,
                         release, release, environment, culprit),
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
                            last_seen = ?, last_notified = ?,
                            release_last = CASE WHEN ? != '' THEN ? ELSE release_last END,
                            environment = CASE WHEN ? != '' THEN ? ELSE environment END,
                            culprit = CASE WHEN ? != '' THEN ? ELSE culprit END,
                            regressions = regressions + ?
                        WHERE id = ?
                        """,
                        (new_level, message, stack, ctx_json, runtime, unnotified,
                         "open" if reopened else status, now_iso, last_notified,
                         release, release, environment, environment, culprit, culprit,
                         1 if reopened else 0, error_id),
                    )
                await db.execute(
                    """
                    INSERT INTO events (error_id, service_id, ts, level, message, stack, context,
                                        runtime, release, environment, user_id, tags)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (error_id, service_id, now_iso, level, message, stack, ctx_json,
                     runtime, release, environment, user_id, tags_json),
                )
                await db.execute(
                    """
                    DELETE FROM events WHERE error_id = ? AND id IN (
                        SELECT id FROM events WHERE error_id = ? ORDER BY id DESC LIMIT -1 OFFSET ?
                    )
                    """,
                    (error_id, error_id, MAX_EVENTS_PER_ISSUE),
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
            "spike": 0,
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
                await db.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
                await db.execute("DELETE FROM events WHERE error_id NOT IN (SELECT id FROM errors)")
                await db.commit()
                return cur.rowcount

    # ------------------------------------------------------------------ Sentry-подобные запросы

    @staticmethod
    def _since(hours: int) -> str:
        return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()

    async def list_issues(
        self,
        service_id: str | None = None,
        status: str = "open",
        query: str = "",
        level: str = "",
        environment: str = "",
        release: str = "",
        assignee: str = "",
        sort: str = "last_seen",
        period_h: int = 24 * 14,
        limit: int = 25,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Список issue с фильтрами, сортировкой, счётчиками за период и спарклайном."""
        since = self._since(period_h)
        where, args = ["1=1"], []
        if service_id:
            where.append("e.service_id = ?")
            args.append(service_id)
        st = {"open": "open", "unresolved": "open", "resolved": "resolved",
              "muted": "muted", "ignored": "muted"}.get(status)
        if st:
            where.append("e.status = ?")
            args.append(st)
        if level in LEVELS:
            where.append("e.level = ?")
            args.append(level)
        if query:
            where.append("(e.message LIKE ? OR e.culprit LIKE ? OR e.stack LIKE ?)")
            args += [f"%{query}%"] * 3
        if environment:
            where.append("EXISTS (SELECT 1 FROM events v WHERE v.error_id = e.id AND v.environment = ?)")
            args.append(environment)
        if release:
            where.append("EXISTS (SELECT 1 FROM events v WHERE v.error_id = e.id AND v.release = ?)")
            args.append(release)
        if assignee == "me_none":
            where.append("e.assignee = ''")
        elif assignee:
            where.append("e.assignee = ?")
            args.append(assignee)
        order = {
            "last_seen": "e.last_seen DESC",
            "first_seen": "e.first_seen DESC",
            "count": "e.count DESC",
            "freq": "events_period DESC, e.last_seen DESC",
            "users": "users DESC, e.last_seen DESC",
        }.get(sort, "e.last_seen DESC")
        sql_where = " AND ".join(where)
        limit = max(1, min(limit, 100))

        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                total = (await (await db.execute(
                    f"SELECT COUNT(*) FROM errors e WHERE {sql_where}", args)).fetchone())[0]
                cur = await db.execute(
                    f"""
                    SELECT e.*,
                      (SELECT COUNT(*) FROM events v WHERE v.error_id = e.id AND v.ts >= ?) AS events_period,
                      (SELECT COUNT(DISTINCT v.user_id) FROM events v
                         WHERE v.error_id = e.id AND v.user_id != '') AS users,
                      (SELECT COUNT(*) FROM notes n WHERE n.error_id = e.id) AS notes_count
                    FROM errors e WHERE {sql_where}
                    ORDER BY {order} LIMIT ? OFFSET ?
                    """,
                    [since, *args, limit, offset],
                )
                items = [dict(r) for r in await cur.fetchall()]
                spark = await self._buckets(db, [i["id"] for i in items], period_h, 24)
        for it in items:
            it["spark"] = spark.get(it["id"], [0] * 24)
            it.pop("unnotified", None)
        return {"total": int(total), "items": items}

    async def _buckets(
        self, db: aiosqlite.Connection, ids: list[int], period_h: int, n: int
    ) -> dict[int, list[int]]:
        if not ids:
            return {}
        now = datetime.now(timezone.utc)
        start = now - timedelta(hours=period_h)
        bsec = period_h * 3600 / n
        marks = ",".join("?" for _ in ids)
        cur = await db.execute(
            f"""
            SELECT error_id, CAST((strftime('%s', ts) - ?) / ? AS INTEGER) AS b, COUNT(*)
            FROM events WHERE error_id IN ({marks}) AND ts >= ?
            GROUP BY error_id, b
            """,
            [int(start.timestamp()), bsec, *ids, start.isoformat()],
        )
        out: dict[int, list[int]] = {i: [0] * n for i in ids}
        for eid, b, c in await cur.fetchall():
            if 0 <= b < n:
                out[eid][b] = int(c)
            elif b >= n:
                out[eid][n - 1] += int(c)
        return out

    async def timeseries(
        self, service_id: str | None = None, error_id: int | None = None, hours: int = 24, buckets: int = 24
    ) -> dict[str, Any]:
        """Количество событий по корзинам времени (для графиков)."""
        now = datetime.now(timezone.utc)
        start = now - timedelta(hours=hours)
        bsec = hours * 3600 / buckets
        where, args = ["ts >= ?"], [start.isoformat()]
        if service_id:
            where.append("service_id = ?")
            args.append(service_id)
        if error_id:
            where.append("error_id = ?")
            args.append(error_id)
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    f"""
                    SELECT CAST((strftime('%s', ts) - ?) / ? AS INTEGER) AS b, level, COUNT(*)
                    FROM events WHERE {' AND '.join(where)} GROUP BY b, level
                    """,
                    [int(start.timestamp()), bsec, *args],
                )
                rows = await cur.fetchall()
        series = {lv: [0] * buckets for lv in LEVELS}
        for b, lv, c in rows:
            if lv in series:
                series[lv][max(0, min(int(b), buckets - 1))] += int(c)
        return {
            "start": start.isoformat(), "bucket_seconds": bsec, "series": series,
            "total": sum(sum(v) for v in series.values()),
        }

    async def issue_detail(self, error_id: int) -> dict[str, Any] | None:
        """Issue + разбивка тегов (release / environment / runtime / пользователи / свои теги)."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                row = await (await db.execute("SELECT * FROM errors WHERE id = ?", (error_id,))).fetchone()
                if row is None:
                    return None
                issue = dict(row)
                issue.pop("unnotified", None)
                issue["users"] = (await (await db.execute(
                    "SELECT COUNT(DISTINCT user_id) FROM events WHERE error_id = ? AND user_id != ''",
                    (error_id,))).fetchone())[0]
                breakdown: dict[str, list[dict[str, Any]]] = {}
                for col in ("release", "environment", "runtime", "user_id"):
                    cur = await db.execute(
                        f"SELECT {col}, COUNT(*) c FROM events WHERE error_id = ? AND {col} != '' "
                        f"GROUP BY {col} ORDER BY c DESC LIMIT 6", (error_id,))
                    breakdown["user" if col == "user_id" else col] = [
                        {"value": r[0], "count": r[1]} for r in await cur.fetchall()]
                custom: dict[str, dict[str, int]] = {}
                cur = await db.execute(
                    "SELECT tags FROM events WHERE error_id = ? ORDER BY id DESC LIMIT 100", (error_id,))
                for (t,) in await cur.fetchall():
                    try:
                        for k, v in json.loads(t or "{}").items():
                            bucket = custom.setdefault(str(k), {})
                            bucket[str(v)] = bucket.get(str(v), 0) + 1
                    except (ValueError, AttributeError):
                        continue
                for k, vals in custom.items():
                    breakdown[k] = [{"value": v, "count": c} for v, c in
                                    sorted(vals.items(), key=lambda x: -x[1])[:6]]
        issue["breakdown"] = breakdown
        return issue

    async def list_events(self, error_id: int, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    "SELECT * FROM events WHERE error_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                    (error_id, max(1, min(limit, 100)), max(0, offset)),
                )
                return [dict(r) for r in await cur.fetchall()]

    async def count_recent(self, error_id: int, seconds: int) -> int:
        since = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                return int((await (await db.execute(
                    "SELECT COUNT(*) FROM events WHERE error_id = ? AND ts >= ?",
                    (error_id, since))).fetchone())[0])

    async def releases(self, service_id: str | None = None) -> list[dict[str, Any]]:
        """Релизы: первое появление, события, новые issue, issue-регрессии."""
        where, args = "release != ''", []
        if service_id:
            where += " AND service_id = ?"
            args.append(service_id)
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    f"""
                    SELECT service_id, release, MIN(ts) first_seen, MAX(ts) last_seen,
                           COUNT(*) events, COUNT(DISTINCT error_id) issues
                    FROM events WHERE {where} GROUP BY service_id, release
                    ORDER BY first_seen DESC LIMIT 100
                    """, args)
                items = [dict(r) for r in await cur.fetchall()]
                for it in items:
                    it["new_issues"] = (await (await db.execute(
                        "SELECT COUNT(*) FROM errors WHERE service_id = ? AND release_first = ?",
                        (it["service_id"], it["release"]))).fetchone())[0]
        return items

    async def facets(self, service_id: str | None = None) -> dict[str, list[str]]:
        where, args = "1=1", []
        if service_id:
            where, args = "service_id = ?", [service_id]
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                out = {}
                for col in ("environment", "release"):
                    cur = await db.execute(
                        f"SELECT DISTINCT {col} FROM events WHERE {where} AND {col} != '' "
                        f"ORDER BY {col} DESC LIMIT 50", args)
                    out[col + "s"] = [r[0] for r in await cur.fetchall()]
                return out

    async def set_assignee(self, error_id: int, assignee: str) -> dict[str, Any] | None:
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    "UPDATE errors SET assignee = ? WHERE id = ?", (assignee.strip()[:80], error_id))
                await db.commit()
                if cur.rowcount == 0:
                    return None
                return dict(await (await db.execute("SELECT * FROM errors WHERE id = ?", (error_id,))).fetchone())

    async def bulk_status(self, ids: list[int], status: str) -> int:
        if status not in ("open", "resolved", "muted") or not ids:
            return 0
        marks = ",".join("?" for _ in ids)
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    f"UPDATE errors SET status = ?, unnotified = 0 WHERE id IN ({marks})", [status, *ids])
                await db.commit()
                return cur.rowcount

    async def delete_issue(self, error_id: int) -> bool:
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute("DELETE FROM errors WHERE id = ?", (error_id,))
                await db.execute("DELETE FROM events WHERE error_id = ?", (error_id,))
                await db.execute("DELETE FROM notes WHERE error_id = ?", (error_id,))
                await db.commit()
                return cur.rowcount > 0

    async def add_note(self, error_id: int, author: str, text: str) -> dict[str, Any]:
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    "INSERT INTO notes (error_id, ts, author, text) VALUES (?, ?, ?, ?)",
                    (error_id, now_iso, author[:80], text[:2000]))
                await db.commit()
                return {"id": cur.lastrowid, "error_id": error_id, "ts": now_iso,
                        "author": author, "text": text[:2000]}

    async def list_notes(self, error_id: int) -> list[dict[str, Any]]:
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    "SELECT * FROM notes WHERE error_id = ? ORDER BY id DESC LIMIT 100", (error_id,))
                return [dict(r) for r in await cur.fetchall()]

    async def get_rules(self, service_id: str) -> dict[str, Any]:
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                row = await (await db.execute(
                    "SELECT * FROM alert_rules WHERE service_id = ?", (service_id,))).fetchone()
        if row is None:
            return {"service_id": service_id, **DEFAULT_RULES}
        return dict(row)

    async def set_rules(self, service_id: str, rules: dict[str, Any]) -> dict[str, Any]:
        cur_rules = await self.get_rules(service_id)
        merged = {
            "on_new": int(bool(rules.get("on_new", cur_rules["on_new"]))),
            "on_regression": int(bool(rules.get("on_regression", cur_rules["on_regression"]))),
            "notify_warnings": int(bool(rules.get("notify_warnings", cur_rules["notify_warnings"]))),
            "spike_per_hour": max(0, min(int(rules.get("spike_per_hour", cur_rules["spike_per_hour"])), 100000)),
            "cooldown_sec": max(10, min(int(rules.get("cooldown_sec", cur_rules["cooldown_sec"])), 86400)),
        }
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    """
                    INSERT INTO alert_rules (service_id, on_new, on_regression, notify_warnings,
                                             spike_per_hour, cooldown_sec)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(service_id) DO UPDATE SET
                        on_new = excluded.on_new, on_regression = excluded.on_regression,
                        notify_warnings = excluded.notify_warnings,
                        spike_per_hour = excluded.spike_per_hour, cooldown_sec = excluded.cooldown_sec
                    """,
                    (service_id, *merged.values()),
                )
                await db.commit()
        return {"service_id": service_id, **merged}


    async def delete_service(self, service_id: str) -> bool:
        deleted = await super().delete_service(service_id)
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute("DELETE FROM events WHERE service_id = ?", (service_id,))
                await db.execute("DELETE FROM alert_rules WHERE service_id = ?", (service_id,))
                await db.execute("DELETE FROM errors WHERE service_id = ?", (service_id,))
                await db.commit()
        return deleted
