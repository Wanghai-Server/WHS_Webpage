"""全站 Markdown 编辑器上传接口。

- 上传：``POST /api/markdown/upload``（要求 ``permission >= 1``），文件保存到
  ``data/markdown_upload/``（已 gitignore），以随机 UUID 文件名避免覆盖 / 穿越；
  落盘前校验每用户配额，落盘后登记到上传台账（可查看 / 删除 / 统计用量）；
- 读取：``GET /api/markdown/upload/{filename}``（公开，供 Markdown 渲染播放，
  响应带 ``nosniff`` 与内联 Content-Disposition）。

文件类型、大小限制与 Wiki 媒体上传完全一致（见 :mod:`api.media_upload`）。
"""
from pathlib import Path

from fastapi import APIRouter, Depends, File, UploadFile

from api.media_upload import (
    ALLOWED_EXTS,
    file_ext,
    media_type,
    original_name,
    read_upload,
    save_upload,
    serve_upload,
    size_limit,
)
from main import _error_response, get_current_user
from upload_store import enforce_quota, register_upload

router = APIRouter()

# 与 Wiki 分开存放：Markdown 编辑器上传的文件进入独立目录
MARKDOWN_UPLOAD_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "markdown_upload"


@router.post("/api/markdown/upload")
async def markdown_upload(
    file: UploadFile = File(...),
    user: dict | None = Depends(get_current_user),
):
    """上传 Markdown 编辑器使用的媒体文件，返回可写入 Markdown 的 URL。

    - 要求 ``permission >= 1``（游客不可上传）；
    - 按类型限制大小（图片 5MB / 视频 50MB / 音频 20MB）；
    - 落盘前校验用户上传配额，落盘后登记上传台账。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    if int(user.get("permission") or 0) < 1:
        return _error_response("permission_denied", 403)
    ext = file_ext(file.filename)
    if ext not in ALLOWED_EXTS:
        return _error_response("markdown_upload_unsupported", 400)
    data = await read_upload(file, size_limit(ext))
    if data is None:
        return _error_response("markdown_upload_too_large", 413)
    if not data:
        return _error_response("markdown_upload_unsupported", 400)
    # 配额必须在落盘前校验，避免超限文件写入磁盘（UploadError 由 main 统一处理）
    enforce_quota(user, len(data))
    name = save_upload(MARKDOWN_UPLOAD_DIR, data, ext)
    register_upload(
        user,
        "markdown",
        name,
        len(data),
        original_name=original_name(file.filename),
        data=data,
    )
    return {
        "success": True,
        "url": f"/api/markdown/upload/{name}",
        "type": media_type(ext),
        "original": original_name(file.filename),
    }


@router.get("/api/markdown/upload/{filename}")
def markdown_upload_file(filename: str):
    """读取已上传的 Markdown 媒体文件（公开）。"""
    return serve_upload(MARKDOWN_UPLOAD_DIR, filename, "markdown_upload_not_found")
