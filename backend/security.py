"""通用安全工具：有界 TTL 缓存、滑动窗口限流、CSRF 校验、请求体上限、安全响应头。

这些工具被认证、邮箱验证码、AI 接口、公开 WS 代理接口共用；只依赖标准库，
不引入第三方依赖。
"""
import asyncio
import hashlib
import hmac
import re
import threading
import time
from collections import OrderedDict
from collections import deque

# ---------------------------------------------------------------------------
# 有界 TTL 缓存
# ---------------------------------------------------------------------------


class BoundedTTLDict:
    """线程安全的有界字典：容量上限 + 过期时间，防止内存字典被无限撑大。

    用于邮箱验证码、发送冷却、失败计数等内存态数据。容量满时淘汰最早插入的
    条目；读取时过期条目按需清理。
    """

    def __init__(self, max_entries: int = 5000, default_ttl: float = 300.0):
        self._max = max(1, int(max_entries))
        self._ttl = float(default_ttl)
        self._data: dict = {}          # key -> (expire_at, value)
        self._order: deque = deque()   # 插入顺序，用于淘汰
        self._lock = threading.RLock()

    def _purge_locked(self) -> None:
        now = time.time()
        while self._order:
            key = self._order[0]
            entry = self._data.get(key)
            if entry is None:
                self._order.popleft()
                continue
            if entry[0] > now:
                break
            self._data.pop(key, None)
            self._order.popleft()

    def get(self, key, default=None):
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return default
            if entry[0] <= time.time():
                self._data.pop(key, None)
                return default
            return entry[1]

    def set(self, key, value, ttl: float | None = None) -> None:
        with self._lock:
            expire = time.time() + (self._ttl if ttl is None else float(ttl))
            if key in self._data:
                # 覆盖：旧键留在 order 里由 _purge_locked 跳过
                self._data[key] = (expire, value)
                self._order.append(key)
            else:
                self._data[key] = (expire, value)
                self._order.append(key)
            while len(self._data) > self._max and self._order:
                oldest = self._order.popleft()
                if oldest in self._data:
                    self._data.pop(oldest, None)
            self._purge_locked()

    def pop(self, key, default=None):
        with self._lock:
            entry = self._data.pop(key, None)
            return default if entry is None else entry[1]

    # 兼容 dict 的读写写法，便于逐步替换旧的内存字典
    def __getitem__(self, key):
        value = self.get(key, _MISSING)
        if value is _MISSING:
            raise KeyError(key)
        return value

    def __setitem__(self, key, value) -> None:
        self.set(key, value)

    def __delitem__(self, key) -> None:
        with self._lock:
            if key not in self._data:
                raise KeyError(key)
            self._data.pop(key, None)

    def setdefault(self, key, default=None):
        value = self.get(key, _MISSING)
        if value is not _MISSING:
            return value
        self.set(key, default)
        return default

    def items(self):
        with self._lock:
            now = time.time()
            return [
                (key, entry[1])
                for key, entry in list(self._data.items())
                if entry[0] > now
            ]

    def keys(self):
        return [key for key, _ in self.items()]

    def values(self):
        return [value for _, value in self.items()]

    def __contains__(self, key) -> bool:
        return self.get(key, _MISSING) is not _MISSING

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._order.clear()


_MISSING = object()


