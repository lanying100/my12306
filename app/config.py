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
    official_candidates_cache_minutes: float = 30.0
    sale_window_cache_minutes: float = 30.0
    update_check_url: str = "https://api.github.com/repos/lanying100/my12306/releases/latest"
    update_page_url: str = "https://github.com/lanying100/my12306/releases"
    # 自适应限速与并发抓取：按候选换乘点数量分档，先快后慢，成功时逐步恢复
    adaptive_rate_enabled: bool = True
    adaptive_small_hubs: int = 5
    adaptive_medium_hubs: int = 15
    adaptive_small_workers: int = 4
    adaptive_medium_workers: int = 4
    adaptive_large_workers: int = 3
    adaptive_small_rate: float = 6.0
    adaptive_medium_rate: float = 5.0
    adaptive_large_rate: float = 4.0
    adaptive_min_rate: float = 1.5
    adaptive_step_interval: int = 20
    adaptive_step_factor: float = 0.9
    adaptive_recover_interval: int = 20
    adaptive_recover_step: float = 0.5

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
            official_candidates_cache_minutes=max(
                0.0, _env_float("MY12306_OFFICIAL_CANDIDATES_TTL_MINUTES", 30.0)
            ),
            sale_window_cache_minutes=max(
                1.0, _env_float("MY12306_SALE_WINDOW_TTL_MINUTES", 30.0)
            ),
            update_check_url=_env_str(
                "MY12306_UPDATE_CHECK_URL",
                "https://api.github.com/repos/lanying100/my12306/releases/latest",
            ),
            update_page_url=_env_str(
                "MY12306_UPDATE_PAGE_URL",
                "https://github.com/lanying100/my12306/releases",
            ),
            adaptive_rate_enabled=_env_bool("MY12306_ADAPTIVE_RATE", True),
            adaptive_small_hubs=max(0, _env_int("MY12306_ADAPTIVE_SMALL_HUBS", 5)),
            adaptive_medium_hubs=max(0, _env_int("MY12306_ADAPTIVE_MEDIUM_HUBS", 15)),
            adaptive_small_workers=max(1, _env_int("MY12306_ADAPTIVE_SMALL_WORKERS", 4)),
            adaptive_medium_workers=max(1, _env_int("MY12306_ADAPTIVE_MEDIUM_WORKERS", 4)),
            adaptive_large_workers=max(1, _env_int("MY12306_ADAPTIVE_LARGE_WORKERS", 3)),
            adaptive_small_rate=max(0.05, _env_float("MY12306_ADAPTIVE_SMALL_RATE", 6.0)),
            adaptive_medium_rate=max(0.05, _env_float("MY12306_ADAPTIVE_MEDIUM_RATE", 5.0)),
            adaptive_large_rate=max(0.05, _env_float("MY12306_ADAPTIVE_LARGE_RATE", 4.0)),
            adaptive_min_rate=max(0.05, _env_float("MY12306_ADAPTIVE_MIN_RATE", 1.5)),
            adaptive_step_interval=max(0, _env_int("MY12306_ADAPTIVE_STEP_INTERVAL", 20)),
            adaptive_step_factor=min(
                1.0, max(0.1, _env_float("MY12306_ADAPTIVE_STEP_FACTOR", 0.9))
            ),
            adaptive_recover_interval=max(
                0, _env_int("MY12306_ADAPTIVE_RECOVER_INTERVAL", 20)
            ),
            adaptive_recover_step=max(
                0.0, _env_float("MY12306_ADAPTIVE_RECOVER_STEP", 0.5)
            ),
        )

    @property
    def station_file(self) -> Path:
        return self.data_dir / "station_name.js"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)


def load_config() -> Config:
    return Config.from_env()
