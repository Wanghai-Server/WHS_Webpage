"""用户认证路由：验证码 / 注册 / 登录 / 登出 / 当前用户 / 解锁 / 保存资料。"""
import asyncio
import hmac
import re
import secrets
import time
from datetime import date

from fastapi import APIRouter, Body, Depends, Request, Response
from fastapi.responses import JSONResponse

from data.main.database.user_database import UserNotFoundError

from main import (
    CODE_MAX_FAILURES,
    CODE_LOCK_SECONDS,
    CODE_TTL,
    EMAIL_RE,
    ERROR_MESSAGES,
    ERROR_STATUS,
    MC_NAME_RE,
    REGISTER_TICKETS,
    REGISTER_TICKET_TTL,
    SEND_COOLDOWN,
    USERNAME_RE,
    VERIFY_CODES,
    _clear_failures,
    _code_failures,
    _code_locked_until,
    _error_response,
    _find_by_identifier,
    _hash_password,
    _last_send_time,
    _password_needs_rehash,
    _public_user,
    _record_failure,
    _send_email,
    _token_secret,
    _verify_hcaptcha,
    _verify_password,
    bump_token_version,
    check_user_active,
    clear_auth_cookies,
    can_manage_user,
    get_current_user,
    login_account_limiter,
    login_ip_limiter,
    register_email_limiter,
    security_db,
    set_auth_cookies,
    user_db,
    user_info_db,
)
from geoip_service import geoip
from ip_security import hash_identifier, mask_ip, resolve_ip, session_key, user_agent_hash
from login_security import RiskDecision, assess_login
from security import SlidingWindowLimiter, client_ip

router = APIRouter()

# 昵称长度上限（M-12）
FULLNAME_MAX_LENGTH = 64

# 异地登录二次验证
CHALLENGE_TTL = 10 * 60
CHALLENGE_MAX_ATTEMPTS = 5
challenge_verify_limiter = SlidingWindowLimiter(10, 60)


def _challenge_hash(code: str) -> str:
    return hmac.new(_token_secret().encode(), f"login-challenge:{code}".encode(), "sha256").hexdigest()


def _challenge_code() -> str:
    return f"{secrets.randbelow(10 ** 6):06d}"


def _login_geo(request) -> tuple:
    info = resolve_ip(request) if request is not None else None
    address = info.address if info is not None else "unknown"
    geo = geoip.lookup(address)
    return info, address, geo


def _record_login_event(
    *,
    uid: int | None,
    identifier: str,
    address: str,
    version: int | None,
    geo: dict | None,
    result: str,
    reason: str = "",
    risk: str = "",
    request=None,
) -> None:
    try:
        security_db.add_login_event(
            uid=uid,
            identifier_hash=hash_identifier(identifier.lower()) if identifier else "",
            ip=address,
            ip_version=version,
            geo=geo,
            result=result,
            reason=reason,
            risk=risk,
            user_agent_hash=user_agent_hash(request) if request is not None else "",
        )
    except Exception as exc:  # noqa: BLE001 - 安全事件写入失败不应阻塞登录
        print(f"[login-security] 记录登录事件失败：{type(exc).__name__}: {exc}", flush=True)


def _safe_risk(uid: int, address: str, geo: dict | None) -> RiskDecision:
    try:
        return assess_login(uid, address, geo, security_db)
    except Exception as exc:  # noqa: BLE001 - GeoIP/安全库故障时降级，不阻塞正常登录
        print(f"[login-security] 风险判定失败：{type(exc).__name__}: {exc}", flush=True)
        return RiskDecision("unknown", "security_unavailable")


