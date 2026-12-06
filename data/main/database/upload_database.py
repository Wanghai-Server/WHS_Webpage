"""上传文件台账数据库（基于 sqlite3）。

每一条记录对应一个「用户上传过的文件」：头像、考试附件/附图/文档、维基媒体、
Markdown 媒体，以及 docx/xlsx 导入时落盘的图片。用于：

- 用户配额统计（总容量 / 当月容量）；
- 用户在设置中查看并删除自己上传过的文件；
- 删除账号 / 清理孤儿文件时按记录回收磁盘文件。

数据库文件统一由 :class:`BasicDatabase` 规范化到 ``data/database/upload_data.db``。
"""
import datetime
from typing import Any

from .user_database import UserDatabase

UPLOAD_TABLE_COLUMNS: dict[str, str] = {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "uid": "INTEGER NOT NULL",                    # 上传者 uid
    "kind": "TEXT NOT NULL",                      # 上传类别（见 upload_store.UPLOAD_DIRS）
    "filename": "TEXT NOT NULL",                  # 落盘文件名（服务端生成，唯一）
    "original_name": "TEXT NOT NULL DEFAULT ''",  # 客户端原始文件名（仅展示）
    "size": "INTEGER NOT NULL DEFAULT 0",         # 字节数
    "sha256": "TEXT NOT NULL DEFAULT ''",         # 内容哈希（去重/审计用）
    "created_at": "TEXT NOT NULL",                # ISO 本地时间
}


class UploadDatabase(UserDatabase):
    """记录用户上传文件的 sqlite3 数据库。"""

    TABLE_NAME = "uploads"
    TABLE_COLUMNS = UPLOAD_TABLE_COLUMNS

    def __init__(self, database_path: str = "upload_data.db") -> None:
        super().__init__(database_path)

    def connect(self) -> None:
        super().connect()
        self._conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{self.TABLE_NAME}_uid ON {self.TABLE_NAME}(uid)"
        )
        self._conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{self.TABLE_NAME}_created ON {self.TABLE_NAME}(created_at)"
        )
        self._conn.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{self.TABLE_NAME}_file "
            f"ON {self.TABLE_NAME}(filename)"
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # 写入 / 查询
    # ------------------------------------------------------------------
    def add(
        self,
        uid: int,
        kind: str,
        filename: str,
        size: int,
        original_name: str = "",
        sha256: str = "",
    ) -> int:
        """登记一条上传记录，返回自增 id。"""
        cursor = self._conn.execute(
            f"INSERT INTO {self.TABLE_NAME} "
            f"(uid, kind, filename, original_name, size, sha256, created_at) "
            f"VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                int(uid),
                str(kind),
                str(filename),
                str(original_name or ""),
                int(size),
                str(sha256 or ""),
                datetime.datetime.now().isoformat(timespec="seconds"),
            ),
        )
        self._conn.commit()
        return int(cursor.lastrowid)

    def get(self, upload_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            f"SELECT * FROM {self.TABLE_NAME} WHERE id = ?", (int(upload_id),)
        ).fetchone()
        return self._row_to_dict(row)

    def get_by_filename(self, filename: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            f"SELECT * FROM {self.TABLE_NAME} WHERE filename = ?", (str(filename),)
        ).fetchone()
        return self._row_to_dict(row)

    def list_for_user(self, uid: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            f"SELECT * FROM {self.TABLE_NAME} WHERE uid = ? ORDER BY id DESC", (int(uid),)
        ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def delete(self, upload_id: int) -> dict[str, Any] | None:
        """删除记录并返回被删除的行（不存在返回 None）。"""
        row = self.get(upload_id)
        if row is None:
            return None
        self._conn.execute(f"DELETE FROM {self.TABLE_NAME} WHERE id = ?", (int(upload_id),))
        self._conn.commit()
        return row

    def delete_for_user(self, uid: int) -> list[dict[str, Any]]:
        """删除某用户的全部记录并返回（注销账号用）。"""
        rows = self.list_for_user(uid)
        if rows:
            self._conn.execute(f"DELETE FROM {self.TABLE_NAME} WHERE uid = ?", (int(uid),))
            self._conn.commit()
        return rows

    # ------------------------------------------------------------------
    # 配额统计
    # ------------------------------------------------------------------
    def total_bytes(self, uid: int) -> int:
        row = self._conn.execute(
            f"SELECT COALESCE(SUM(size), 0) AS n FROM {self.TABLE_NAME} WHERE uid = ?",
            (int(uid),),
        ).fetchone()
        return int(row["n"] or 0)

    def bytes_since(self, uid: int, since_iso: str) -> int:
        row = self._conn.execute(
            f"SELECT COALESCE(SUM(size), 0) AS n FROM {self.TABLE_NAME} "
            f"WHERE uid = ? AND created_at >= ?",
            (int(uid), str(since_iso)),
        ).fetchone()
        return int(row["n"] or 0)

    def count_for_user(self, uid: int) -> int:
        row = self._conn.execute(
            f"SELECT COUNT(*) AS n FROM {self.TABLE_NAME} WHERE uid = ?", (int(uid),)
        ).fetchone()
        return int(row["n"] or 0)

    def list_all(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            f"SELECT * FROM {self.TABLE_NAME} ORDER BY id DESC"
        ).fetchall()
        return [self._row_to_dict(row) for row in rows]
