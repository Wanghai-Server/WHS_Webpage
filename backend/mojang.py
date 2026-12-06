"""Mojang 官方玩家名校验。

注意：Mojang 的公开接口只能证明「该名字是真实存在的正版名」，**不能证明归属**
（归属需要正版会话校验，离线服务器做不到）。调用方应把 ``None``（网络异常）
与 ``False``（名字不存在）区别处理：前者进入人工复核，后者直接拒绝。
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

_API = "https://api.mojang.com/users/profiles/minecraft/{}"
_TIMEOUT = 4.0
_RETRIES = 3
_RETRY_DELAY = 0.6


def lookup_premium_name(name: str) -> bool | None:
    """查询 Mojang 是否存在该正版名。

    :return: ``True`` 存在；``False`` 不存在（404/非法名）；``None`` 重试后仍
        无法访问（调用方应转人工复核 / 稍后重试）。
    """
    name = str(name or "").strip()
    if not name:
        return False
    url = _API.format(urllib.parse.quote(name))
    for attempt in range(_RETRIES):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "WHS-Webpage/1.0"})
            with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
                data = json.loads(response.read().decode("utf-8") or "{}")
            return bool(data.get("id"))
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 404):
                return False
            print(f"[mojang] HTTP {exc.code}（第 {attempt + 1} 次）", flush=True)
        except Exception as exc:  # noqa: BLE001 - 网络异常按可重试处理
            print(
                f"[mojang] 查询 {name!r} 失败（第 {attempt + 1} 次）："
                f"{type(exc).__name__}: {exc}",
                flush=True,
            )
        if attempt < _RETRIES - 1:
            time.sleep(_RETRY_DELAY * (attempt + 1))
    return None
