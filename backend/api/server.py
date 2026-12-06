"""服务器实时状态路由。"""
import asyncio
import datetime
import threading
import time

from fastapi import APIRouter

from main import (
    SERVER_STATUS_TTL,
    _SERVER_STATUS_CACHE,
    _SERVER_STATUS_LOCK,
    _SERVER_TPS_CACHE,
    fetch_online_players,
    get_whitelist,
    is_player_online,
)

router = APIRouter()

# 玩家在线判断缓存：10s TTL；容量上限避免公开接口被任意 player 参数撑大内存。
PLAYER_ONLINE_CACHE_TTL = 10.0
PLAYER_ONLINE_CACHE_MAX = 512

_PLAYER_ONLINE_CACHE: dict[str, tuple[float, bool]] = {}
_PLAYER_ONLINE_CACHE_LOCK = threading.Lock()


def _read_online_cache(player: str) -> bool | None:
    """读取玩家在线缓存；未命中或已过期返回 None。"""
    now = time.monotonic()
    with _PLAYER_ONLINE_CACHE_LOCK:
        entry = _PLAYER_ONLINE_CACHE.get(player)
        if entry is None:
            return None
        fetched_at, online = entry
        if now - fetched_at >= PLAYER_ONLINE_CACHE_TTL:
            _PLAYER_ONLINE_CACHE.pop(player, None)
            return None
        return online


def _write_online_cache(player: str, online: bool) -> None:
    """写入玩家在线缓存；容量满时先清理过期项，再淘汰最早写入项。"""
    now = time.monotonic()
    with _PLAYER_ONLINE_CACHE_LOCK:
        if (
            player not in _PLAYER_ONLINE_CACHE
            and len(_PLAYER_ONLINE_CACHE) >= PLAYER_ONLINE_CACHE_MAX
        ):
            expired = [
                name
                for name, (fetched_at, _) in _PLAYER_ONLINE_CACHE.items()
                if now - fetched_at >= PLAYER_ONLINE_CACHE_TTL
            ]
            for name in expired:
                _PLAYER_ONLINE_CACHE.pop(name, None)
            if len(_PLAYER_ONLINE_CACHE) >= PLAYER_ONLINE_CACHE_MAX:
                oldest = min(
                    _PLAYER_ONLINE_CACHE,
                    key=lambda name: _PLAYER_ONLINE_CACHE[name][0],
                )
                _PLAYER_ONLINE_CACHE.pop(oldest, None)
        _PLAYER_ONLINE_CACHE[player] = (now, online)


@router.get("/api/server/status")
def server_status():
    """服务器实时状态（公开接口，无需登录）。

    数据全部来自 MCDR 插件（WS 通路）：
    - 在线状态 / 在线人数：MCDR 上报的在线名单（只统计真人，bot_ 前缀视为假人）
    - TPS / MSPT / 玩家上限：MCDR 每 5 分钟经 RCON（tick query + list）采集后主动上报
    结果缓存 5 分钟；WS 不可用时返回上一次成功缓存（若存在），否则返回离线占位数据。
    """
    now = time.time()
    with _SERVER_STATUS_LOCK:
        cache = _SERVER_STATUS_CACHE
        if cache["data"] is not None and now - cache["fetched_at"] < SERVER_STATUS_TTL:
            return cache["data"]

        # WS 在线名单：区分真人 / 假人（bot_ 前缀）
        online = fetch_online_players()
        if online is not None:
            data = {
                "online": True,
                "version": "",
                "players": {
                    "online": len(online["real"]),
                    "max": int(_SERVER_TPS_CACHE.get("max") or 0),
                },
                "latency_ms": None,
                # TPS/MSPT 来自 MCDR 周期上报（RCON tick query）；尚无上报时为 None
                "tps": _SERVER_TPS_CACHE.get("tps"),
                "mspt": _SERVER_TPS_CACHE.get("mspt"),
                # 名单明细（前端当前不用，仅预留；bots 为 bot_ 前缀假人）
                "real_players": online["real"],
                "bot_players": online["bots"],
                "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            }
        elif cache["data"] is not None:
            return cache["data"]
        else:
            data = {
                "online": False,
                "version": "",
                "players": {
                    "online": 0,
                    "max": int(_SERVER_TPS_CACHE.get("max") or 0),
                },
                "latency_ms": None,
                "tps": None,
                "mspt": None,
                "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            }
        cache["data"] = data
        cache["fetched_at"] = now
        return data


@router.get("/api/server/is_online")
async def player_online(player: str = ""):
    """判断某个玩家是否在线（预留：前端暂未使用）。

    结果按玩家缓存 10 秒；WS 查询经 ``asyncio.to_thread`` 执行，不阻塞事件循环。
    """
    player = player.strip()
    if not player:
        return {"player": "", "online": False}
    cached = _read_online_cache(player)
    if cached is None:
        cached = bool(await asyncio.to_thread(is_player_online, player))
        _write_online_cache(player, cached)
    return {"player": player, "online": cached}


@router.get("/api/server/whitelist")
def server_whitelist():
    """获取白名单列表（预留：前端暂未使用；之后作为关于页面成员墙）。"""
    return {"players": get_whitelist()}