class SlidingWindowLimiter:
    """线程安全的滑动窗口限流器：``allow(key)`` 返回是否放行。

    每个 key 维护一个时间戳队列；超出 ``limit`` 次/``window`` 秒即拒绝。
    键数量有上限；满时**不淘汰已有活跃键**，新 key 共享溢出桶，
    避免攻击者用大量随机 key 把目标账号的计数挤掉（M-2）。
    """

    def __init__(self, limit: int, window: float, max_keys: int = 10000):
        self._limit = int(limit)
        self._window = float(window)
        self._max_keys = int(max_keys)
        self._hits: OrderedDict[str, deque] = OrderedDict()
        # 容量满时，新 key 不再挤掉已有 key，而是共享一个溢出桶；
        # 防止攻击者灌大量随机 identifier 把目标账号的失败计数挤掉。
        self._overflow: deque = deque()
        self._lock = threading.RLock()

    def allow(self, key: str, limit: int | None = None, window: float | None = None) -> bool:
        lim = self._limit if limit is None else int(limit)
        win = self._window if window is None else float(window)
        now = time.time()
        with self._lock:
            bucket = self._hits.get(key)
            if bucket is not None:
                # 活跃 key 移到末尾，便于识别；但容量满时不淘汰它
                self._hits.move_to_end(key)
            else:
                if len(self._hits) >= self._max_keys:
                    self._purge_stale(now, win)
                if len(self._hits) >= self._max_keys:
                    # 不挤掉已有 key（可能是攻击目标账号的计数），
                    # 新 key 共享溢出桶，避免 M-2 的定向清零。
                    bucket = self._overflow
                else:
                    bucket = deque()
                    self._hits[key] = bucket
            cutoff = now - win
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= lim:
                return False
            bucket.append(now)
            return True

    def _purge_stale(self, now: float, window: float) -> None:
        """只在容量满时清理已经过期/空的 key；不淘汰活跃 key。"""
        cutoff = now - window
        for old_key, old_bucket in list(self._hits.items()):
            while old_bucket and old_bucket[0] <= cutoff:
                old_bucket.popleft()
            if not old_bucket:
                self._hits.pop(old_key, None)

    def retry_after(self, key: str, window: float | None = None) -> float:
        """距离下一次放行还需多少秒（用于 Retry-After 与提示）。"""
        win = self._window if window is None else float(window)
        with self._lock:
            bucket = self._hits.get(key) or self._overflow
            if not bucket:
                return 0.0
            return max(0.0, bucket[0] + win - time.time())


# ---------------------------------------------------------------------------
# 会话 Cookie / CSRF
# ---------------------------------------------------------------------------

TOKEN_COOKIE = "whs_token"
CSRF_COOKIE = "whs_csrf"
CSRF_HEADER = "X-CSRF-Token"

# 无需 CSRF 校验的接口：登录 / 注册 / 找回密码 / 发码（这些请求没有会话可被利用）
CSRF_EXEMPT_PATHS = {
    "/api/user/login",
    "/api/user/login/verify_ip",
    "/api/user/register",
    "/api/user/register/email",
    "/api/user/send_code",
    "/api/user/password_reset",
    "/api/user/password_reset_verify",
    "/api/user/username_exists",
    "/api/user/player_name_exists",
    "/api/user/suggest_username",
}

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}


def is_unsafe_method(method: str) -> bool:
    return method.upper() not in _SAFE_METHODS


def csrf_exempt(path: str) -> bool:
    return path in CSRF_EXEMPT_PATHS


def new_csrf_token() -> str:
    return hmac.new(b"csrf", f"{time.time()}:{id(object())}".encode(), hashlib.sha256).hexdigest()[:32]


def client_ip(request) -> str:
    """客户端 IP：只信任配置中的可信代理写入的 X-Real-IP，否则用直连地址。"""
    from ip_security import resolve_ip

    return resolve_ip(request).address


# ---------------------------------------------------------------------------
# 请求体大小限制（ASGI 中间件）
# ---------------------------------------------------------------------------

# 与各上传端点的大小上限对应（含 multipart 开销余量）
_UPLOAD_LIMITS: tuple[tuple[str, int], ...] = (
    ("/api/user/", 3 * 1024 * 1024),          # 头像 2MB
    ("/api/exam/upload", 21 * 1024 * 1024),   # 考试附件 20MB
    ("/api/admin/exam/doc", 11 * 1024 * 1024),    # 试卷文档 10MB
    ("/api/admin/exam/image", 6 * 1024 * 1024),   # 试卷附图 5MB
    ("/api/wiki/import", 32 * 1024 * 1024),   # 30MiB
    ("/api/wiki/upload", 52 * 1024 * 1024),   # 视频 50MB
    ("/api/markdown/upload", 52 * 1024 * 1024),
    ("/api/map/transit", 17 * 1024 * 1024),   # 版本库上限 16MB
)

