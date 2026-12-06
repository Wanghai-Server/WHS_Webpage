"""离线 GeoIP 查询（DB-IP Lite City / GeoLite2 City）。"""
from __future__ import annotations

import threading
from pathlib import Path

from data import read_config

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = "data/geoip/dbip-city-lite.mmdb"
_CACHE_MAX = 4096


class GeoIPService:
    def __init__(self) -> None:
        self._reader = None
        self._lock = threading.Lock()
        self._loaded_path = ""
        self._failed_path = ""
        self._cache: dict[str, dict | None] = {}

    def _config(self) -> dict:
        cfg = read_config().get("security", {}).get("geoip", {})
        return cfg if isinstance(cfg, dict) else {}

    def _resolve_path(self) -> Path:
        configured = str(self._config().get("database") or DEFAULT_DB)
        path = Path(configured)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        return path

    def _ensure_reader(self):
        path = self._resolve_path()
        if self._reader is not None and self._loaded_path == str(path):
            return self._reader
        if self._failed_path == str(path):
            return None
        with self._lock:
            if self._reader is not None and self._loaded_path == str(path):
                return self._reader
            if self._failed_path == str(path):
                return None
            if not path.is_file():
                print(f"[geoip] 数据库不存在，降级为 unknown: {path}", flush=True)
                self._failed_path = str(path)
                return None
            try:
                import geoip2.database

                self._reader = geoip2.database.Reader(str(path))
                self._loaded_path = str(path)
                print(f"[geoip] 已加载 {path}", flush=True)
                return self._reader
            except Exception as exc:  # noqa: BLE001 - GeoIP 不可用不应阻塞登录
                print(f"[geoip] 加载失败，降级为 unknown: {type(exc).__name__}: {exc}", flush=True)
                self._failed_path = str(path)
                return None

    def lookup(self, address: str) -> dict | None:
        config = self._config()
        if not config.get("enabled", True):
            return None
        text = str(address or "").strip()
        if not text or text == "unknown":
            return None
        try:
            import ipaddress

            if not ipaddress.ip_address(text).is_global:
                return None
        except ValueError:
            return None
        if text in self._cache:
            return self._cache[text]
        reader = self._ensure_reader()
        if reader is None:
            return None
        try:
            data = reader.city(text)
            location = data.location
            result = {
                "country_code": (data.country.iso_code or "") or None,
                "region": (data.subdivisions.most_specific.name if data.subdivisions else "") or None,
                "city": (data.city.name if data.city else "") or None,
                "latitude": location.latitude,
                "longitude": location.longitude,
                "asn": None,
            }
        except Exception:
            result = None
        if len(self._cache) >= _CACHE_MAX:
            self._cache.clear()
        self._cache[text] = result
        return result

    def close(self) -> None:
        if self._reader is not None:
            try:
                self._reader.close()
            except Exception:
                pass
            self._reader = None


geoip = GeoIPService()
