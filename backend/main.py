import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import smtplib
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from email.message import EmailMessage
from pathlib import Path

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

# 将项目根目录加入 sys.path，以便导入与 backend/ 同级的 data 包。
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from data import read_config, read_whs_config
from data.transit import recover_transit_file
from data.exam import (
    ExamConfigError,
    fill_blank_blanks,
    load_exam_config,
)
from data.main.database.exam_database import ExamDatabase
from data.main.database.feedback_database import FeedbackDatabase, FeedbackDatabaseError
from data.main.database.message_database import MessageDatabase
from data.main.database.user_database import (
    ERROR_MESSAGES as USER_DB_ERROR_MESSAGES,
    UserDatabase,
    UserDatabaseError,
    UserInfoDatabase,
)
from data.main.database.wiki_database import (
    ERROR_MESSAGES as WIKI_DB_ERROR_MESSAGES,
    WikiDatabase,
    WikiDatabaseError,
)
from data.main.database.upload_database import UploadDatabase
from data.main.database.security_database import SecurityDatabase

from security import (
    BoundedTTLDict,
    BodyLimitMiddleware,
    CSRF_COOKIE,
    CSRF_HEADER,
    SlidingWindowLimiter,
    TOKEN_COOKIE,
    apply_security_headers,
    client_ip,
    csrf_exempt,
    is_unsafe_method,
    parse_bool,
    request_is_https,
)
from upload_store import (
    AVATAR_DIR,
    EXAM_IMAGE_DIR,
    EXAM_UPLOAD_DIR,
    MARKDOWN_UPLOAD_DIR,
    WIKI_UPLOAD_DIR,
    UploadError,
)

# 用户数据库实例：随服务启动连接、随服务关闭释放。
user_db = UserDatabase()
user_info_db = UserInfoDatabase()
message_db = MessageDatabase()
exam_db = ExamDatabase()
wiki_db = WikiDatabase()
feedback_db = FeedbackDatabase()
upload_db = UploadDatabase()
security_db = SecurityDatabase()

# 认证请求的会话 last_ip 节流记录；避免每个请求写 SQLite。
from ip_security import AccessRecorder  # noqa: E402

access_recorder = AccessRecorder()

# MCDR 插件通信的 WS 命令服务：仅监听环回地址，端口与鉴权 token 来自 config.json。
from ws_server import WsCommandServer  # noqa: E402

_ws_config = read_config()
ws_server = WsCommandServer(
    "127.0.0.1",
    int(_ws_config.get("ws_port") or 8765),
    token=str(_ws_config.get("ws_token") or ""),
)

# GamesAI hub 的常驻 peer 连接：由 lifespan 启动 / 停止，供 /api/ai/* 使用。
from ai_peer import GamesAIPeer  # noqa: E402

ai_peer = GamesAIPeer()

# MCDR 每 5 分钟主动上报的服务器运行数据（数据来源：RCON `tick query` + `list`，见 mcdr2web 插件）。
# 由 ws_server 的 report_tps 指令处理器更新，/api/server/status 读取。
_SERVER_TPS_CACHE: dict = {
    "tps": None,
    "mspt": None,
    "healthy": None,
    "max": None,
    "updated_at": None,
}


async def _handle_report_tps(data) -> dict:
    """处理 MCDR 主动上报的 TPS/MSPT/玩家上限（每 tps_report_interval 秒一次，默认 5 分钟）。

    只接受合理范围内的数值，避免任意 WS 连接用非法类型污染公开的状态接口
    （例如给 max 传字符串会让 /api/server/status 抛 500）。
    """
    if not isinstance(data, dict):
        return {"success": False}

    def _number(value, low, high):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        value = float(value)
        return value if low <= value <= high else None

    tps = _number(data.get("tps"), 0.0, 1000.0)
    mspt = _number(data.get("mspt"), 0.0, 600000.0)
    max_players = _number(data.get("max"), 0, 100000)
    healthy = data.get("healthy")
    _SERVER_TPS_CACHE["tps"] = None if tps is None else round(tps, 2)
    _SERVER_TPS_CACHE["mspt"] = None if mspt is None else round(mspt, 2)
    _SERVER_TPS_CACHE["healthy"] = healthy if isinstance(healthy, bool) else None
    _SERVER_TPS_CACHE["max"] = None if max_players is None else int(max_players)
    _SERVER_TPS_CACHE["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    print(
        f"[server-status] MCDR 上报 TPS={_SERVER_TPS_CACHE['tps']} "
        f"MSPT={_SERVER_TPS_CACHE['mspt']} max={_SERVER_TPS_CACHE['max']}",
        flush=True,
    )
    return {"success": True}


ws_server.register("report_tps")(_handle_report_tps)

# 头像大小上限、允许的 MIME 类型（目录统一由 upload_store 定义）。
MAX_AVATAR_SIZE = 2 * 1024 * 1024  # 2MB
AVATAR_CONTENT_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/x-icon": ".ico",
    "image/vnd.microsoft.icon": ".ico",
}

# 考试附件（图片）大小上限、允许的 MIME 类型（目录统一由 upload_store 定义）。
MAX_EXAM_UPLOAD_SIZE = 20 * 1024 * 1024  # 20MB
EXAM_UPLOAD_CONTENT_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

# 试卷附图（题目/选项图片，管理员上传）大小上限、允许的 MIME 类型（目录由 upload_store 定义）。
MAX_EXAM_IMAGE_SIZE = 5 * 1024 * 1024  # 5MB
EXAM_IMAGE_CONTENT_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

# 试卷说明文档（仅 .docx，管理员上传），与附图共用 exam_image 目录。
MAX_EXAM_DOC_SIZE = 10 * 1024 * 1024  # 10MB

# 与数据层一致：邮箱 / 密码格式。
# 三段式邮箱：本地部分 + 单个@ + 域名(至少一个点)。
EMAIL_RE = re.compile(r"[a-zA-Z0-9_.-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+")
PASSWORD_RE = re.compile(r"^[\x00-\x7f]+$")
USERNAME_RE = re.compile(r"[a-zA-Z0-9_]+")
# Minecraft Java 官方玩家名：3–16 位，仅英文字母、数字、下划线。
MC_NAME_RE = re.compile(r"[a-zA-Z0-9_]{3,16}")

# 邮箱验证码：内存存储 email -> {code, exp}，TTL 5 分钟（有界，自动淘汰过期项）。
CODE_TTL = 300
VERIFY_CODES = BoundedTTLDict(max_entries=5000, default_ttl=CODE_TTL)

# 同一邮箱发送验证码的冷却时间（秒）。
SEND_COOLDOWN = 60
_last_send_time = BoundedTTLDict(max_entries=5000, default_ttl=SEND_COOLDOWN * 10)

# 登录失败计数：15 分钟窗口内累计 5 次则临时冷却（不再写库锁定账号）。
MAX_FAILURES = 5
LOGIN_FAILURE_WINDOW = 15 * 60
_login_failures = BoundedTTLDict(max_entries=5000, default_ttl=LOGIN_FAILURE_WINDOW)

# 限流器：登录（IP / 账号维度）、注册邮箱验证（IP 维度）、AI 接口（uid 维度）。
LOGIN_IP_LIMIT = 10          # 每 IP 每分钟
LOGIN_ACCOUNT_LIMIT = 10     # 每账号每 15 分钟
login_ip_limiter = SlidingWindowLimiter(LOGIN_IP_LIMIT, 60)
login_account_limiter = SlidingWindowLimiter(LOGIN_ACCOUNT_LIMIT, LOGIN_FAILURE_WINDOW)
REGISTER_EMAIL_IP_LIMIT = 10  # 每 IP 每分钟
register_email_limiter = SlidingWindowLimiter(REGISTER_EMAIL_IP_LIMIT, 60)

# 注册流程临时凭证：第一步校验邮箱验证码通过后暂存（不写数据库），
# 第二步创建账号时消费；ticket -> {email, exp}。
REGISTER_TICKET_TTL = 600
REGISTER_TICKETS = BoundedTTLDict(max_entries=5000, default_ttl=REGISTER_TICKET_TTL)

# 邮箱验证码连续错误锁定：同一邮箱连续错误 5 次后锁定 1 小时。
CODE_MAX_FAILURES = 5
CODE_LOCK_SECONDS = 3600
_code_failures = BoundedTTLDict(max_entries=5000, default_ttl=CODE_LOCK_SECONDS)
_code_locked_until = BoundedTTLDict(max_entries=5000, default_ttl=CODE_LOCK_SECONDS)

