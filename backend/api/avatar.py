"""头像上传 / 读取路由。"""
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import FileResponse

from data.main.database.user_database import UserNotFoundError

from upload_store import save_upload_atomic
from image_utils import UnsupportedImageError, normalize_image

from main import (
    AVATAR_DIR,
    AVATAR_CONTENT_TYPES,
    MAX_AVATAR_SIZE,
    _error_response,
    can_manage_user,
    get_current_user,
    user_db,
)

router = APIRouter()


@router.post("/api/user/{uid}/avatar")
async def upload_avatar(uid: int, file: UploadFile = File(...), user: dict | None = Depends(get_current_user)):
    """上传头像：校验类型/大小/配额，落盘并更新 users.avatar（需本人或权限更高的管理员）。"""
    if user is None:
        return _error_response("unauthorized", 401)
    if not can_manage_user(user, uid):
        return _error_response("permission_denied", 403)
    ext = AVATAR_CONTENT_TYPES.get(file.content_type)
    if ext is None:
        return _error_response("avatar_unsupported_type", 400)
    data = await file.read(MAX_AVATAR_SIZE + 1)
    if len(data) > MAX_AVATAR_SIZE:
        return _error_response("avatar_too_large", 413)
    existing = user_db.get_user(uid=uid)
    if existing is None:
        raise UserNotFoundError(f"uid={uid} 的用户不存在")
    # 真实格式校验 + 重编码：Content-Type 由客户端决定不可信，这里按字节识别
    # 真实格式并重新编码，顺带丢弃追加在文件尾部的脚本（图片马）与超大像素图。
    try:
        data = normalize_image(data, max_edge=512, quality=85)
    except UnsupportedImageError:
        return _error_response("avatar_unsupported_type", 400)
    ext = ".jpg"
    filename = f"{uuid.uuid4().hex}{ext}"
    # 配额、落盘、台账登记在同一临界区完成（M-3）
    save_upload_atomic(
        existing,
        "avatar",
        AVATAR_DIR,
        filename,
        data,
        original_name=getattr(file, "filename", "") or "",
    )
    old = existing.get("avatar")
    if old:
        old_path = AVATAR_DIR / Path(old).name
        if old_path.is_file():
            old_path.unlink()
    user_db.update_user(uid, avatar=filename)
    return {"avatar": filename}


@router.get("/api/user/{uid}/avatar")
def get_avatar(uid: int):
    """读取头像；无头像时前端使用默认头像。"""
    user = user_db.get_user(uid=uid)
    if user is None:
        raise UserNotFoundError(f"uid={uid} 的用户不存在")
    avatar = user.get("avatar")
    if not avatar:
        return _error_response("avatar_not_found", 404)
    avatar_path = AVATAR_DIR / Path(avatar).name
    if not avatar_path.is_file():
        return _error_response("avatar_not_found", 404)
    return FileResponse(avatar_path)
