"""Configuration: YAML for tunables, .env for secrets."""

from __future__ import annotations

import functools
import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "config.yaml"


class Secrets(BaseSettings):
    """API credentials, read from .env or the process environment."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    fmp_api_key: str = ""
    reddit_client_id: str = ""
    reddit_client_secret: str = ""
    reddit_user_agent: str = "stock-hunter/0.1"
    sec_user_agent: str = "stock-hunter contact@example.com"
    x_api_key: str = ""
    x_api_secret: str = ""
    x_access_token: str = ""
    x_access_token_secret: str = ""


class UniverseConfig(BaseModel):
    exchanges: list[str] = ["NASDAQ", "NYSE", "AMEX"]
    include_otc: bool = False
    market_cap_min: float = 50_000_000
    market_cap_max: float = 2_000_000_000
    refresh_days: int = 7
    keep_all_tech: bool = True
    # Blank-check shells have no operations but describe the sectors they intend to buy.
    excluded_industries: list[str] = ["Shell Companies"]


class ThemeKeywords(BaseModel):
    strong: list[str] = []
    weak: list[str] = []


class FiltersConfig(BaseModel):
    min_price: float = 1.0
    min_avg_dollar_volume_20d: float = 200_000
    min_history_days: int = 126


class WeightsConfig(BaseModel):
    pillars: dict[str, float] = {"hype": 0.30, "fundamental": 0.30, "quant": 0.40}
    hype: dict[str, float] = {}
    fundamental: dict[str, float] = {}
    quant: dict[str, float] = {}


class ScanConfig(BaseModel):
    hype_candidate_count: int = 150
    trends_finalist_count: int = 40
    benchmarks: list[str] = ["IWM", "QQQ"]
    price_history_days: int = 400


class PostingConfig(BaseModel):
    top_n: int = 5
    dry_run_default: bool = True
    disclaimer: str = "Automated screen. Not financial advice - DYOR."


class AppConfig(BaseModel):
    data_dir: Path = Path("~/.local/share/stock-hunter")
    # "yahoo" | "fmp" | "auto" (FMP when a key is set, Yahoo otherwise)
    provider: str = "auto"
    universe: UniverseConfig = Field(default_factory=UniverseConfig)
    themes: dict[str, ThemeKeywords] = {}
    filters: FiltersConfig = Field(default_factory=FiltersConfig)
    weights: WeightsConfig = Field(default_factory=WeightsConfig)
    scan: ScanConfig = Field(default_factory=ScanConfig)
    posting: PostingConfig = Field(default_factory=PostingConfig)

    secrets: Secrets = Field(default_factory=Secrets)

    @property
    def resolved_data_dir(self) -> Path:
        return Path(self.data_dir).expanduser().resolve()

    @property
    def db_path(self) -> Path:
        return self.resolved_data_dir / "stockhunter.db"

    @property
    def cache_dir(self) -> Path:
        return self.resolved_data_dir / "cache"

    @property
    def log_dir(self) -> Path:
        return self.resolved_data_dir / "logs"

    def ensure_dirs(self) -> None:
        for path in (self.resolved_data_dir, self.cache_dir, self.log_dir):
            path.mkdir(parents=True, exist_ok=True)


def load_config(path: Path | None = None) -> AppConfig:
    """Load config.yaml (falling back to defaults) and merge in .env secrets.

    ``STOCK_HUNTER_DATA_DIR`` overrides the configured data directory, which keeps the
    cron wrapper and ad-hoc experiments off the live database.
    """
    config_path = path or Path(os.environ.get("STOCK_HUNTER_CONFIG", DEFAULT_CONFIG_PATH))
    raw: dict = {}
    if config_path.exists():
        raw = yaml.safe_load(config_path.read_text()) or {}
    if override := os.environ.get("STOCK_HUNTER_DATA_DIR"):
        raw["data_dir"] = override
    raw["secrets"] = Secrets()
    return AppConfig.model_validate(raw)


@functools.lru_cache(maxsize=1)
def get_config() -> AppConfig:
    cfg = load_config()
    cfg.ensure_dirs()
    return cfg