# 会话 Cookie：24 小时绝对有效期（服务端可通过 token_version 立即吊销）。
AUTH_TOKEN_TTL = 24 * 3600
AUTH_COOKIE_MAX_AGE = AUTH_TOKEN_TTL


def _config() -> dict:
    return read_config()


def _token_secret() -> str:
    """HMAC 签名密钥；缺失时直接失败（不再回退到硬编码默认值）。"""
    secret = str(_config().get("token_secret") or "")
    if not secret:
        raise RuntimeError(
            "config.json 缺少 token_secret：请写入至少 32 字节的随机值后再启动"
        )
    return secret


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def create_token(uid: int, version: int = 0, ttl: int = AUTH_TOKEN_TTL) -> str:
    """签发一个轻量 HMAC-SHA256 令牌（JWT 风格，无第三方依赖）。

    ``version`` 对应用户的 ``token_version``：改密 / 重置 / 登出时递增，
    使已签发的旧令牌立即失效。
    """
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {"uid": int(uid), "exp": int(time.time()) + int(ttl), "v": int(version)}
    h = _b64url(json.dumps(header, separators=(",", ":")).encode())
    p = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    sig = hmac.new(_token_secret().encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
    return f"{h}.{p}.{_b64url(sig)}"


def verify_token(token: str) -> dict | None:
    """校验令牌，有效则返回 payload，否则返回 None。"""
    try:
        h, p, s = token.split(".")
        expected = hmac.new(_token_secret().encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64url(expected), s):
            return None
        payload = json.loads(_b64url_decode(p))
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


def _token_version(user: dict | None) -> int:
    """用户当前的会话版本号（缺列/异常时按 0 处理）。"""
    try:
        return int((user or {}).get("token_version") or 0)
    except (TypeError, ValueError):
        return 0


def bump_token_version(uid: int) -> int:
    """递增会话版本，使该用户所有已签发令牌立即失效；返回新版本号。"""
    user = user_db.get_user(uid=uid)
    if user is None:
        return 0
    version = _token_version(user) + 1
    user_db.set_token_version(uid, version)
    return version


# ---------------------------------------------------------------------------
# 登录会话 Cookie（HttpOnly，避免 XSS 读取凭据）
# ---------------------------------------------------------------------------


def _auth_config() -> dict:
    raw = _config().get("auth")
    return raw if isinstance(raw, dict) else {}


def _cookie_secure(request: Request | None) -> bool:
    """Cookie 是否带 Secure：默认按请求 scheme 自动判断（反代看 X-Forwarded-Proto）。"""
    configured = _auth_config().get("cookie_secure")
    if configured is None or str(configured).strip().lower() == "auto":
        return request_is_https(request) if request is not None else True
    return parse_bool(configured, True)


def set_auth_cookies(response, user: dict, request: Request | None = None) -> str:
    """写入会话 Cookie（HttpOnly 令牌 + 可读 CSRF 令牌），返回新令牌。"""
    token = create_token(int(user["uid"]), _token_version(user))
    csrf = secrets.token_urlsafe(24)
    secure = _cookie_secure(request)
    response.set_cookie(
        TOKEN_COOKIE, token, max_age=AUTH_COOKIE_MAX_AGE, path="/",
        httponly=True, samesite="lax", secure=secure,
    )
    response.set_cookie(
        CSRF_COOKIE, csrf, max_age=AUTH_COOKIE_MAX_AGE, path="/",
        httponly=False, samesite="lax", secure=secure,
    )
    return token


def clear_auth_cookies(response) -> None:
    """清除会话 Cookie（登出 / 注销）。"""
    response.delete_cookie(TOKEN_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")


def _csrf_valid(request: Request) -> bool:
    """双提交 CSRF 校验：请求头必须与可读 Cookie 一致。"""
    cookie = request.cookies.get(CSRF_COOKIE) or ""
    header = request.headers.get(CSRF_HEADER) or ""
    if not cookie or not header:
        return False
    return hmac.compare_digest(cookie, header)


# scrypt 参数（stdlib，无第三方依赖）：16 MiB 内存，单次登录数十毫秒
SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024


def _hash_password(client_hash: str) -> str:
    """用 scrypt 存储前端传来的 sha256 哈希，格式 ``scrypt$N$r$p$salt$hash``。"""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        str(client_hash).encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
        maxmem=SCRYPT_MAXMEM,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64url(salt)}${_b64url(digest)}"


def _verify_password(stored: str, client_hash: str) -> bool:
    """校验密码；兼容旧 ``<salt>$<sha256>`` 格式（登录成功后由调用方透明升级）。"""
    stored = str(stored or "")
    if stored.startswith("scrypt$"):
        try:
            _, raw_n, raw_r, raw_p, raw_salt, raw_hash = stored.split("$")
            salt = _b64url_decode(raw_salt)
            expected = _b64url_decode(raw_hash)
            actual = hashlib.scrypt(
                str(client_hash).encode("utf-8"),
                salt=salt,
                n=int(raw_n),
                r=int(raw_r),
                p=int(raw_p),
                dklen=len(expected),
                maxmem=SCRYPT_MAXMEM,
            )
        except Exception:
            return False
        return hmac.compare_digest(actual, expected)
    try:
        salt, expected = stored.split("$", 1)
    except ValueError:
        return False
    actual = hashlib.sha256(f"{salt}{client_hash}".encode()).hexdigest()
    return hmac.compare_digest(actual, expected)


def _password_needs_rehash(stored: str) -> bool:
    """旧格式（非 scrypt）需要在登录成功后透明升级为 scrypt。"""
    return not str(stored or "").startswith("scrypt$")


def _public_user(user: dict) -> dict:
    """去除密码哈希等仅服务端使用的字段，只返回可对外暴露的内容。"""
    return {k: v for k, v in user.items() if k not in ("password", "token_version")}


def _find_by_identifier(identifier: str):
    """按 email / UID / username 查找用户。"""
    if not identifier:
        return None
    if identifier.isdigit():
        u = user_db.get_user(uid=int(identifier))
        if u:
            return u
    if EMAIL_RE.fullmatch(identifier):
        u = user_db.get_user(email=identifier)
        if u:
            return u
    return user_db.get_user(username=identifier)


class UserNotActiveError(Exception):
    """账号被封禁或锁定时抛出，携带错误码（account_banned / account_locked）。

    由全局异常处理器统一翻译成 403 + 双语错误体。
    """

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def check_user_active(user: dict | None) -> str | None:
    """复用函数：判断用户是否被封禁 / 锁定。

    :param user: 用户记录（可为 None）。
    :return: 正常返回 None；被封禁返回 ``"account_banned"``，
             被锁定返回 ``"account_locked"``。
    """
    if user is None:
        return None
    if user.get("banned"):
        return "account_banned"
    if user.get("locked"):
        return "account_locked"
    return None


def can_manage_user(actor: dict | None, target_uid: int) -> bool:
    """操作者是否有权管理目标用户：本人，或权限**严格高于**目标。

    统一了「本人或管理员」的判定，避免 permission=3 的管理员操作 owner
    或其他同级管理员（C-2 / M-14）。
    """
    if not actor:
        return False
    if int(actor["uid"]) == int(target_uid):
        return True
    target = user_db.get_user(uid=int(target_uid))
    if target is None:
        return False
    return int(actor.get("permission") or 0) > int(target.get("permission") or 0)


def get_current_user(request: Request, authorization: str = Header(None)):
    """FastAPI 依赖：解析当前登录用户；未登录返回 None。

    优先使用 ``Authorization: Bearer``（脚本 / API 客户端），否则回退到
    HttpOnly 会话 Cookie（浏览器）。两种方式都会校验 ``token_version``，
    因此改密 / 重置密码 / 登出后旧令牌立即失效。

    被封禁 / 锁定的账号在此统一拒绝（抛 UserNotActiveError -> 403 错误码），
    因此所有 ``Depends(get_current_user)`` 的受保护接口都会拦截。
    """
    # 支持 Bearer（脚本 / API 客户端）与 HttpOnly Cookie（浏览器）两种方式：
    # 先试 Bearer，无效再回退 Cookie（前端组件里遗留的占位头不会导致 401）。
    candidates = []
    if authorization and authorization.startswith("Bearer "):
        candidates.append(authorization[7:].strip())
    candidates.append(request.cookies.get(TOKEN_COOKIE) or "")
    for token in candidates:
        if not token:
            continue
        payload = verify_token(token)
        if payload is None:
            continue
        user = user_db.get_user(uid=payload.get("uid"))
        if user is None:
            continue
        if int(payload.get("v") or 0) != _token_version(user):
            continue
        err = check_user_active(user)
        if err:
            raise UserNotActiveError(err)
        try:
            access_recorder.record(security_db, int(user["uid"]), token, request)
        except Exception as exc:  # noqa: BLE001 - 访问记录失败不影响认证
            print(f"[ip-security] 记录会话访问失败：{type(exc).__name__}: {exc}", flush=True)
        return user
    return None


def _verify_hcaptcha_sync(response: str) -> bool:
    secret = _config().get("hcaptcha", {}).get("secret_key", "")
    if not secret or not response:
        return False
    data = urllib.parse.urlencode({"secret": secret, "response": response}).encode()
    req = urllib.request.Request("https://api.hcaptcha.com/siteverify", data=data)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read().decode())
        return bool(result.get("success"))
    except Exception as exc:
        print(f"[hcaptcha] siteverify 请求失败: {type(exc).__name__}: {exc}", flush=True)
        return False


