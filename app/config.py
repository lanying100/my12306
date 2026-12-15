"""环境变量配置。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_str(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else default


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() not in ("0", "false", "no", "off")


@dataclass
class Config:
    data_dir: Path = field(default_factory=lambda: BASE_DIR / "data")
    db_path: Path = None  # type: ignore[assignment]
    host: str = "127.0.0.1"
    port: int = 8765
    rate_per_sec: float = 2.0
    rate_burst: float = 2.0
    max_online_requests_per_search: int = 800
    leg_cache_ttl_hours: float = 12.0
    price_cache_ttl_minutes: float = 10.0
    station_refresh_days: int = 7
    circuit_failure_threshold: int = 8
    circuit_cooldown_seconds: float = 180.0
    corridor_detour_ratio: float = 1.5
    corridor_margin_km: float = 150.0
    official_hubs_enabled: bool = True

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        if self.db_path is None:
            self.db_path = self.data_dir / "my12306.db"
        else:
            self.db_path = Path(self.db_path)

    @classmethod
    def from_env(cls) -> "Config":
        data_dir = Path(_env_str("MY12306_DATA_DIR", str(BASE_DIR / "data")))
        db_path_raw = os.environ.get("MY12306_DB_PATH")
        db_path = Path(db_path_raw.strip()) if db_path_raw and db_path_raw.strip() else data_dir / "my12306.db"
        return cls(
            data_dir=data_dir,
            db_path=db_path,
            host=_env_str("MY12306_HOST", "127.0.0.1"),
            port=_env_int("MY12306_PORT", 8765),
            rate_per_sec=max(0.05, _env_float("MY12306_RATE_PER_SEC", 2.0)),
            rate_burst=max(1.0, _env_float("MY12306_RATE_BURST", 2.0)),
            max_online_requests_per_search=max(0, _env_int("MY12306_MAX_ONLINE_REQUESTS_PER_SEARCH", 800)),
            leg_cache_ttl_hours=max(0.0, _env_float("MY12306_LEG_CACHE_TTL_HOURS", 12.0)),
            price_cache_ttl_minutes=max(0.0, _env_float("MY12306_PRICE_CACHE_TTL_MINUTES", 10.0)),
            station_refresh_days=max(0, _env_int("MY12306_STATION_REFRESH_DAYS", 7)),
            circuit_failure_threshold=max(1, _env_int("MY12306_CIRCUIT_FAILURE_THRESHOLD", 8)),
            circuit_cooldown_seconds=max(0.0, _env_float("MY12306_CIRCUIT_COOLDOWN_SECONDS", 180.0)),
            corridor_detour_ratio=max(1.0, _env_float("MY12306_CORRIDOR_DETOUR_RATIO", 1.5)),
            corridor_margin_km=max(0.0, _env_float("MY12306_CORRIDOR_MARGIN_KM", 150.0)),
            official_hubs_enabled=_env_bool("MY12306_OFFICIAL_HUBS", True),
        )

    @property
    def station_file(self) -> Path:
        return self.data_dir / "station_name.js"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)


def load_config() -> Config:
    return Config.from_env()
