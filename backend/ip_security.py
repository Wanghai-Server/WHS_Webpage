"""客户端 IP 解析、脱敏与会话访问记录。

安全边界：``X-Real-IP`` 只有在直连来源属于 ``security.trusted_proxies`` 时才可信。
生产环境由本机 nginx 覆盖写入该头，后端只监听回环地址；若后端被直接暴露，
攻击者无法通过伪造头获得任意 IP。
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from data import read_config

DEFAULT_TRUSTED = ("127.0.0.1/32", "::1/128")
DEFAULT_HEADER = "X-Real-IP"
_UNKNOWN = "unknown"
DEFAULT_SECURITY = {
    "trusted_proxies": list(DEFAULT_TRUSTED),
    "real_ip_header": DEFAULT_HEADER,
    "geoip": {
        "enabled": True,
        "database": "data/geoip/dbip-city-lite.mmdb",
    },
    "login_ip": {
        "mode": "risk",
        "lookback_days": 180,
        "challenge_new_country": True,
        "notify_medium": True,
    },
    "retention": {
        "login_events_days": 180,
        "session_days": 30,
        "ip_history_days": 180,
    },
}


def security_config() -> dict:
    """读取 security 配置并用默认值补全。"""
    raw = _security_config()
    merged = {}
    for key, default in DEFAULT_SECURITY.items():
        value = raw.get(key)
        if isinstance(default, dict):
            merged[key] = {**default, **(value if isinstance(value, dict) else {})}
        else:
            merged[key] = value if value is not None else default
    return merged


@dataclass(frozen=True)
class IPInfo:
    address: str
    version: int | None
    trusted_proxy: bool
    source: str


_CONFIG_CACHE: tuple[float, dict] | None = None


def _raw_config() -> dict:
    """短 TTL 缓存 config.json，避免每个认证请求都读文件。"""
    global _CONFIG_CACHE
    now = time.time()
    if _CONFIG_CACHE is not None and now - _CONFIG_CACHE[0] < 10:
        return _CONFIG_CACHE[1]
    data = read_config()
    _CONFIG_CACHE = (now, data)
    return data


def _security_config() -> dict:
    raw = _raw_config().get("security")
    return raw if isinstance(raw, dict) else {}


def _trusted_networks() -> list[ipaddress._BaseNetwork]:
    values = _security_config().get("trusted_proxies")
    if not isinstance(values, list) or not values:
        values = list(DEFAULT_TRUSTED)
    networks = []
    for value in values:
        try:
            networks.append(ipaddress.ip_network(str(value), strict=False))
        except ValueError:
            continue
    return networks or [ipaddress.ip_network("127.0.0.1/32")]


def _parse_ip(value: str | None) -> tuple[str, int | None]:
    text = str(value or "").strip()
    if not text:
        return _UNKNOWN, None
    # 兼容误带端口的 IPv4、IPv6 方括号；不信任域名。
    if text.startswith("[") and "]" in text:
        text = text[1:text.index("]")]
    elif text.count(":") == 1 and "." in text:
        text = text.rsplit(":", 1)[0]
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return _UNKNOWN, None
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr), addr.version


def _is_trusted_proxy(host: str, networks) -> bool:
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(addr in network for network in networks)


def resolve_ip(request) -> IPInfo:
    """从请求中解析客户端 IP；只有可信代理的 ``X-Real-IP`` 才生效。"""
    config = _security_config()
    header = str(config.get("real_ip_header") or DEFAULT_HEADER)
    client_host = str(getattr(getattr(request, "client", None), "host", "") or "")
    trusted = _is_trusted_proxy(client_host, _trusted_networks())
    if trusted:
        forwarded = request.headers.get(header)
        if forwarded:
            address, version = _parse_ip(forwarded)
            if address != _UNKNOWN:
                return IPInfo(address, version, True, header)
    address, version = _parse_ip(client_host)
    return IPInfo(address, version, False, "client")


def is_private_or_reserved(address: str) -> bool:
    try:
        addr = ipaddress.ip_address(address)
    except ValueError:
        return True
    return not addr.is_global


def mask_ip(address: str) -> str:
    """用户侧展示：IPv4 保留前两段，IPv6 保留前两组，其余打码。"""
    text = str(address or "").strip()
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return "unknown"
    if addr.version == 4:
        parts = addr.exploded.split(".")
        return f"{parts[0]}.{parts[1]}.*.*"
    parts = addr.exploded.split(":")
    return f"{parts[0]}:{parts[1]}::*"


def session_key(token: str, secret: str | None = None) -> str:
    """由会话 token 派生稳定的 session key；不保存 token 本身。"""
    if not token:
        return ""
    key = secret
    if key is None:
        key = str(_raw_config().get("token_secret") or "")
    return hmac.new(str(key).encode(), f"session:{token}".encode(), hashlib.sha256).hexdigest()


def hash_identifier(value: str, secret: str | None = None) -> str:
    key = secret
    if key is None:
        key = str(_raw_config().get("token_secret") or "")
    return hmac.new(str(key).encode(), f"identifier:{value}".encode(), hashlib.sha256).hexdigest()


def user_agent_hash(request) -> str:
    ua = str(request.headers.get("user-agent") or "")
    return hashlib.sha256(ua.encode("utf-8", "replace")).hexdigest()[:32] if ua else ""


def same_network(ip_a: str, ip_b: str, v4_prefix: int = 24, v6_prefix: int = 64) -> bool:
    try:
        a = ipaddress.ip_address(ip_a)
        b = ipaddress.ip_address(ip_b)
    except ValueError:
        return False
    if a.version != b.version:
        return False
    prefix = v4_prefix if a.version == 4 else v6_prefix
    network = ipaddress.ip_network(f"{a}/{prefix}", strict=False)
    return b in network


class AccessRecorder:
    """认证请求的会话 last_ip/last_seen 节流写入。

    认证接口频率高，不能每个请求都写 SQLite；只有 IP 变化或间隔超过
    ``_WRITE_INTERVAL`` 才写库。写失败不影响认证主流程。
    """

    _WRITE_INTERVAL = 15 * 60
    _CACHE_MAX = 10000

    def __init__(self) -> None:
        self._last: dict[str, tuple[float, str]] = {}
        self._lock = threading.Lock()

    def record(self, security_db, uid: int, token: str, request) -> None:
        if not token or security_db is None:
            return
        key = session_key(token)
        if not key:
            return
        now = time.time()
        with self._lock:
            previous = self._last.get(key)
            # 15 分钟节流：绝大多数认证请求在此直接返回，不解析配置/IP、不写库
            if previous and now - previous[0] < self._WRITE_INTERVAL:
                return
            if len(self._last) >= self._CACHE_MAX:
                for old in list(self._last)[: self._CACHE_MAX // 2]:
                    self._last.pop(old, None)
            self._last[key] = (now, previous[1] if previous else "")
        info = resolve_ip(request)
        with self._lock:
            self._last[key] = (now, info.address)
        try:
            from geoip_service import geoip

            security_db.touch_session(
                key, info.address, geoip.lookup(info.address), now=int(now)
            )
        except Exception as exc:  # noqa: BLE001 - 访问记录失败不影响认证
            print(f"[ip-security] 更新会话访问失败: {type(exc).__name__}: {exc}", flush=True)