async def _verify_hcaptcha(response: str) -> bool:
    return await asyncio.to_thread(_verify_hcaptcha_sync, response)


def _send_email(to: str, subject: str, body: str, locale: str = "zh") -> bool:
    """通过 SMTP 发送邮件；失败返回 False（不抛异常，由调用方降级处理）。

    分阶段打印日志（连接/登录/发送），并在 except 中输出完整 traceback，
    便于定位远程 SMTP 服务器在哪个阶段断开连接。
    """
    server = None
    try:
        smtp_public = read_whs_config().get("smtp", {})
        smtp_private = read_config().get("smtp", {})
        host = smtp_public.get("host") or "localhost"
        port = int(smtp_public.get("port") or 2000)
        sender_email = smtp_public.get("sender") or smtp_private.get("username") or "noreply@localhost"
        sender_name_map = smtp_public.get("sender_name") or {}
        sender_name = sender_name_map.get(locale) or sender_name_map.get("zh") or ""
        sender = f"{sender_name} <{sender_email}>" if sender_name else sender_email
        username = smtp_private.get("username") or ""
        password = smtp_private.get("password") or ""
        use_ssl = bool(smtp_public.get("use_ssl", False))

        msg = EmailMessage()
        msg["From"] = sender
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)

        server_cls = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
        print(f"[smtp] 连接 {host}:{port} (ssl={use_ssl}) ...", flush=True)
        # 注意：若服务器在握手/横幅阶段就断开（如 IP 被策略拦截），
        # 这里构造时即抛 SMTPServerDisconnected，登录尚未执行
        server = server_cls(host, port, timeout=10)
        print("[smtp] 连接成功（greeting 已读取）", flush=True)
        if username:
            print("[smtp] 登录中 ...", flush=True)
            try:
                server.login(username, password)
            except smtplib.SMTPNotSupportedError:
                # 本地调试 SMTP（如 SMTP/mail_server.py）不提供 AUTH 扩展：
                # 继续匿名发送即可，避免把「没有登录能力」当成发送失败。
                print("[smtp] 服务器不支持 AUTH，跳过登录（按匿名发送）", flush=True)
            else:
                print("[smtp] 登录成功", flush=True)
        print(f"[smtp] 发送到 {to} ...", flush=True)
        server.send_message(msg)
        print("[smtp] 已发送", flush=True)
        return True
    except Exception as exc:
        traceback.print_exc()
        print(f"[smtp] 发送失败: {type(exc).__name__}: {exc}", flush=True)
        return False
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                # 服务器可能已主动关闭连接（邮件其实已发出，QUIT 失败不算发送失败）
                try:
                    server.close()
                except Exception:
                    pass


def _record_failure(uid: int, kind: str) -> bool:
    """记录一次登录失败；窗口内达到上限返回 True（调用方按 429 处理）。

    不再写库锁定账号：锁定只能由管理员主动设置，避免攻击者用 5 次错密码
    锁死任意账号（账号锁定 DoS）。
    """
    key = f"{uid}:{kind}"
    now = time.time()
    entry = _login_failures.get(key) or {"count": 0, "first": now}
    if now - float(entry.get("first") or now) > LOGIN_FAILURE_WINDOW:
        entry = {"count": 0, "first": now}
    entry["count"] = int(entry.get("count") or 0) + 1
    _login_failures.set(key, entry, ttl=LOGIN_FAILURE_WINDOW)
    return entry["count"] >= MAX_FAILURES


def _clear_failures(uid: int) -> None:
    """登录成功后清零该账号的失败计数。"""
    for kind in ("password", "code"):
        _login_failures.pop(f"{uid}:{kind}", None)