DEFAULT_JSON_LIMIT = 2 * 1024 * 1024
_DEFAULT_BODY_LIMIT = 4 * 1024 * 1024


def body_limit_for(path: str) -> int:
    """按路径返回允许的最大请求体字节数。"""
    for prefix, limit in _UPLOAD_LIMITS:
        if path.startswith(prefix):
            return limit
    if path.startswith("/api/"):
        return DEFAULT_JSON_LIMIT
    return _DEFAULT_BODY_LIMIT


class BodyTooLarge(Exception):
    """请求体超过上限；由中间件转成 413。"""


class BodyLimitMiddleware:
    """纯 ASGI 中间件：边收边计数，超过上限立即中断（防 chunked 绕过）。

    FastAPI 会在依赖解析（含鉴权）之前读完整个请求体，因此大小限制必须在
    接收层生效，而不是在端点里判断。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path") or ""
        limit = body_limit_for(path)

        # 快路径：有 Content-Length 且已超限，直接 413，不读请求体
        headers = dict(scope.get("headers") or [])
        raw_length = headers.get(b"content-length")
        if raw_length:
            try:
                if int(raw_length) > limit:
                    await _send_too_large(send, limit)
                    return
            except ValueError:
                await _send_too_large(send, limit)
                return

        received = 0
        response_started = False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                body = message.get("body") or b""
                received += len(body)
                if received > limit:
                    raise BodyTooLarge()
            return message

        async def tracking_send(message):
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except BodyTooLarge:
            if not response_started:
                await _send_too_large(send, limit)


async def _send_too_large(send, limit: int) -> None:
    import json as _json

    body = _json.dumps(
        {
            "code": "payload_too_large",
            "message": {
                "zh": f"请求体过大（上限 {limit // (1024 * 1024)}MiB）",
                "en": f"Request body too large (limit {limit // (1024 * 1024)}MiB)",
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


# ---------------------------------------------------------------------------
# 安全响应头
# ---------------------------------------------------------------------------

# CSP 先以 Report-Only 形式下发：不阻断现有页面，便于观察违规后再收紧。
CSP_REPORT_ONLY = (
    "default-src 'self'; "
    "script-src 'self' https://js.hcaptcha.com; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: https:; "
    "media-src 'self' https:; "
    "font-src 'self' data:; "
    "connect-src 'self' https://*.hcaptcha.com; "
    "frame-src 'self' https://*.hcaptcha.com; "
    "frame-ancestors 'self'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "SAMEORIGIN",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Content-Security-Policy-Report-Only": CSP_REPORT_ONLY,
}


def apply_security_headers(response) -> None:
    """给响应补安全头（不覆盖已有值）。"""
    for name, value in SECURITY_HEADERS.items():
        if name not in response.headers:
            response.headers[name] = value


# ---------------------------------------------------------------------------
# 反向代理感知的 scheme（用于 Cookie 的 Secure 判定）
# ---------------------------------------------------------------------------

_TRUE_VALUES = {"1", "true", "yes", "on"}


def parse_bool(value, default: bool = False) -> bool:
    """严格布尔解析：字符串 "false"/"0" 视为 False（避免 bool("false") == True）。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in _TRUE_VALUES


def request_is_https(request) -> bool:
    """请求是否来自 HTTPS：直连 scheme 或反代转发的 X-Forwarded-Proto。"""
    if request.url.scheme == "https":
        return True
    forwarded = request.headers.get("x-forwarded-proto") or ""
    return forwarded.split(",")[0].strip().lower() == "https"
