"""登录安全数据：登录事件、已知 IP、会话最近访问、异地登录挑战。

数据库文件统一由 :class:`BasicDatabase` 规范化到
``data/database/security_data.db``。原始 IP 只用于安全审计与风险判断，
用户侧展示由 API 层脱敏。
"""
from __future__ import annotations

import time
from typing import Any

from .user_database import UserDatabase

LOGIN_EVENT_COLUMNS: dict[str, str] = {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "uid": "INTEGER",
    "identifier_hash": "TEXT",
    "ip": "TEXT NOT NULL",
    "ip_version": "INTEGER",
    "country_code": "TEXT",
    "region": "TEXT",
    "city": "TEXT",
    "asn": "INTEGER",
    "result": "TEXT NOT NULL",
    "reason": "TEXT",
    "risk": "TEXT",
    "user_agent_hash": "TEXT",
    "created_at": "INTEGER NOT NULL",
}


class SecurityDatabase(UserDatabase):
    """安全审计库。

    以 ``login_events`` 作为主表复用 :class:`UserDatabase` 的建表/迁移逻辑；
    其余表在 ``connect()`` 中显式创建。
    """

    TABLE_NAME = "login_events"
    TABLE_COLUMNS = LOGIN_EVENT_COLUMNS

    def __init__(self, database_path: str = "security_data.db") -> None:
        super().__init__(database_path)

    def connect(self) -> None:
        super().connect()
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_ip_history (
                uid INTEGER NOT NULL,
                ip TEXT NOT NULL,
                ip_version INTEGER,
                country_code TEXT,
                region TEXT,
                city TEXT,
                asn INTEGER,
                latitude REAL,
                longitude REAL,
                first_seen INTEGER NOT NULL,
                last_seen INTEGER NOT NULL,
                success_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (uid, ip)
            )
            """
        )
        existing_ip_cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(user_ip_history)").fetchall()
        }
        for col_name, col_type in (("latitude", "REAL"), ("longitude", "REAL")):
            if col_name not in existing_ip_cols:
                self._conn.execute(
                    f"ALTER TABLE user_ip_history ADD COLUMN {col_name} {col_type}"
                )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_sessions (
                session_key TEXT PRIMARY KEY,
                uid INTEGER NOT NULL,
                initial_ip TEXT,
                last_ip TEXT,
                country_code TEXT,
                region TEXT,
                city TEXT,
                user_agent_hash TEXT,
                created_at INTEGER NOT NULL,
                last_seen INTEGER NOT NULL,
                revoked_at INTEGER
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS login_challenges (
                challenge_id TEXT PRIMARY KEY,
                uid INTEGER NOT NULL,
                ip TEXT NOT NULL,
                risk TEXT NOT NULL,
                reason TEXT,
                code_hash TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                consumed_at INTEGER
            )
            """
        )
        for sql in (
            "CREATE INDEX IF NOT EXISTS idx_login_events_uid_time "
            "ON login_events(uid, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_login_events_ip_time "
            "ON login_events(ip, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_user_ip_history_uid_time "
            "ON user_ip_history(uid, last_seen)",
            "CREATE INDEX IF NOT EXISTS idx_user_sessions_uid_time "
            "ON user_sessions(uid, last_seen)",
            "CREATE INDEX IF NOT EXISTS idx_login_challenges_expires "
            "ON login_challenges(expires_at)",
        ):
            self._conn.execute(sql)
        self._conn.commit()

    # ------------------------------------------------------------------
    # 登录事件 / 已知 IP
    # ------------------------------------------------------------------
    def add_login_event(
        self,
        *,
        uid: int | None,
        identifier_hash: str,
        ip: str,
        ip_version: int | None,
        geo: dict | None,
        result: str,
        reason: str = "",
        risk: str = "",
        user_agent_hash: str = "",
        created_at: int | None = None,
    ) -> int:
        geo = geo or {}
        cursor = self._conn.execute(
            """
            INSERT INTO login_events
                (uid, identifier_hash, ip, ip_version, country_code, region, city,
                 asn, result, reason, risk, user_agent_hash, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                None if uid is None else int(uid),
                str(identifier_hash or ""),
                str(ip or "unknown"),
                None if ip_version is None else int(ip_version),
                geo.get("country_code"),
                geo.get("region"),
                geo.get("city"),
                geo.get("asn"),
                str(result),
                str(reason or ""),
                str(risk or ""),
                str(user_agent_hash or ""),
                int(created_at or time.time()),
            ),
        )
        self._conn.commit()
        return int(cursor.lastrowid)

    def list_login_events(self, uid: int, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT id, ip, ip_version, country_code, region, city, result, reason,
                   risk, created_at
            FROM login_events
            WHERE uid = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (int(uid), max(1, min(int(limit), 100))),
        ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def upsert_known_ip(
        self,
        uid: int,
        ip: str,
        ip_version: int | None,
        geo: dict | None,
        now: int | None = None,
    ) -> None:
        geo = geo or {}
        now = int(now or time.time())
        self._conn.execute(
            """
            INSERT INTO user_ip_history
                (uid, ip, ip_version, country_code, region, city, asn,
                 latitude, longitude, first_seen, last_seen, success_count)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(uid, ip) DO UPDATE SET
                last_seen = excluded.last_seen,
                success_count = success_count + 1,
                ip_version = excluded.ip_version,
                country_code = COALESCE(excluded.country_code, country_code),
                region = COALESCE(excluded.region, region),
                city = COALESCE(excluded.city, city),
                asn = COALESCE(excluded.asn, asn),
                latitude = COALESCE(excluded.latitude, latitude),
                longitude = COALESCE(excluded.longitude, longitude)
            """,
            (
                int(uid),
                str(ip),
                None if ip_version is None else int(ip_version),
                geo.get("country_code"),
                geo.get("region"),
                geo.get("city"),
                geo.get("asn"),
                geo.get("latitude"),
                geo.get("longitude"),
                now,
                now,
            ),
        )
        self._conn.commit()

    def list_successful_ips(self, uid: int, since: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT uid, ip, ip_version, country_code, region, city, asn,
                   latitude, longitude, first_seen, last_seen, success_count
            FROM user_ip_history
            WHERE uid = ? AND last_seen >= ?
            ORDER BY last_seen DESC
            """,
            (int(uid), int(since)),
        ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    # ------------------------------------------------------------------
    # 会话
    # ------------------------------------------------------------------
    def create_session(
        self,
        *,
        session_key: str,
        uid: int,
        ip: str,
        ip_version: int | None,
        geo: dict | None,
        user_agent_hash: str = "",
        now: int | None = None,
    ) -> None:
        geo = geo or {}
        now = int(now or time.time())
        self._conn.execute(
            """
            INSERT INTO user_sessions
                (session_key, uid, initial_ip, last_ip, country_code, region, city,
                 user_agent_hash, created_at, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_key) DO UPDATE SET
                last_ip = excluded.last_ip,
                last_seen = excluded.last_seen,
                country_code = COALESCE(excluded.country_code, country_code),
                region = COALESCE(excluded.region, region),
                city = COALESCE(excluded.city, city)
            """,
            (
                str(session_key),
                int(uid),
                str(ip),
                str(ip),
                geo.get("country_code"),
                geo.get("region"),
                geo.get("city"),
                str(user_agent_hash or ""),
                now,
                now,
            ),
        )
        self._conn.commit()

    def touch_session(self, session_key: str, ip: str, geo: dict | None, now: int | None = None) -> None:
        geo = geo or {}
        self._conn.execute(
            """
            UPDATE user_sessions
            SET last_ip = ?, last_seen = ?,
                country_code = COALESCE(?, country_code),
                region = COALESCE(?, region),
                city = COALESCE(?, city)
            WHERE session_key = ? AND revoked_at IS NULL
            """,
            (
                str(ip),
                int(now or time.time()),
                geo.get("country_code"),
                geo.get("region"),
                geo.get("city"),
                str(session_key),
            ),
        )
        self._conn.commit()

    def list_sessions(self, uid: int, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT session_key, initial_ip, last_ip, country_code, region, city,
                   user_agent_hash, created_at, last_seen, revoked_at
            FROM user_sessions
            WHERE uid = ? AND revoked_at IS NULL
            ORDER BY last_seen DESC
            LIMIT ?
            """,
            (int(uid), max(1, min(int(limit), 100))),
        ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    # ------------------------------------------------------------------
    # 异地登录挑战
    # ------------------------------------------------------------------
    def create_challenge(
        self,
        *,
        challenge_id: str,
        uid: int,
        ip: str,
        risk: str,
        reason: str,
        code_hash: str,
        ttl: int,
        now: int | None = None,
    ) -> None:
        now = int(now or time.time())
        self._conn.execute(
            """
            INSERT INTO login_challenges
                (challenge_id, uid, ip, risk, reason, code_hash,
                 attempts, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                str(challenge_id),
                int(uid),
                str(ip),
                str(risk),
                str(reason or ""),
                str(code_hash),
                now,
                now + int(ttl),
            ),
        )
        self._conn.commit()

    def get_challenge(self, challenge_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM login_challenges WHERE challenge_id = ?",
            (str(challenge_id),),
        ).fetchone()
        return self._row_to_dict(row)

    def increment_challenge_attempt(self, challenge_id: str) -> int:
        self._conn.execute(
            "UPDATE login_challenges SET attempts = attempts + 1 WHERE challenge_id = ?",
            (str(challenge_id),),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT attempts FROM login_challenges WHERE challenge_id = ?",
            (str(challenge_id),),
        ).fetchone()
        return int(row["attempts"] if row else 0)

    def consume_challenge(self, challenge_id: str, now: int | None = None) -> bool:
        cursor = self._conn.execute(
            "UPDATE login_challenges SET consumed_at = ? "
            "WHERE challenge_id = ? AND consumed_at IS NULL",
            (int(now or time.time()), str(challenge_id)),
        )
        self._conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # 保留期清理
    # ------------------------------------------------------------------
    def cleanup(self, *, login_days: int, session_days: int, ip_days: int) -> int:
        now = int(time.time())
        removed = 0
        for sql, cutoff in (
            ("DELETE FROM login_events WHERE created_at < ?", now - login_days * 86400),
            ("DELETE FROM user_sessions WHERE last_seen < ?", now - session_days * 86400),
            ("DELETE FROM user_ip_history WHERE last_seen < ?", now - ip_days * 86400),
            ("DELETE FROM login_challenges WHERE expires_at < ?", now),
        ):
            cursor = self._conn.execute(sql, (int(cutoff),))
            removed += int(cursor.rowcount or 0)
        self._conn.commit()
        return removed
