"""登录 IP 风险判定：基于成功登录 IP 基线与 GeoIP 粗略归属地。"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

from ip_security import same_network, security_config


def _haversine_km(lat1, lon1, lat2, lon2) -> float:
    try:
        lat1, lon1, lat2, lon2 = map(float, (lat1, lon1, lat2, lon2))
    except (TypeError, ValueError):
        return 0.0
    radius = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    )
    return radius * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _impossible_travel(history: list[dict], geo: dict | None, now: int) -> bool:
    """粗略“不可能旅行”：城市级坐标 + 时间差，速度超过 1000km/h 视为异常。"""
    if not geo or geo.get("latitude") is None or geo.get("longitude") is None:
        return False
    latest = max(history, key=lambda item: int(item.get("last_seen") or 0))
    if latest.get("latitude") is None or latest.get("longitude") is None:
        return False
    hours = max((now - int(latest.get("last_seen") or now)) / 3600.0, 1 / 3600.0)
    distance = _haversine_km(
        latest.get("latitude"), latest.get("longitude"),
        geo.get("latitude"), geo.get("longitude"),
    )
    return distance >= 500 and distance / hours > 1000


@dataclass(frozen=True)
class RiskDecision:
    level: str          # low / medium / high / unknown
    reason: str
    challenge: bool = False
    notify: bool = False


def _known(history: list[dict], address: str) -> bool:
    return any(str(item.get("ip") or "") == address for item in history)


def _countries(history: list[dict]) -> set[str]:
    return {
        str(item.get("country_code") or "").upper()
        for item in history
        if item.get("country_code")
    }


def assess_login(uid: int, address: str, geo: dict | None, security_db) -> RiskDecision:
    """判断本次登录是否异地。

    只使用**成功登录**建立的 IP 历史；首次登录/无历史永远不挑战。
    """
    config = security_config()
    login_cfg = config.get("login_ip", {})
    mode = str(login_cfg.get("mode") or "risk").lower()
    if mode == "off":
        return RiskDecision("low", "disabled")

    now = int(time.time())
    lookback = int(login_cfg.get("lookback_days") or 180)
    history = security_db.list_successful_ips(uid, now - lookback * 86400)
    if not history:
        return RiskDecision("low", "first_login")

    if _known(history, address):
        return RiskDecision("low", "known_ip")

    for item in history:
        if same_network(address, str(item.get("ip") or "")):
            return RiskDecision("low", "known_subnet")

    if mode == "passive":
        return RiskDecision("low", "passive")

    if _impossible_travel(history, geo, now):
        return RiskDecision(
            "high",
            "impossible_travel",
            challenge=bool(login_cfg.get("challenge_new_country", True)),
            notify=True,
        )

    current_country = str((geo or {}).get("country_code") or "").upper()
    if not current_country:
        return RiskDecision("unknown", "geo_unknown")

    countries = _countries(history)
    if current_country in countries:
        # 同国、新 IP/城市：默认放行并提醒，不强制二次验证
        return RiskDecision(
            "medium",
            "new_ip_same_country",
            notify=bool(login_cfg.get("notify_medium", True)),
        )

    if not countries:
        return RiskDecision("unknown", "history_geo_unknown")

    challenge = bool(login_cfg.get("challenge_new_country", True))
    return RiskDecision(
        "high",
        "new_country",
        challenge=challenge,
        notify=True,
    )