# 汇总双语错误消息（数据库错误 + 后端错误）。
ERROR_MESSAGES = {
    **USER_DB_ERROR_MESSAGES,
    **WIKI_DB_ERROR_MESSAGES,
    "wiki_import_unsupported": {
        "zh": "只支持 .docx 和 .xlsx 文件",
        "en": "Only .docx and .xlsx files are supported",
    },
    "wiki_import_too_large": {
        "zh": "文件不能超过 30MiB",
        "en": "File must not exceed 30MiB",
    },
    "wiki_import_uncompressed_too_large": {
        "zh": "文档解压后过大，请拆分后再导入",
        "en": "The uncompressed document is too large; please split it",
    },
    "wiki_import_timeout": {
        "zh": "文档解析超时，请稍后重试",
        "en": "Document parsing timed out; please try again",
    },
    "wiki_import_too_many_cells": {
        "zh": "表格内容过多，请拆分后再导入",
        "en": "The spreadsheet has too many cells; please split it and try again",
    },
    "wiki_import_failed": {
        "zh": "无法解析该文件，请确认它是正常的 Word / Excel 文档",
        "en": "Could not parse the file; please make sure it is a valid Word or Excel document",
    },
    "wiki_import_unavailable": {
        "zh": "服务器未安装文档转换组件，请联系管理员",
        "en": "Document conversion is not available on the server; please contact the admin",
    },
    "avatar_too_large": {
        "zh": "头像大小不能超过 2MB",
        "en": "Avatar must not exceed 2MB",
    },
    "avatar_unsupported_type": {
        "zh": "头像仅支持 jpg / png / webp / ico",
        "en": "Avatar must be jpg, png, webp or ico",
    },
    "avatar_not_found": {
        "zh": "头像不存在",
        "en": "Avatar not found",
    },
    "code_invalid": {
        "zh": "验证码错误或已过期",
        "en": "Verification code is invalid or expired",
    },
    "register_ticket_invalid": {
        "zh": "注册验证已失效，请重新验证邮箱",
        "en": "Registration verification has expired, please verify your email again",
    },
    "email_verify_locked": {
        "zh": "该邮箱验证码错误次数过多，已锁定 1 小时，请稍后再试",
        "en": "Too many failed verification attempts; this email is locked for 1 hour",
    },
    "exam_profile_locked": {
        "zh": "考试已结束，玩家名已锁定，无法修改",
        "en": "The exam has ended and the player name is locked",
    },
    "captcha_invalid": {
        "zh": "人机验证未通过",
        "en": "Captcha verification failed",
    },
    "invalid_credentials": {
        "zh": "账号或密码错误",
        "en": "Invalid credentials",
    },
    "unauthorized": {
        "zh": "未登录或登录已过期",
        "en": "Unauthorized",
    },
    "invalid_parameter": {
        "zh": "请求参数不合法",
        "en": "Invalid request parameters",
    },
    "not_found": {
        "zh": "资源不存在",
        "en": "Resource not found",
    },
    "method_not_allowed": {
        "zh": "请求方法不允许",
        "en": "Method not allowed",
    },
    "http_error": {
        "zh": "请求处理失败",
        "en": "Request failed",
    },
    "internal_error": {
        "zh": "服务器内部错误",
        "en": "Internal server error",
    },
    "send_code_too_frequent": {
        "zh": "验证码发送过于频繁，请稍后再试",
        "en": "Verification code sent too frequently, please try again later",
    },
    "email_send_failed": {
        "zh": "验证码邮件发送失败，请稍后再试",
        "en": "Failed to send the verification email, please try again later",
    },
    "account_locked": {
        "zh": "账号已被锁定，请联系管理员解锁",
        "en": "Account locked, please contact an administrator to unlock",
    },
    "permission_denied": {
        "zh": "权限不足",
        "en": "Permission denied",
    },
    "map_members_only": {
        "zh": "在线地图仅对正式成员开放",
        "en": "The live map is available to members only",
    },
    "map_not_ready": {
        "zh": "服务器尚未部署在线地图",
        "en": "The live map has not been deployed yet",
    },
    "map_not_found": {
        "zh": "地图不存在",
        "en": "Map not found",
    },
    "map_upstream_error": {
        "zh": "地图服务暂时不可用",
        "en": "Map service is temporarily unavailable",
    },
    "transit_invalid": {
        "zh": "路线图数据不合法，请检查后重试",
        "en": "Invalid route map data, please check and retry",
    },
    "transit_conflict": {
        "zh": "路线图已被其他人修改，请解决冲突后重新保存",
        "en": "The route map was modified by someone else; resolve the conflicts and save again",
    },
    "transit_force_forbidden": {
        "zh": "只有服务器所有者可以强制并入改动",
        "en": "Only the server owner can force merge changes",
    },
    "transit_unavailable": {
        "zh": "路线图数据暂时不可用",
        "en": "Route map data is temporarily unavailable",
    },
    "transit_version_not_found": {
        "zh": "路线图版本不存在",
        "en": "Route map version not found",
    },
    "gender_invalid": {
        "zh": "性别选项不合法",
        "en": "Invalid gender option",
    },
    "birthday_invalid": {
        "zh": "生日格式不合法",
        "en": "Invalid birthday",
    },
    "account_banned": {
        "zh": "账号已被封禁，请联系管理员",
        "en": "Account banned, please contact an administrator",
    },
    "cannot_follow_self": {
        "zh": "不能关注自己",
        "en": "You cannot follow yourself",
    },
    "old_password_invalid": {
        "zh": "旧密码错误",
        "en": "Current password is incorrect",
    },
    "invalid_permission": {
        "zh": "权限值不合法（0~4 的整数）",
        "en": "Invalid permission value (integer 0-4)",
    },
    "cannot_ban_self": {
        "zh": "不能封禁自己",
        "en": "You cannot ban yourself",
    },
    "cannot_change_own_permission": {
        "zh": "不能修改自己的权限",
        "en": "You cannot change your own permission",
    },
    "cannot_modify_higher_permission": {
        "zh": "不能操作权限不低于自己的用户",
        "en": "You cannot manage users with permission equal or higher than yours",
    },
    "new_permission_higher": {
        "zh": "不能把用户权限设置得高于自己的权限",
        "en": "Cannot set a permission higher than your own",
    },
    "email_same": {
        "zh": "新邮箱不能与当前邮箱相同",
        "en": "New email must be different from the current one",
    },
    "message_content_empty": {
        "zh": "消息内容不能为空",
        "en": "Message content cannot be empty",
    },
    "message_title_empty": {
        "zh": "消息标题不能为空",
        "en": "Message title cannot be empty",
    },
    "exam_config_error": {
        "zh": "考试配置错误，请联系管理员",
        "en": "Exam config error, please contact an administrator",
    },
    "exam_config_invalid": {
        "zh": "试卷配置不合法，请检查后重试",
        "en": "Invalid exam configuration, please check and retry",
    },
    "exam_question_not_found": {
        "zh": "题目不存在",
        "en": "Question not found",
    },
    "exam_answer_invalid": {
        "zh": "答案格式不合法",
        "en": "Invalid answer format",
    },
    "exam_upload_not_allowed": {
        "zh": "该题不允许上传附件",
        "en": "Upload not allowed for this question",
    },
    "exam_upload_unsupported": {
        "zh": "仅支持上传图片（jpg/png/webp/gif）",
        "en": "Only jpg/png/webp/gif images are supported",
    },
    "exam_upload_too_large": {
        "zh": "附件大小不能超过 20MB",
        "en": "Attachment must not exceed 20MB",
    },
    "exam_image_unsupported": {
        "zh": "仅支持上传图片（jpg/png/webp/gif）",
        "en": "Only jpg/png/webp/gif images are supported",
    },
    "exam_image_too_large": {
        "zh": "图片大小不能超过 5MB",
        "en": "Image must not exceed 5MB",
    },
    "exam_image_not_found": {
        "zh": "图片不存在",
        "en": "Image not found",
    },
    "exam_doc_unsupported": {
        "zh": "仅支持上传 .docx 文档",
        "en": "Only .docx documents are supported",
    },
    "exam_doc_too_large": {
        "zh": "文档大小不能超过 10MB",
        "en": "Document must not exceed 10MB",
    },
    "exam_doc_not_found": {
        "zh": "文档不存在",
        "en": "Document not found",
    },
    "exam_not_finished": {
        "zh": "还有题目未作答，请完成全部题目",
        "en": "Some questions are not answered yet",
    },
    "exam_attempts_exhausted": {
        "zh": "答题次数已用完，无法再次作答",
        "en": "You have exhausted your attempts",
    },
    "exam_cannot_answer": {
        "zh": "当前不允许答题（次数已用完或已通过）",
        "en": "Not allowed to take the exam now",
    },
    "exam_profile_incomplete": {
        "zh": "请先完善个人信息",
        "en": "Please complete your profile first",
    },
    "exam_answers_not_found": {
        "zh": "该用户暂无答卷",
        "en": "No answer sheet found for this user",
    },
    "exam_score_invalid": {
        "zh": "分数不合法",
        "en": "Invalid score",
    },
    "exam_attachment_not_found": {
        "zh": "附件不存在",
        "en": "Attachment not found",
    },
    "exam_review_already_requested": {
        "zh": "本次答卷已提交过重审申请，请勿重复提交",
        "en": "A review request has already been submitted for this attempt",
    },
    "message_not_found": {
        "zh": "消息不存在",
        "en": "Message not found",
    },
    "alt_accounts_full": {
        "zh": "小号数量已达上限（最多两个）",
        "en": "Alt account limit reached (max 2)",
    },
    "premium_invalid": {
        "zh": "正版状态取值不合法",
        "en": "Invalid premium status",
    },
    "no_main_account": {
        "zh": "请先绑定主账号（游戏名称）",
        "en": "Please bind a main account first",
    },
    "feedback_not_found": {
        "zh": "反馈不存在",
        "en": "Feedback not found",
    },
    "feedback_title_empty": {
        "zh": "请填写反馈标题",
        "en": "Please enter a feedback title",
    },
    "feedback_title_too_large": {
        "zh": "反馈标题过长（最多 200 字符）",
        "en": "Feedback title is too long (max 200 characters)",
    },
    "feedback_content_empty": {
        "zh": "请填写反馈内容",
        "en": "Please enter feedback content",
    },
    "feedback_content_too_large": {
        "zh": "反馈内容过长（最多 100000 字符）",
        "en": "Feedback content is too long (max 100000 characters)",
    },
    "feedback_category_invalid": {
        "zh": "反馈分类不合法",
        "en": "Invalid feedback category",
    },
    "feedback_status_invalid": {
        "zh": "反馈状态不合法",
        "en": "Invalid feedback status",
    },
    "feedback_invalid_field": {
        "zh": "反馈内容格式不正确",
        "en": "Invalid feedback content",
    },
    "feedback_page_invalid": {
        "zh": "分页参数超出范围",
        "en": "Pagination parameter out of range",
    },
    "feedback_comment_empty": {
        "zh": "评论内容不能为空",
        "en": "Comment content cannot be empty",
    },
    "feedback_comment_too_large": {
        "zh": "评论内容过长（最多 20000 字符）",
        "en": "Comment content is too long (max 20000 characters)",
    },
    "markdown_upload_unsupported": {
        "zh": "该文件类型不支持上传",
        "en": "This file type cannot be uploaded",
    },
    "markdown_upload_too_large": {
        "zh": "文件超过大小限制（图片 5MB / 视频 50MB / 音频 20MB）",
        "en": "File exceeds the size limit (image 5MB / video 50MB / audio 20MB)",
    },
    "markdown_upload_not_found": {
        "zh": "文件不存在",
        "en": "File not found",
    },
    "project_not_found": {
        "zh": "工程不存在",
        "en": "Project not found",
    },
    "project_exists": {
        "zh": "工程名称已存在",
        "en": "A project with this name already exists",
    },
    "project_name_invalid": {
        "zh": "工程名称不能为空",
        "en": "Project name cannot be empty",
    },
    "project_name_too_large": {
        "zh": "工程名称过长（最多 32 个字符）",
        "en": "Project name is too long (max 32 characters)",
    },
    "project_player_invalid": {
        "zh": "请选择属于你的游戏账号",
        "en": "Please choose one of your own game accounts",
    },
    "project_already_claimed": {
        "zh": "你已经认领过这个工程",
        "en": "You have already claimed this project",
    },
    "project_not_claimed": {
        "zh": "该工程尚未被认领，无法完成",
        "en": "The project has not been claimed yet",
    },
    "project_completed": {
        "zh": "该工程已完成，无法继续操作",
        "en": "The project is already completed",
    },
    "project_permission_denied": {
        "zh": "没有权限执行此工程操作",
        "en": "You do not have permission for this project action",
    },
    "project_description_too_large": {
        "zh": "工程描述过长（最多 20000 个字符）",
        "en": "Project description is too long (max 20000 characters)",
    },
    "project_remark_too_large": {
        "zh": "工程备注过长（最多 500 个字符）",
        "en": "Project remark is too long (max 500 characters)",
    },
    "project_unavailable": {
        "zh": "工程服务暂时不可用（游戏服务器连接不可用）",
        "en": "Project service is temporarily unavailable (game server connection is offline)",
    },
    "ai_unavailable": {
        "zh": "AI 服务暂时不可用，请稍后再试",
        "en": "The AI service is temporarily unavailable, please try again later",
    },
    "ai_unsupported": {
        "zh": "当前 AI 服务版本不支持网页所需能力",
        "en": "The AI service does not support the capabilities this site needs",
    },
    "ai_disabled": {
        "zh": "AI 服务未对本网站开放",
        "en": "The AI service is not enabled for this site",
    },
    "ai_forbidden": {
        "zh": "你暂时没有使用 AI 的权限",
        "en": "You do not have permission to use the AI",
    },
    "ai_no_account": {
        "zh": "请先在个人中心绑定游戏账号",
        "en": "Please bind a game account in your profile first",
    },
    "ai_account_invalid": {
        "zh": "请选择属于你的游戏账号",
        "en": "Please choose one of your own game accounts",
    },
    "ai_no_session": {
        "zh": "你还没有在游戏中与 AI 对话过，请先在游戏里使用一次 AI",
        "en": "You have not talked to the AI in game yet; please use the in-game AI once first",
    },
    "ai_content_empty": {
        "zh": "请输入问题",
        "en": "Please enter a question",
    },
    "ai_content_too_long": {
        "zh": "问题过长（最多 32 KiB）",
        "en": "The question is too long (max 32 KiB)",
    },
    "ai_request_invalid": {
        "zh": "请求参数无效，请重试",
        "en": "Invalid request parameters, please try again",
    },
    "ai_busy": {
        "zh": "AI 正在处理上一轮对话，请稍后再试",
        "en": "The AI is still working on the previous round; please try again shortly",
    },
    "ai_timeout": {
        "zh": "AI 响应超时，请稍后再试",
        "en": "The AI response timed out, please try again later",
    },
    "ai_stream_too_large": {
        "zh": "本轮回答过长，已停止",
        "en": "This answer was too long and has been stopped",
    },
    "ai_cancel_failed": {
        "zh": "取消失败，本轮可能已经结束",
        "en": "Could not cancel; this round may have already ended",
    },
    "ai_cancelled": {
        "zh": "本轮已取消",
        "en": "This round was cancelled",
    },
    "ai_internal": {
        "zh": "AI 服务内部错误，请稍后再试",
        "en": "Internal AI service error, please try again later",
    },
    "ai_failed": {
        "zh": "AI 请求失败，请稍后再试",
        "en": "The AI request failed, please try again later",
    },
    "ai_rate_limited": {
        "zh": "AI 提问过于频繁（每分钟最多 3 次），请稍后再试",
        "en": "You are asking too frequently (max 3 per minute); please try again shortly",
    },
    "payload_too_large": {
        "zh": "请求体过大",
        "en": "Request body too large",
    },
    "csrf_invalid": {
        "zh": "请求校验失败，请刷新页面后重试",
        "en": "Request verification failed; please refresh the page and try again",
    },
    "login_rate_limited": {
        "zh": "尝试次数过多，请稍后再试",
        "en": "Too many attempts; please try again later",
    },
    "login_ip_challenge": {
        "zh": "检测到新地点登录，请输入邮箱验证码完成验证",
        "en": "A login from a new location was detected; enter the email code to continue",
    },
    "login_ip_challenge_invalid": {
        "zh": "验证码错误或已失效",
        "en": "Invalid or expired verification code",
    },
    "login_ip_challenge_expired": {
        "zh": "登录验证已过期，请重新登录",
        "en": "The login verification has expired; please log in again",
    },
    "register_rate_limited": {
        "zh": "请求过于频繁，请稍后再试",
        "en": "Too many requests; please try again later",
    },
    "exam_verify_pending": {
        "zh": "游戏账号正在等待管理员复核，通过后才能继续考试",
        "en": "Your game account is awaiting administrator review; you can continue the exam after approval",
    },
    "exam_verify_rejected": {
        "zh": "游戏账号复核未通过，请修改后重新提交",
        "en": "Your game account review was rejected; please update it and submit again",
    },
    "player_name_not_premium": {
        "zh": "该游戏名不是有效的正版账号名，请检查后重试",
        "en": "That game name is not a valid premium account name; please check and try again",
    },
    "player_name_verify_unavailable": {
        "zh": "暂时无法向 Mojang 验证该正版名，请稍后重试",
        "en": "Could not verify that premium name with Mojang right now; please try again later",
    },
    "alt_quota_exceeded": {
        "zh": "今年新建小号次数已用完（每年最多 2 个）",
        "en": "You have used up this year's alt account quota (max 2 per year)",
    },
    "upload_quota_exceeded": {
        "zh": "上传空间已满（总计最多 10GiB），请到设置中删除不需要的文件",
        "en": "Upload space is full (10GiB total); delete unneeded files in settings",
    },
    "upload_monthly_quota_exceeded": {
        "zh": "本月上传额度已用完（每月最多 1GiB），请下月再试或删除旧文件",
        "en": "This month's upload quota is used up (1GiB per month); delete old files or try next month",
    },
    "upload_not_found": {
        "zh": "文件不存在或已被删除",
        "en": "The file does not exist or has been deleted",
    },
    "exam_verification_not_found": {
        "zh": "该复核申请不存在",
        "en": "The verification request does not exist",
    },
    "exam_verification_invalid": {
        "zh": "复核参数无效",
        "en": "Invalid verification parameters",
    },
    "exam_answer_locked": {
        "zh": "该题已提交，不能重复作答",
        "en": "This question has already been submitted and cannot be answered again",
    },
    "exam_attachment_limit": {
        "zh": "本题附件数量已达上限",
        "en": "This question has reached its attachment limit",
    },
    "exam_objective_locked": {
        "zh": "客观题由系统自动判分，不允许人工改分",
        "en": "Objective questions are auto-graded and cannot be changed manually",
    },
    "exam_answer_required": {
        "zh": "该主观题尚未作答，不能改分",
        "en": "This subjective question has no answer yet and cannot be graded",
    },
    "exam_score_out_of_range": {
        "zh": "分数超出允许范围（0 ~ 剩余可给分数）",
        "en": "The score is outside the allowed range (0 to the remaining points)",
    },
}

