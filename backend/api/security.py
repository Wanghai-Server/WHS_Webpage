"""用户安全设置接口：登录记录、最近会话、退出所有设备。"""
from fastapi import APIRouter, Depends, Response

from main import (
    _error_response,
    bump_token_version,
    can_manage_user,
    clear_auth_cookies,
    get_current_user,
    security_db,
    user_db,
)
from ip_security import mask_ip

router = APIRouter()


def _public_login(row: dict) -> dict:
    return {
        "id": int(row.get("id") or 0),
        "ip": mask_ip(str(row.get("ip") or "unknown")),
        "country_code": row.get("country_code") or "",
        "region": row.get("region") or "",
        "city": row.get("city") or "",
        "result": row.get("result") or "",
        "reason": row.get("reason") or "",
        "risk": row.get("risk") or "",
        "created_at": int(row.get("created_at") or 0),
    }


def _public_session(row: dict, index: int) -> dict:
    key = str(row.get("session_key") or "")
    return {
        "id": key[:16] or f"session-{index}",
        "ip": mask_ip(str(row.get("last_ip") or row.get("initial_ip") or "unknown")),
        "country_code": row.get("country_code") or "",
        "region": row.get("region") or "",
        "city": row.get("city") or "",
        "created_at": int(row.get("created_at") or 0),
        "last_seen": int(row.get("last_seen") or 0),
    }


@router.get("/api/user/security/logins")
def login_records(user: dict | None = Depends(get_current_user)):
    if user is None:
        return _error_response("unauthorized", 401)
    rows = security_db.list_login_events(int(user["uid"]), limit=20)
    return {"logins": [_public_login(row) for row in rows]}


@router.get("/api/user/security/sessions")
def sessions(user: dict | None = Depends(get_current_user)):
    if user is None:
        return _error_response("unauthorized", 401)
    rows = security_db.list_sessions(int(user["uid"]), limit=20)
    return {"sessions": [_public_session(row, i) for i, row in enumerate(rows)]}


@router.post("/api/user/security/logout_all")
def logout_all(response: Response, user: dict | None = Depends(get_current_user)):
    if user is None:
        return _error_response("unauthorized", 401)
    bump_token_version(int(user["uid"]))
    clear_auth_cookies(response)
    return {"success": True}


@router.get("/api/admin/security/logins")
def admin_login_records(uid: int = 0, user: dict | None = Depends(get_current_user)):
    """管理员查看指定用户最近登录记录；仅用于安全审计，不返回原始 IP。"""
    if user is None:
        return _error_response("unauthorized", 401)
    if int(user.get("permission") or 0) < 3:
        return _error_response("permission_denied", 403)
    if uid <= 0 or user_db.get_user(uid=uid) is None:
        return _error_response("user_not_found", 404)
    if not can_manage_user(user, uid):
        return _error_response("permission_denied", 403)
    rows = security_db.list_login_events(int(uid), limit=50)
    return {"uid": int(uid), "logins": [_public_login(row) for row in rows]}
