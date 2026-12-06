"""上传文件台账与配额：目录定义、登记、配额校验、删除、用量统计。

调用关系：
- 各上传端点（头像 / 考试 / 维基 / Markdown）在成功落盘后调用
  :func:`register_upload` 登记一条记录；
- 删除端点调用 :func:`delete_upload`（权限由路由层校验）；
- 配额在落盘前用 :func:`enforce_quota` 校验（permission=4 不受限）。

本模块不在导入期依赖 ``main``（避免循环导入），运行期通过 :func:`_db`
取 ``main.upload_db``。
"""
import datetime
import hashlib
import threading
from contextlib import contextmanager
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 上传目录（与 README §10 一致）
AVATAR_DIR = PROJECT_ROOT / "data" / "avatar"
EXAM_UPLOAD_DIR = PROJECT_ROOT / "data" / "exam_upload"
EXAM_IMAGE_DIR = PROJECT_ROOT / "data" / "exam_image"
WIKI_UPLOAD_DIR = PROJECT_ROOT / "data" / "wiki_upload"
MARKDOWN_UPLOAD_DIR = PROJECT_ROOT / "data" / "markdown_upload"

# kind -> 落盘目录；kind 同时写入 uploads 表
UPLOAD_DIRS: dict[str, Path] = {
    "avatar": AVATAR_DIR,
    "exam_attachment": EXAM_UPLOAD_DIR,
    "exam_image": EXAM_IMAGE_DIR,
    "exam_doc": EXAM_IMAGE_DIR,
    "wiki": WIKI_UPLOAD_DIR,
    "wiki_import": WIKI_UPLOAD_DIR,
    "markdown": MARKDOWN_UPLOAD_DIR,
}

# 配额：每个用户总计 10GiB、自然月 1GiB；permission=4 不受限
TOTAL_QUOTA_BYTES = 10 * 1024 ** 3
MONTHLY_QUOTA_BYTES = 1 * 1024 ** 3
UNLIMITED_PERMISSION = 4


class UploadError(Exception):
    """带错误码的上传错误，由 main 的全局处理器翻译成双语响应。"""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _db():
    """运行期取上传台账数据库实例（避免导入期循环依赖）。"""
    from main import upload_db

    return upload_db


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def month_start_iso() -> str:
    """当前自然月 1 日 00:00（本地时间）的 ISO 字符串，用于月度配额。"""
    now = datetime.datetime.now()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(
        timespec="seconds"
    )


def is_unlimited(user: dict | None) -> bool:
    """permission=4（owner）不限制上传容量。"""
    return int((user or {}).get("permission") or 0) >= UNLIMITED_PERMISSION


def enforce_quota(user: dict, size: int) -> None:
    """校验该用户是否还能再上传 ``size`` 字节。

    :raises UploadError: ``upload_quota_exceeded``（总计）或
        ``upload_monthly_quota_exceeded``（当月）。
    """
    if is_unlimited(user):
        return
    uid = int(user["uid"])
    size = max(0, int(size))
    db = _db()
    if db.total_bytes(uid) + size > TOTAL_QUOTA_BYTES:
        raise UploadError("upload_quota_exceeded")
    if db.bytes_since(uid, month_start_iso()) + size > MONTHLY_QUOTA_BYTES:
        raise UploadError("upload_monthly_quota_exceeded")


# 单进程 uvicorn 下用进程锁串行化「查配额 + 写盘 + 登记台账」。
# 注意：这只能解决单进程竞态；若未来多 worker，需改成台账预扣/事务。
_QUOTA_LOCK = threading.RLock()


@contextmanager
def upload_quota_guard(user: dict, size: int):
    """在上传临界区内校验配额；调用方必须在 with 块内完成落盘与登记。"""
    with _QUOTA_LOCK:
        enforce_quota(user, size)
        yield