# 错误码 -> HTTP 状态码。
ERROR_STATUS: dict[str, int] = {
    "username_invalid": 400,
    "player_name_invalid": 400,
    "email_invalid": 400,
    "password_invalid": 400,
    "username_exists": 409,
    "email_exists": 409,
    "player_name_exists": 409,
    "user_not_found": 404,
    "avatar_too_large": 413,
    "avatar_unsupported_type": 400,
    "avatar_not_found": 404,
    "code_invalid": 400,
    "register_ticket_invalid": 400,
    "email_verify_locked": 429,
    "captcha_invalid": 400,
    "invalid_credentials": 401,
    "unauthorized": 401,
    "send_code_too_frequent": 429,
    "email_send_failed": 502,
    "account_locked": 403,
    "permission_denied": 403,
    "transit_invalid": 400,
    "transit_conflict": 409,
    "transit_force_forbidden": 403,
    "transit_unavailable": 503,
    "transit_version_not_found": 404,
    "gender_invalid": 400,
    "birthday_invalid": 400,
    "account_banned": 403,
    "cannot_follow_self": 400,
    "old_password_invalid": 400,
    "invalid_permission": 400,
    "cannot_ban_self": 400,
    "cannot_change_own_permission": 400,
    "cannot_modify_higher_permission": 403,
    "new_permission_higher": 400,
    "email_same": 400,
    "message_content_empty": 400,
    "message_title_empty": 400,
    "message_not_found": 404,
    "exam_config_error": 500,
    "exam_config_invalid": 400,
    "exam_question_not_found": 404,
    "exam_answer_invalid": 400,
    "exam_upload_not_allowed": 400,
    "exam_upload_unsupported": 400,
    "exam_upload_too_large": 413,
    "exam_image_unsupported": 400,
    "exam_image_too_large": 413,
    "exam_image_not_found": 404,
    "exam_doc_unsupported": 400,
    "exam_doc_too_large": 413,
    "exam_doc_not_found": 404,
    "exam_not_finished": 400,
    "exam_attempts_exhausted": 400,
    "exam_cannot_answer": 403,
    "exam_profile_incomplete": 400,
    "exam_profile_locked": 403,
    "exam_answers_not_found": 404,
    "exam_score_invalid": 400,
    "exam_attachment_not_found": 404,
    "exam_review_already_requested": 400,
    "alt_accounts_full": 400,
    "premium_invalid": 400,
    "no_main_account": 400,
    "wiki_page_not_found": 404,
    "wiki_slug_invalid": 400,
    "wiki_lang_invalid": 400,
    "wiki_slug_exists": 409,
    "wiki_slug_reserved": 400,
    "wiki_content_empty": 400,
    "wiki_content_too_large": 413,
    "wiki_revision_conflict": 409,
    "wiki_revision_not_found": 404,
    "wiki_page_has_children": 409,
    "wiki_permission_invalid": 400,
    "wiki_upload_unsupported": 400,
    "wiki_upload_too_large": 413,
    "wiki_upload_not_found": 404,
    "markdown_upload_unsupported": 400,
    "markdown_upload_too_large": 413,
    "markdown_upload_not_found": 404,
    "wiki_import_unsupported": 400,
    "wiki_import_too_large": 413,
    "wiki_import_uncompressed_too_large": 413,
    "wiki_import_timeout": 504,
    "wiki_import_too_many_cells": 413,
    "wiki_import_failed": 400,
    "wiki_import_unavailable": 503,
    "wiki_redirect_invalid": 400,
    "wiki_redirect_not_found": 404,
    "feedback_not_found": 404,
    "feedback_title_empty": 400,
    "feedback_title_too_large": 413,
    "feedback_content_empty": 400,
    "feedback_content_too_large": 413,
    "feedback_category_invalid": 400,
    "feedback_status_invalid": 400,
    "feedback_invalid_field": 400,
    "feedback_page_invalid": 400,
    "feedback_comment_empty": 400,
    "feedback_comment_too_large": 413,
    "project_not_found": 404,
    "project_exists": 409,
    "project_name_invalid": 400,
    "project_name_too_large": 413,
    "project_player_invalid": 400,
    "project_already_claimed": 400,
    "project_not_claimed": 400,
    "project_completed": 400,
    "project_permission_denied": 403,
    "project_description_too_large": 413,
    "project_remark_too_large": 413,
    "project_unavailable": 503,
    "ai_unavailable": 503,
    "ai_unsupported": 503,
    "ai_disabled": 403,
    "ai_forbidden": 403,
    "ai_no_account": 400,
    "ai_account_invalid": 400,
    "ai_no_session": 403,
    "ai_content_empty": 400,
    "ai_content_too_long": 413,
    "ai_request_invalid": 400,
    "ai_busy": 429,
    "ai_timeout": 504,
    "ai_stream_too_large": 413,
    "ai_cancel_failed": 400,
    "ai_cancelled": 400,
    "ai_internal": 500,
    "ai_failed": 500,
    "ai_rate_limited": 429,
    "payload_too_large": 413,
    "csrf_invalid": 403,
    "login_rate_limited": 429,
    "login_ip_challenge": 428,
    "login_ip_challenge_invalid": 400,
    "login_ip_challenge_expired": 400,
    "register_rate_limited": 429,
    "exam_verify_pending": 403,
    "exam_verify_rejected": 403,
    "player_name_not_premium": 400,
    "player_name_verify_unavailable": 503,
    "alt_quota_exceeded": 429,
    "upload_quota_exceeded": 413,
    "upload_monthly_quota_exceeded": 429,
    "upload_not_found": 404,
    "exam_verification_not_found": 404,
    "exam_verification_invalid": 400,
    "exam_answer_locked": 409,
    "exam_attachment_limit": 400,
    "exam_objective_locked": 403,
    "exam_answer_required": 400,
    "exam_score_out_of_range": 400,
}