def _complete_login(
    user: dict,
    request,
    *,
    address: str,
    version: int | None,
    geo: dict | None,
    identifier: str,
    risk: RiskDecision,
    reason: str,
):
    _clear_failures(int(user["uid"]))
    response = JSONResponse(content={"user": _public_user(user)})
    token = set_auth_cookies(response, user, request)
    _record_login_event(
        uid=int(user["uid"]),
        identifier=identifier,
        address=address,
        version=version,
        geo=geo,
        result="success",
        reason=reason,
        risk=risk.level,
        request=request,
    )
    try:
        security_db.upsert_known_ip(int(user["uid"]), address, version, geo)
        security_db.create_session(
            session_key=session_key(token),
            uid=int(user["uid"]),
            ip=address,
            ip_version=version,
            geo=geo,
            user_agent_hash=user_agent_hash(request),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[login-security] 写入会话失败：{type(exc).__name__}: {exc}", flush=True)
    if risk.notify:
        try:
            asyncio.create_task(_notify_login(user, address, geo))
        except RuntimeError:
            pass
    return response


async def _notify_login(user: dict, address: str, geo: dict | None) -> None:
    email = str(user.get("email") or "")
    if not email:
        return
    location = " / ".join(
        part for part in (
            (geo or {}).get("country_code"),
            (geo or {}).get("region"),
            (geo or {}).get("city"),
        ) if part
    ) or "未知地区"
    body = (
        f"你的望海账号于 {time.strftime('%Y-%m-%d %H:%M:%S')} 从 {mask_ip(address)}"
        f"（{location}）登录。\n\n如果这不是你本人，请立即修改密码并退出所有设备。\n"
    )
    try:
        await asyncio.to_thread(_send_email, email, "望海账号异地登录提醒", body, "zh")
    except Exception as exc:  # noqa: BLE001
        print(f"[login-security] 提醒邮件失败：{type(exc).__name__}: {exc}", flush=True)


async def _start_challenge(
    user: dict,
    request,
    *,
    address: str,
    version: int | None,
    geo: dict | None,
    identifier: str,
    risk: RiskDecision,
):
    email = str(user.get("email") or "")
    if not email:
        return _error_response("email_send_failed", 502)
    challenge_id = secrets.token_urlsafe(32)
    code = _challenge_code()
    try:
        security_db.create_challenge(
            challenge_id=challenge_id,
            uid=int(user["uid"]),
            ip=address,
            risk=risk.level,
            reason=risk.reason,
            code_hash=_challenge_hash(code),
            ttl=CHALLENGE_TTL,
        )
        _record_login_event(
            uid=int(user["uid"]),
            identifier=identifier,
            address=address,
            version=version,
            geo=geo,
            result="challenged",
            reason=risk.reason,
            risk=risk.level,
            request=request,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[login-security] 创建登录挑战失败：{type(exc).__name__}: {exc}", flush=True)
        return _error_response("email_send_failed", 502)
    body = (
        f"你的望海账号尝试从 {mask_ip(address)}"
        f"（{(geo or {}).get('country_code') or '未知地区'}）登录。\n\n"
        f"验证码：{code}（{CHALLENGE_TTL // 60} 分钟内有效，请勿泄露）\n"
    )
    ok = await asyncio.to_thread(
        _send_email, email, "望海账号异地登录验证", body, "zh"
    )
    if not ok:
        return _error_response("email_send_failed", 502)
    return JSONResponse(
        status_code=ERROR_STATUS["login_ip_challenge"],
        content={
            "code": "login_ip_challenge",
            "message": ERROR_MESSAGES["login_ip_challenge"],
            "challenge_id": challenge_id,
            "expires_in": CHALLENGE_TTL,
        },
    )


@router.post("/api/user/send_code")
async def send_code(payload: dict = Body(...)):
    """向邮箱发送验证码；需先通过人机验证，防止被刷。"""
    hcaptcha_response = payload.get("hcaptcha_response") or ""
    if not await _verify_hcaptcha(hcaptcha_response):
        return _error_response("captcha_invalid", 400)
    email = (payload.get("email") or "").strip()
    if not EMAIL_RE.fullmatch(email):
        return _error_response("email_invalid", 400)

    now = time.time()
    if _code_locked_until.get(email, 0) > now:
        return _error_response("email_verify_locked", 429)
    if now - _last_send_time.get(email, 0) < SEND_COOLDOWN:
        return _error_response("send_code_too_frequent", 429)

    locale = (payload.get("locale") or "zh").strip()
    if locale not in ("zh", "en"):
        locale = "zh"

    code = f"{secrets.randbelow(10 ** 6):06d}"
    VERIFY_CODES[email] = {"code": code, "exp": now + CODE_TTL}
    _last_send_time[email] = now
    print(f"[verify-code] {email} -> {code}", flush=True)

    if locale == "zh":
        subject = "望海服务器邮箱验证码"
        # 注意：邮箱客户端摘要会折叠换行，验证码后紧跟的数字（如"5 分钟内有效"的 5）
        # 会与验证码粘连，让人误以为验证码多一位；因此用汉字"五"并加括号分隔。
        body = f"您的验证码是：{code}（五分钟内有效，请勿泄露）。\n"
    else:
        subject = "WHS Verification Code"
        body = f"Your verification code is: {code}.\n\nIt is valid for 5 minutes. Do not share it with anyone.\n"

    if not _send_email(email, subject, body, locale):
        # 发送失败：把刚写入内存的验证码与发送冷却一并回滚，允许用户立即重试
        VERIFY_CODES.pop(email, None)
        _last_send_time.pop(email, None)
        return _error_response("email_send_failed", 502)
    return {"success": True}


@router.get("/api/user/username_exists")
def username_exists(username: str = ""):
    """检查用户名是否已被占用。"""
    username = username.strip()
    if not USERNAME_RE.fullmatch(username):
        return _error_response("username_invalid", 400)
    return {"exists": user_db.get_user(username=username) is not None}


@router.get("/api/user/player_name_exists")
def player_name_exists(player_name: str = ""):
    """检查玩家名称（Minecraft 名称）是否已被占用。"""
    player_name = player_name.strip()
    if not USERNAME_RE.fullmatch(player_name):
        return _error_response("player_name_invalid", 400)
    return {"exists": user_info_db.player_name_exists(player_name)}


@router.post("/api/user/suggest_username")
def suggest_username(payload: dict = Body(...)):
    """基于 base 推荐一个未占用的 username；每次调用尽量返回不同结果（便于“刷新”）。"""
    base = re.sub(r"[^a-zA-Z0-9_]", "", (payload.get("base") or "").strip()) or "user"
    if user_db.get_user(username=base) is None:
        return {"username": base}
    for _ in range(100):
        candidate = f"{base}{secrets.randbelow(9999) + 1}"
        if user_db.get_user(username=candidate) is None:
            return {"username": candidate}
    i = 1
    while True:
        candidate = f"{base}{i}"
        if user_db.get_user(username=candidate) is None:
            return {"username": candidate}
        i += 1


@router.post("/api/user/register/email")
async def verify_register_email(payload: dict = Body(...), request: Request = None):
    """注册第一步：校验邮箱验证码，通过后在内存暂存一次性注册凭证（不写数据库）。

    验证码错误累计 5 次后锁定该邮箱 1 小时（发送与校验都会拒绝）；
    接口按 IP 限流并要求人机验证，防止被匿名刷（M-10）。
    """
    if request is not None:
        ip = client_ip(request)
        if not register_email_limiter.allow(f"register:{ip}"):
            return _error_response("register_rate_limited", 429)

    hcaptcha_response = payload.get("hcaptcha_response") or ""
    if not await _verify_hcaptcha(hcaptcha_response):
        return _error_response("captcha_invalid", 400)

    email = (payload.get("email") or "").strip()
    code = (payload.get("code") or "").strip()

    if not EMAIL_RE.fullmatch(email):
        return _error_response("email_invalid", 400)

    now = time.time()
    if _code_locked_until.get(email, 0) > now:
        return _error_response("email_verify_locked", 429)
    if user_db.get_user(email=email) is not None:
        return _error_response("email_exists", 409)

    rec = VERIFY_CODES.get(email)
    if not rec or rec["exp"] < now or rec["code"] != code:
        failures = _code_failures.get(email, 0) + 1
        if failures >= CODE_MAX_FAILURES:
            _code_failures.pop(email, None)
            _code_locked_until[email] = now + CODE_LOCK_SECONDS
            VERIFY_CODES.pop(email, None)
            return _error_response("email_verify_locked", 429)
        _code_failures[email] = failures
        return _error_response("code_invalid", 400)

    # 验证通过：消费验证码、清除失败计数，签发一次性注册凭证（默认 10 分钟）
    VERIFY_CODES.pop(email, None)
    _code_failures.pop(email, None)
    _code_locked_until.pop(email, None)
    for old_ticket, info in list(REGISTER_TICKETS.items()):
        if info["exp"] < now:
            REGISTER_TICKETS.pop(old_ticket, None)
    ticket = secrets.token_urlsafe(32)
    REGISTER_TICKETS[ticket] = {"email": email, "exp": now + REGISTER_TICKET_TTL}
    return {"ticket": ticket, "email": email, "expires_in": REGISTER_TICKET_TTL}


@router.post("/api/user/register")
async def register(payload: dict = Body(...), request: Request = None):
    """注册第二步：用第一步签发的凭证 + username + password 创建账号。

    email 取自凭证（第一步已校验验证码）；创建成功才消费凭证，
    用户名冲突等失败时凭证保留，便于前端「推荐用户名」后重试。
    成功后直接下发 HttpOnly 会话 Cookie（浏览器无需保存 token）。
    """
    ticket = (payload.get("ticket") or "").strip()
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""

    rec = REGISTER_TICKETS.get(ticket)
    if rec is None or rec["exp"] < time.time():
        REGISTER_TICKETS.pop(ticket, None)
        return _error_response("register_ticket_invalid", 400)
    if not USERNAME_RE.fullmatch(username):
        return _error_response("username_invalid", 400)
    if not re.fullmatch(r"[0-9a-f]{64}", password):
        return _error_response("password_invalid", 400)

    # 注册时不再自动注入 fullname（留空，之后在用户设置里填）
    # 重复邮箱 / 重复用户名会抛 EmailExistsError / UsernameExistsError，由异常处理器统一翻译
    email = rec["email"]
    uid = user_db.create_user(username, email, "", _hash_password(password))
    user_info_db.set_user_info(uid)  # 预建一行扩展信息（性别/生日默认为空）
    REGISTER_TICKETS.pop(ticket, None)
    created = user_db.get_user(uid=uid) or {"uid": uid, "username": username}
    body = {"uid": uid, "user": _public_user(created)}
    json_response = JSONResponse(content=body)
    token = set_auth_cookies(json_response, created, request)
    info, address, geo = _login_geo(request)
    version = info.version if info is not None else None
    try:
        security_db.create_session(
            session_key=session_key(token),
            uid=int(uid),
            ip=address,
            ip_version=version,
            geo=geo,
            user_agent_hash=user_agent_hash(request),
        )
        security_db.upsert_known_ip(int(uid), address, version, geo)
        _record_login_event(
            uid=int(uid), identifier=email, address=address, version=version,
            geo=geo, result="success", reason="register_success", risk="low", request=request,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[login-security] 注册会话记录失败：{type(exc).__name__}: {exc}", flush=True)
    return json_response


@router.post("/api/user/login")
async def login(payload: dict = Body(...), request: Request = None):
    """登录：账密模式（identifier + password）或邮箱验证码模式（email + code）。

    - 账密模式不要求人机验证（发码时才需要）；连续失败按账号/IP 限流；
    - 登录成功下发 HttpOnly 会话 Cookie；旧格式密码哈希会透明升级为 scrypt；
    - 用户不存在与密码错误统一返回 401 invalid_credentials（防账号枚举）；
    - 高风险异地登录在密码验证通过后才创建邮箱验证码挑战，避免账号枚举/邮件轰炸。
    """
    identifier = (payload.get("identifier") or "").strip()
    password = payload.get("password")
    code = payload.get("code")

    info, ip, geo = _login_geo(request)
    version = info.version if info is not None else None
    if not login_ip_limiter.allow(f"login-ip:{ip}"):
        return _error_response("login_rate_limited", 429)
    if identifier and not login_account_limiter.allow(f"login-acct:{identifier.lower()}"):
        return _error_response("login_rate_limited", 429)

    if code is not None:
        # 邮箱验证码模式
        if not EMAIL_RE.fullmatch(identifier):
            return _error_response("email_invalid", 400)
        user = user_db.get_user(email=identifier)
        if user is None:
            _record_login_event(
                uid=None, identifier=identifier, address=ip, version=version, geo=geo,
                result="failed", reason="invalid_credentials", request=request,
            )
            return _error_response("invalid_credentials", 401)
        err = check_user_active(user)
        if err:
            _record_login_event(
                uid=int(user["uid"]), identifier=identifier, address=ip, version=version,
                geo=geo, result="failed", reason=err, request=request,
            )
            return _error_response(err, ERROR_STATUS.get(err, 403))
        rec = VERIFY_CODES.get(identifier)
        if not rec or rec["exp"] < time.time() or rec["code"] != code:
            _record_login_event(
                uid=int(user["uid"]), identifier=identifier, address=ip, version=version,
                geo=geo, result="failed", reason="code_invalid", request=request,
            )
            if _record_failure(user["uid"], "code"):
                return _error_response("login_rate_limited", 429)
            return _error_response("code_invalid", 400)
        VERIFY_CODES.pop(identifier, None)
        risk = _safe_risk(int(user["uid"]), ip, geo)
        return _complete_login(
            user, request, address=ip, version=version, geo=geo,
            identifier=identifier, risk=risk, reason=risk.reason,
        )
    elif password is not None:
        # 账密模式：email / UID / username
        user = _find_by_identifier(identifier)
        if user is None or not _verify_password(user["password"], password):
            _record_login_event(
                uid=None if user is None else int(user["uid"]), identifier=identifier,
                address=ip, version=version, geo=geo, result="failed",
                reason="invalid_credentials", request=request,
            )
            if user is not None and _record_failure(user["uid"], "password"):
                return _error_response("login_rate_limited", 429)
            return _error_response("invalid_credentials", 401)
        # 旧格式哈希：登录成功后透明升级为 scrypt（M-4）
        if _password_needs_rehash(user["password"]):
            user_db.update_user(user["uid"], password=_hash_password(password))
            user = user_db.get_user(uid=user["uid"]) or user
    else:
        return _error_response("invalid_credentials", 401)

    err = check_user_active(user)
    if err:
        return _error_response(err, ERROR_STATUS.get(err, 403))
    risk = _safe_risk(int(user["uid"]), ip, geo)
    if password is not None and risk.challenge:
        return await _start_challenge(
            user, request, address=ip, version=version, geo=geo,
            identifier=identifier, risk=risk,
        )
    return _complete_login(
        user, request, address=ip, version=version, geo=geo,
        identifier=identifier, risk=risk, reason=risk.reason,
    )


@router.post("/api/user/login/verify_ip")
async def verify_ip_login(payload: dict = Body(...), request: Request = None):
    """高风险异地登录的邮箱验证码二次验证。"""
    challenge_id = str(payload.get("challenge_id") or "").strip()
    code = str(payload.get("code") or "").strip()
    if not challenge_id or not code:
        return _error_response("login_ip_challenge_invalid", 400)
    info, ip, geo = _login_geo(request)
    version = info.version if info is not None else None
    if not challenge_verify_limiter.allow(f"challenge-ip:{ip}"):
        return _error_response("login_rate_limited", 429)
    challenge = security_db.get_challenge(challenge_id)
    if challenge is None:
        return _error_response("login_ip_challenge_invalid", 400)
    if int(challenge.get("consumed_at") or 0):
        return _error_response("login_ip_challenge_invalid", 400)
    if int(challenge.get("expires_at") or 0) < int(time.time()):
        return _error_response("login_ip_challenge_expired", 400)
    attempts = security_db.increment_challenge_attempt(challenge_id)
    if attempts > CHALLENGE_MAX_ATTEMPTS:
        return _error_response("login_rate_limited", 429)
    if not hmac.compare_digest(str(challenge.get("code_hash") or ""), _challenge_hash(code)):
        return _error_response("login_ip_challenge_invalid", 400)
    if not security_db.consume_challenge(challenge_id):
        return _error_response("login_ip_challenge_invalid", 400)
    user = user_db.get_user(uid=int(challenge["uid"]))
    if user is None:
        return _error_response("invalid_credentials", 401)
    err = check_user_active(user)
    if err:
        return _error_response(err, ERROR_STATUS.get(err, 403))
    risk = RiskDecision(str(challenge.get("risk") or "high"), "challenge_verified", notify=True)
    return _complete_login(
        user, request, address=ip, version=version, geo=geo,
        identifier=str(user.get("email") or ""), risk=risk,
        reason="challenge_verified",
    )

@router.post("/api/user/logout")
def logout(response: Response, user: dict | None = Depends(get_current_user)):
    """登出：递增会话版本（所有旧令牌立即失效）并清除 Cookie。"""
    if user is not None:
        bump_token_version(int(user["uid"]))
    clear_auth_cookies(response)
    return {"success": True}


@router.get("/api/user/me")
def me(user: dict | None = Depends(get_current_user)):
    """返回当前登录用户（供前端刷新头像/用户态）。"""
    if user is None:
        return _error_response("unauthorized", 401)
    return _public_user(user)


@router.post("/api/user/{uid}/unlock")
def unlock_user(uid: int, user: dict | None = Depends(get_current_user)):
    """解锁指定账号；仅 permission >= 3（admin/owner）可操作，且不能解锁权限不低于自己的用户。"""
    if user is None:
        return _error_response("unauthorized", 401)
    if (user.get("permission") or 0) < 3:
        return _error_response("permission_denied", 403)
    target = user_db.get_user(uid=uid)
    if target is None:
        raise UserNotFoundError(f"uid={uid} 的用户不存在")
    if (user.get("permission") or 0) <= (target.get("permission") or 0):
        return _error_response("cannot_modify_higher_permission", 403)
    user_db.set_locked(uid, False)
    _clear_failures(uid)
    return {"success": True}


def _can_manage(actor: dict, target_uid: int) -> bool:
    """本人，或操作者权限严格高于目标用户（M-14 / C-2）。"""
    return can_manage_user(actor, target_uid)


@router.post("/api/user/{uid}/info")
def save_user_info(
    uid: int,
    payload: dict = Body(...),
    user: dict | None = Depends(get_current_user),
):
    """保存用户信息（fullname + 性别 + 生日）；需本人或「权限更高」的管理员。

    注意：``username`` / ``player_name`` 不再由本接口修改（H-8）——玩家名只能通过
    考试流程绑定并由管理员复核，用户名注册后固定。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    if not _can_manage(user, uid):
        return _error_response("permission_denied", 403)
    if user_db.get_user(uid=uid) is None:
        raise UserNotFoundError(f"uid={uid} 的用户不存在")

    gender = payload.get("gender")
    if gender not in (None, "male", "female"):
        return _error_response("gender_invalid", 400)

    def _parse_birth(v):
        if v is None or v == "":
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            raise ValueError

    try:
        year = _parse_birth(payload.get("birthday_year"))
        month = _parse_birth(payload.get("birthday_month"))
        day = _parse_birth(payload.get("birthday_day"))
    except ValueError:
        return _error_response("birthday_invalid", 400)

    if year is not None and not (1900 <= year <= 2100):
        return _error_response("birthday_invalid", 400)
    if month is not None and not (1 <= month <= 12):
        return _error_response("birthday_invalid", 400)
    if day is not None and not (1 <= day <= 31):
        return _error_response("birthday_invalid", 400)
    # 级联约束：上级为空时下级必须为空
    if year is None:
        month = None
    if month is None:
        day = None

    # 真实日期 + 不能是未来：只填到年时校验年份不超过今年，
    # 年月日都填时按真实日历校验（如 2 月 30 日非法）。
    today = date.today()
    if year is not None:
        if year > today.year:
            return _error_response("birthday_invalid", 400)
        if month is not None and day is not None:
            try:
                birthday = date(year, month, day)
            except ValueError:
                return _error_response("birthday_invalid", 400)
            if birthday > today:
                return _error_response("birthday_invalid", 400)

    fullname = payload.get("fullname")
    if fullname is not None:
        fullname = str(fullname).strip()
        if len(fullname) > FULLNAME_MAX_LENGTH:
            return _error_response("invalid_parameter", 422)
        user_db.update_user(uid, fullname=fullname)

    user_info_db.set_user_info(
        uid,
        birthday_year=year,
        birthday_month=month,
        birthday_day=day,
        gender=gender,
    )
    return {"success": True}