def save_upload_atomic(
    user: dict,
    kind: str,
    directory: Path,
    filename: str,
    data: bytes,
    original_name: str = "",
) -> Path:
    """配额校验 + 落盘 + 台账登记在同一临界区完成（M-3）。

    单进程下防止并发请求同时通过配额检查；多 worker 部署仍需数据库预扣，
    但当前项目使用单进程 uvicorn。
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    with _QUOTA_LOCK:
        enforce_quota(user, len(data))
        try:
            path.write_bytes(data)
            register_upload(
                user,
                kind,
                filename,
                len(data),
                original_name=original_name,
                data=data,
            )
        except Exception:
            if path.is_file():
                try:
                    path.unlink()
                except OSError:
                    pass
            raise
    return path


def register_upload(
    user: dict,
    kind: str,
    filename: str,
    size: int,
    original_name: str = "",
    data: bytes | None = None,
) -> int:
    """登记一条上传记录（在文件已落盘之后调用）。返回记录 id。"""
    if kind not in UPLOAD_DIRS:
        raise ValueError(f"未知的上传类别: {kind!r}")
    return _db().add(
        int(user["uid"]),
        kind,
        str(filename),
        int(size),
        original_name=original_name,
        sha256=sha256_bytes(data) if data is not None else "",
    )


def resolve_path(kind: str, filename: str) -> Path | None:
    """由 kind + 落盘文件名得到磁盘路径；非法 kind 返回 None。"""
    directory = UPLOAD_DIRS.get(kind)
    if directory is None:
        return None
    name = Path(filename).name
    if not name or name != filename:
        return None
    return directory / name


def delete_upload(upload_id: int) -> dict | None:
    """删除一条上传记录及其磁盘文件；返回被删除的记录（不存在返回 None）。"""
    db = _db()
    row = db.get(upload_id)
    if row is None:
        return None
    path = resolve_path(str(row.get("kind") or ""), str(row.get("filename") or ""))
    if path is not None and path.is_file():
        try:
            path.unlink()
        except OSError as exc:
            print(f"[upload] 删除文件失败 {path}: {exc}", flush=True)
    db.delete(upload_id)
    return row


def remove_all_for_user(uid: int) -> int:
    """注销账号时清理该用户全部上传文件，返回删除数量。"""
    db = _db()
    rows = db.delete_for_user(int(uid))
    for row in rows:
        path = resolve_path(str(row.get("kind") or ""), str(row.get("filename") or ""))
        if path is not None and path.is_file():
            try:
                path.unlink()
            except OSError:
                pass
    return len(rows)


def public_item(row: dict) -> dict:
    """台账记录的对外结构（不含服务器路径）。"""
    return {
        "id": int(row["id"]),
        "kind": row.get("kind") or "",
        "filename": row.get("filename") or "",
        "original_name": row.get("original_name") or "",
        "size": int(row.get("size") or 0),
        "created_at": row.get("created_at") or "",
    }


def usage_for(uid: int, target_user: dict | None = None) -> dict:
    """某用户的配额用量（``target_user`` 用于判断该用户是否为不限量的 owner）。"""
    db = _db()
    return {
        "total": db.total_bytes(int(uid)),
        "monthly": db.bytes_since(int(uid), month_start_iso()),
        "total_limit": TOTAL_QUOTA_BYTES,
        "monthly_limit": MONTHLY_QUOTA_BYTES,
        "unlimited": is_unlimited(target_user if target_user is not None else {"permission": 0}),
    }


# ---------------------------------------------------------------------------
# 历史文件补登记（功能上线前已存在、且能确定归属的文件）
# ---------------------------------------------------------------------------

_EXAM_ATTACHMENT_RE = None


def backfill_from_known_files() -> int:
    """把功能上线前已落盘、且能确定归属的文件补登记到台账（幂等）。

    - 头像：``users.avatar`` 字段记录了归属；
    - 考试附件：文件名形如 ``u<uid>_q<qid>_<uuid>.<ext>``，能解析出提交者；
    - 其余（维基 / Markdown / 试卷附图与文档）历史文件没有归属信息，无法补登记。
    """
    import re

    global _EXAM_ATTACHMENT_RE
    if _EXAM_ATTACHMENT_RE is None:
        _EXAM_ATTACHMENT_RE = re.compile(
            r"^u(\d+)_q\d+_[0-9a-f]+\.(jpg|png|webp|gif)$"
        )
    from main import upload_db, user_db

    known = {str(row.get("filename") or "") for row in upload_db.list_all()}
    added = 0

    for user in user_db.list_users():
        name = str(user.get("avatar") or "").strip()
        if not name or name in known:
            continue
        path = AVATAR_DIR / Path(name).name
        if not path.is_file():
            continue
        upload_db.add(
            int(user["uid"]), "avatar", path.name, path.stat().st_size, original_name="", sha256=""
        )
        known.add(path.name)
        added += 1

    if EXAM_UPLOAD_DIR.is_dir():
        for path in EXAM_UPLOAD_DIR.iterdir():
            if not path.is_file() or path.name in known:
                continue
            matched = _EXAM_ATTACHMENT_RE.match(path.name)
            if not matched:
                continue
            uid = int(matched.group(1))
            if user_db.get_user(uid=uid) is None:
                continue
            upload_db.add(
                uid, "exam_attachment", path.name, path.stat().st_size, original_name="", sha256=""
            )
            known.add(path.name)
            added += 1
    return added