# 未收录错误码时的兜底双语消息。
_DEFAULT_ERROR_MESSAGE = {"zh": "发生错误", "en": "An error occurred"}


def _error_response(code: str, status: int) -> JSONResponse:
    """构造结构化 + 双语的错误响应。"""
    return JSONResponse(
        status_code=status,
        content={
            "code": code,
            "message": ERROR_MESSAGES.get(code, _DEFAULT_ERROR_MESSAGE),
        },
    )


def _validate_startup_config() -> None:
    """启动前校验关键配置：缺失时明确失败，而不是静默降级到不安全的默认值。"""
    secret = str(_config().get("token_secret") or "")
    if len(secret) < 32:
        raise RuntimeError(
            "config.json 的 token_secret 缺失或过短（至少 32 字符）："
            "请在 data/config.json 写入强随机值后再启动"
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 记录主事件循环引用：供线程池中的同步端点经 run_coroutine_threadsafe 调用 WS 命令服务
    global MAIN_LOOP
    _validate_startup_config()
    MAIN_LOOP = asyncio.get_running_loop()
    for database in (
        user_db,
        user_info_db,
        message_db,
        exam_db,
        wiki_db,
        feedback_db,
        upload_db,
        security_db,
    ):
        database.connect()
    try:
        from ip_security import security_config

        retention = security_config().get("retention", {})
        removed = security_db.cleanup(
            login_days=int(retention.get("login_events_days") or 180),
            session_days=int(retention.get("session_days") or 30),
            ip_days=int(retention.get("ip_history_days") or 180),
        )
        if removed:
            print(f"[ip-security] 清理过期安全记录 {removed} 条", flush=True)
    except Exception as exc:  # noqa: BLE001 - 清理失败不影响启动
        print(f"[ip-security] 清理安全记录失败：{type(exc).__name__}: {exc}", flush=True)
    for directory in (
        AVATAR_DIR,
        EXAM_UPLOAD_DIR,
        EXAM_IMAGE_DIR,
        WIKI_UPLOAD_DIR,
        MARKDOWN_UPLOAD_DIR,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    # 把功能上线前已存在、且能确定归属的文件补登记到上传台账（幂等）
    try:
        from upload_store import backfill_from_known_files

        backfilled = backfill_from_known_files()
        if backfilled:
            print(f"[upload] 已为 {backfilled} 个历史文件补登记上传台账", flush=True)
    except Exception as exc:  # noqa: BLE001 - 补登记失败不应阻断启动
        print(f"[upload] 历史文件补登记失败：{type(exc).__name__}: {exc}", flush=True)

    # 轨交路线图数据是运行时文件（不入库），首次启动时用种子创建；
    # 文件完全损坏时备份坏文件并重建，绝不让一个数据文件拖垮整个网站启动
    try:
        created, backup = recover_transit_file()
        if backup:
            print(f"[transit] data/transit.yml 损坏，已备份为 {backup} 并重建种子数据", flush=True)
        elif created:
            print("[transit] 已创建 data/transit.yml（种子数据）", flush=True)
    except Exception as exc:  # noqa: BLE001 - 启动阶段任何异常都不应阻断其他接口
        print(f"[transit] 初始化失败，轨交接口将返回 503：{exc}", flush=True)

    # 启动 MCDR 插件通信的 WS 命令服务（仅监听环回地址，端口与 token 来自 config.json）
    await ws_server.start()
    ws_serve_task = asyncio.create_task(ws_server.wait_until_closed())

    # 启动 GamesAI peer：配置异常不应拖垮整站（AI 单独降级）
    try:
        await ai_peer.start()
    except Exception as exc:  # noqa: BLE001 - AI 是附加能力
        print(f"[gamesai] 启动失败，AI 功能不可用：{type(exc).__name__}: {exc}", flush=True)

    yield

    try:
        await ai_peer.stop()
    except Exception as exc:  # noqa: BLE001
        print(f"[gamesai] 停止时出错：{type(exc).__name__}: {exc}", flush=True)
    await ws_server.stop()
    if ws_serve_task:
        await ws_serve_task
    for database in (
        user_db,
        user_info_db,
        message_db,
        exam_db,
        wiki_db,
        feedback_db,
        upload_db,
        security_db,
    ):
        database.close()
    try:
        from geoip_service import geoip

        geoip.close()
    except Exception:
        pass


# 生产环境默认关闭 API 文档（/docs、/redoc、/openapi.json）；需要时设 WHS_ENABLE_DOCS=1
_DOCS_ENABLED = parse_bool(os.environ.get("WHS_ENABLE_DOCS"), False)
app = FastAPI(
    lifespan=lifespan,
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)

# 请求体上限：在接收层边收边计数，防止未认证的超大/分块请求把内存和临时盘撑满。
# 必须加在业务中间件之前，FastAPI 才能在任何依赖解析（含鉴权）前就被截断。
app.add_middleware(BodyLimitMiddleware)


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    """CSRF 双提交校验 + 安全响应头。"""
    if (
        is_unsafe_method(request.method)
        and not csrf_exempt(request.url.path)
        and request.cookies.get(TOKEN_COOKIE)
        and not _csrf_valid(request)
    ):
        return _error_response("csrf_invalid", 403)
    response = await call_next(request)
    apply_security_headers(response)
    return response


@app.exception_handler(UploadError)
async def upload_error_handler(request: Request, exc: UploadError):
    """上传配额类错误 → 结构化双语响应。"""
    return _error_response(exc.code, ERROR_STATUS.get(exc.code, 400))


@app.exception_handler(UserDatabaseError)
async def user_database_error_handler(request: Request, exc: UserDatabaseError):
    """把数据层抛出的用户错误翻译成结构化 + 双语的响应。"""
    return JSONResponse(
        status_code=ERROR_STATUS.get(exc.code, 400),
        content={
            "code": exc.code,
            "message": ERROR_MESSAGES.get(exc.code, _DEFAULT_ERROR_MESSAGE),
        },
    )


@app.exception_handler(UserNotActiveError)
async def user_not_active_error_handler(request: Request, exc: UserNotActiveError):
    """封禁 / 锁定账号的统一拒绝：403 + 结构化双语错误码（前端用 tips 提示）。"""
    return JSONResponse(
        status_code=ERROR_STATUS.get(exc.code, 403),
        content={
            "code": exc.code,
            "message": ERROR_MESSAGES.get(exc.code, _DEFAULT_ERROR_MESSAGE),
        },
    )


@app.exception_handler(WikiDatabaseError)
async def wiki_database_error_handler(request: Request, exc: WikiDatabaseError):
    """把数据层抛出的维基错误翻译成结构化 + 双语的响应。"""
    return JSONResponse(
        status_code=ERROR_STATUS.get(exc.code, 400),
        content={
            "code": exc.code,
            "message": ERROR_MESSAGES.get(exc.code, _DEFAULT_ERROR_MESSAGE),
        },
    )


@app.exception_handler(FeedbackDatabaseError)
async def feedback_database_error_handler(request: Request, exc: FeedbackDatabaseError):
    """把数据层抛出的反馈错误翻译成结构化 + 双语的响应。"""
    return JSONResponse(
        status_code=ERROR_STATUS.get(exc.code, 400),
        content={
            "code": exc.code,
            "message": ERROR_MESSAGES.get(exc.code, _DEFAULT_ERROR_MESSAGE),
        },
    )


# ---------------------------------------------------------------------------
# 全局错误响应统一（README §6.1 约定 {code, message:{zh,en}}）：
# 未被上面业务错误码覆盖的异常也返回统一结构；成功响应不受影响。
# 说明：Starlette 按异常 MRO 查找处理器，已注册的业务异常处理器优先命中，
# 因此下面三个处理器不会覆盖 UserDatabaseError / UserNotActiveError /
# WikiDatabaseError / FeedbackDatabaseError 等既有行为。
# ---------------------------------------------------------------------------


@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(request: Request, exc: RequestValidationError):
    """请求参数 / 请求体类型校验失败 → 422 + 结构化双语错误码。"""
    return _error_response("invalid_parameter", 422)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """框架层 HTTP 异常 → 保留原状态码 + 结构化双语错误码（404 / 405 单独映射）。"""
    if exc.status_code == 404:
        code = "not_found"
    elif exc.status_code == 405:
        code = "method_not_allowed"
    else:
        code = "http_error"
    response = _error_response(code, exc.status_code)
    # 保留框架附带响应头（如 405 的 Allow、401 的 WWW-Authenticate）
    if getattr(exc, "headers", None):
        response.headers.update(exc.headers)
    return response


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """兜底：未预期异常 → 500 + 结构化双语错误码。

    先把完整 traceback 打印到 stdout 便于排查；响应体不泄露内部信息。
    """
    traceback.print_exc(file=sys.stdout)
    return _error_response("internal_error", 500)


def _attach_message_author(msg: dict) -> None:
    """把消息的 author_uid 解析为发布者名称（author_name），写入消息字典。"""
    author = user_db.get_user(uid=msg.get("author_uid"))
    if author:
        msg["author_name"] = author.get("fullname") or author.get("username") or ""
    else:
        msg["author_name"] = ""


# ---------------------------------------------------------------------------
# 服务器实时状态：全部数据来自 MCDR 插件（WS 通路），后端每 5 分钟刷新缓存。
# 路由在 api/server.py（/api/server/status）。
# ---------------------------------------------------------------------------

# 状态缓存：{data, fetched_at}。首次请求时触发拉取，之后每 SERVER_STATUS_TTL 秒刷新。
_SERVER_STATUS_LOCK = threading.Lock()
_SERVER_STATUS_CACHE: dict = {"data": None, "fetched_at": 0.0}
SERVER_STATUS_TTL = 300  # 5 分钟


# ---------------------------------------------------------------------------
# MCDR 插件通信：WS 请求封装 + 在线名单 / 白名单业务
# （ws_server 为 asyncio 服务、运行在主事件循环；线程池中的同步端点
#   须经 run_coroutine_threadsafe 提交请求，见下方 ws_request_sync）
# ---------------------------------------------------------------------------

# 主事件循环引用：由 lifespan 启动时记录（模块导入阶段为 None）。
MAIN_LOOP: asyncio.AbstractEventLoop | None = None


def ws_request_sync(command: str, data=None, timeout: float = 10.0) -> dict:
    """同步调用 WS 命令服务（供线程池中的同步端点使用）。

    返回完整响应 dict（{"request_id", "success", "data"}）；
    WS 未启动 / 未连接 / 超时等异常时返回 {"success": False, "data": 原因}，
    绝不向调用方抛异常。
    """
    if MAIN_LOOP is None:
        return {"success": False, "data": "WS 服务未启动"}
    try:
        future = asyncio.run_coroutine_threadsafe(
            ws_server.request(command, data, timeout), MAIN_LOOP
        )
        return future.result(timeout + 1)
    except Exception as exc:
        return {"success": False, "data": f"{type(exc).__name__}: {exc}"}


# 假人前缀：以 bot_ 开头的在线玩家视为假人，不计入官网在线人数。
BOT_PREFIX = "bot_"


def fetch_online_players() -> dict | None:
    """向 MCDR 获取当前在线名单，并按 bot_ 前缀区分假人 / 真人。

    :return: {"players": 全部名单, "real": 真人列表, "bots": 假人列表}；
             WS 不可用（未启动 / 未连接 / 失败）时返回 None（由调用方回退）。
    """
    resp = ws_request_sync("get_player_list", timeout=3.0)
    if not resp.get("success"):
        return None
    data = resp.get("data")
    if isinstance(data, str):
        data = [data]
    if not isinstance(data, list):
        return None
    players = [str(p) for p in data if str(p).strip()]
    bots = [n for n in players if n.lower().startswith(BOT_PREFIX)]
    real = [n for n in players if not n.lower().startswith(BOT_PREFIX)]
    return {"players": players, "real": real, "bots": bots}


def is_player_online(player: str) -> bool:
    """判断某个玩家是否在线（预留，前端暂未使用）。"""
    resp = ws_request_sync("is_online", {"player": player}, timeout=3.0)
    return bool(resp.get("success") and resp.get("data"))


def get_whitelist() -> list[str]:
    """获取白名单列表（预留，前端暂未使用；之后作为关于页成员墙）。"""
    resp = ws_request_sync("get_whitelist", timeout=3.0)
    data = resp.get("data") if resp.get("success") else []
    if isinstance(data, str):
        data = [data]
    if not isinstance(data, list):
        return []
    return [str(p) for p in data if str(p).strip()]


def _whitelist_op_ok(resp: dict) -> bool:
    """白名单增删操作的幂等判定：success 为 True 即成功；
    或 MCDR 端报"已存在 / 不存在"（already exist / is not exist 等）时，
    同样视为已达到目标状态（不在调用方制造错误）。"""
    if resp.get("success"):
        return True
    msg = str(resp.get("data") or "").lower()
    return "already" in msg or "not exist" in msg or "不存在" in msg or "已存在" in msg


def add_player_whitelist(player: str) -> dict:
    """把玩家加入白名单（幂等：已在白名单视为成功）。"""
    resp = ws_request_sync("add_player", {"player": player}, timeout=10.0)
    ok = _whitelist_op_ok(resp)
    if not ok:
        print(f"[ws-whitelist] 添加白名单失败 {player}: {resp}", flush=True)
    return {
        "success": ok,
        "player": player,
        "note": "added" if resp.get("success") else str(resp.get("data") or ""),
    }


def remove_player_whitelist(player: str) -> dict:
    """把玩家移出白名单（幂等：不在白名单视为成功）。"""
    resp = ws_request_sync("remove_player", {"player": player}, timeout=10.0)
    ok = _whitelist_op_ok(resp)
    if not ok:
        print(f"[ws-whitelist] 移除白名单失败 {player}: {resp}", flush=True)
    return {
        "success": ok,
        "player": player,
        "note": "removed" if resp.get("success") else str(resp.get("data") or ""),
    }


def remove_user_whitelist(uid: int) -> dict:
    """移除某用户的全部白名单关联：主账号（player_name）+ 所有小号。

    供管理员封禁时调用：把该用户在游戏服务器中的入口全部收回。
    """
    info = user_info_db.get_user_info(uid) or {}
    names = []
    pname = (info.get("player_name") or "").strip()
    if pname:
        names.append(pname)
    names.extend(user_info_db.get_alt_accounts(uid))
    results = [remove_player_whitelist(name) for name in names]
    return {"success": all(r["success"] for r in results), "results": results}


# ---------------------------------------------------------------------------
# 入服考试：辅助逻辑（路由在 api/exam.py）
# ---------------------------------------------------------------------------

def _load_exam() -> dict | None:
    """加载并校验考试配置；失败返回 None（错误码由调用方统一处理）。"""
    try:
        return load_exam_config()
    except ExamConfigError:
        return None


def _grade_exam_question(q: dict, answer) -> tuple[int, bool | None]:
    """自动判分：返回 (得分, 是否正确)。

    - 单选题：正确给全分，错误 0；
    - 多选题：部分对得部分分 —— 分数 = 总分 × (选中的正确选项数 ÷ 标准答案正确选项数)，
      全对满分，选到任一错误选项得 0；
    - 填空题：按空给分，每空均分本题总分，答对几空得几空分；
    - 主观题（题型或标记）/ 无标准答案恒 0 分且 correct=None。
    部分分一律向下取整（不出现小数）。
    """
    if q.get("subjective") or q["type"] == "subjective":
        return 0, None
    ans = q.get("answer")
    if ans is None:
        return 0, None
    score = int(q.get("score", 0))
    qtype = q["type"]
    if qtype == "single_choice":
        correct = answer == ans
        return (score if correct else 0), correct
    if qtype == "multiple_choice":
        if not isinstance(answer, list) or not answer:
            return 0, False
        # 选到任一错误选项 -> 0 分
        if any(a not in ans for a in answer):
            return 0, False
        # 全对 -> 满分
        if sorted(answer) == sorted(ans):
            return score, True
        # 部分对：按 选中的正确选项数 / 标准答案正确选项数 计分，向下取整
        correct_count = sum(1 for a in answer if a in ans)
        return (score * correct_count) // len(ans), False
    if qtype == "fill_blank":
        blanks = fill_blank_blanks(ans)  # 每空的可接受答案
        if len(blanks) == 1:
            # 单项填空：考生答案为一个字符串
            text = str(answer).strip()
            correct = any(text == str(a).strip() for a in blanks[0])
            return (score if correct else 0), correct
        # 多项填空：每空均分本题总分；答对几空得几空分（向下取整）
        if not isinstance(answer, list) or len(answer) != len(blanks):
            return 0, False
        correct_count = 0
        for i, acceptable in enumerate(blanks):
            if any(str(answer[i]).strip() == str(a).strip() for a in acceptable):
                correct_count += 1
        correct = correct_count == len(blanks)
        return (score * correct_count) // len(blanks), correct
    return 0, None


def _exam_question_public(qid: int, q: dict) -> dict:
    """题目对外结构（不含标准答案，防止作弊）。"""
    item = {
        "id": qid,
        "type": q["type"],
        "subject": q["subject"],
        "score": int(q.get("score", 0)),
        "subjective": bool(q.get("subjective", False)),
        # 附图（多张；兼容旧单个 image 字段）
        "images": [i for i in (q.get("images") or []) if isinstance(i, str)]
        or ([q["image"]] if q.get("image") else []),
        "allow_upload": bool(q.get("allow_upload", False)),
    }
    if q["type"] == "fill_blank":
        # 填空数（多项填空 > 1；单项填空恒为 1），供前端渲染对应数量的输入框
        item["blank_count"] = len(fill_blank_blanks(q.get("answer")))
    if q.get("options"):
        item["options"] = [
            {"key": k, "text": opt.get("text", ""), "image": opt.get("image", "")}
            for k, opt in q["options"].items()
        ]
    return item


def _apply_exam_pass(uid: int) -> str | None:
    """及格处理：注入 player_name + 权限升级（仅 <2 时）+ 标记 passed。

    仅当玩家名通过管理员复核（verify_status == "approved"）时才允许提权与加白；
    成功返回 None；失败返回错误码。
    """
    profile = exam_db.get_profile(uid) or {}
    status = str(profile.get("verify_status") or "")
    if status == "rejected":
        return "exam_verify_rejected"
    if status != "approved":
        return "exam_verify_pending"
    pname = (profile.get("player_name") or "").strip()
    if not pname:
        return "exam_profile_incomplete"
    # 防御：即使历史数据里存了不合规的玩家名，也不允许注入白名单/用户资料
    if not MC_NAME_RE.fullmatch(pname):
        return "player_name_invalid"
    own = (user_info_db.get_user_info(uid) or {}).get("player_name")
    if pname != own and user_info_db.player_name_exists(pname):
        return "player_name_exists"
    user_info_db.set_player_name(uid, pname)
    current_permission = user_db.get_user(uid=uid).get("permission") or 0
    if current_permission < 2:
        user_db.set_permission(uid, 2)
    exam_db.mark_passed(uid)
    # 出成绩（及格）即自动加入游戏服务器白名单（幂等；WS 不可用时仅记日志，不影响出成绩）
    add_player_whitelist(pname)
    return None


def _notify_exam_passed(uid: int, admin_uid: int) -> None:
    """复审通过后通知考生：定向消息（消息盒子可见）+ 邮件。

    :param uid: 考生 uid。
    :param admin_uid: 执行复审并通过的管理员 uid（作为消息作者）。
    """
    target = user_db.get_user(uid=uid)
    if target is None:
        return
    title = "入服考试通过通知"
    title_en = "Exam Passed Notification"
    content = (
        f"恭喜 {target['username']}！经管理员复审，你已通过"
        f"《望海服务器二周目审核问卷》，正式加入望海服务器，祝你游戏愉快！"
    )
    content_en = (
        f"Congratulations {target['username']}! After an administrator review, you have passed "
        f"the Wanghai Server review questionnaire and officially joined the Wanghai Server. "
        f"Have fun!"
    )
    message_db.create_message(
        title,
        content,
        admin_uid,
        scope="user",
        target_uid=uid,
        title_en=title_en,
        content_en=content_en,
    )
    _send_email(
        target["email"],
        f"[望海服务器] 入服考试通过 - {target['username']}",
        content,
        "zh",
    )


# ---------------------------------------------------------------------------
# 路由注册：按类拆分到 backend/api/*.py（只拆路由注册；
# 生命周期 / 全局异常处理 / 辅助逻辑均保留在本文件）。
#
# 顺序注意：auth 必须先于 user 注册——/api/user/me、/api/user/username_exists
# 等静态段不能被 /api/user/{uid} 的 int 参数路由抢先匹配（否则会 422）。
# 同一文件内（如 user.py 的 by_player_name 先于 /api/user/{uid}）同理。
# ---------------------------------------------------------------------------
from api.auth import router as auth_router
from api.security import router as security_router
from api.ai import router as ai_router
from api.avatar import router as avatar_router
from api.exam import router as exam_router
from api.feedback import router as feedback_router
from api.map import router as map_router
from api.markdown import router as markdown_router
from api.message import router as message_router
from api.project import router as project_router
from api.transit import router as transit_router
from api.search import router as search_router
from api.server import router as server_router
from api.site import router as site_router
from api.user import router as user_router
from api.wiki import router as wiki_router

app.include_router(site_router)
app.include_router(auth_router)
app.include_router(security_router)
app.include_router(user_router)
app.include_router(avatar_router)
app.include_router(message_router)
app.include_router(exam_router)
app.include_router(feedback_router)
app.include_router(server_router)
app.include_router(map_router)
app.include_router(search_router)
app.include_router(wiki_router)
app.include_router(markdown_router)
app.include_router(project_router)
app.include_router(transit_router)
app.include_router(ai_router)
