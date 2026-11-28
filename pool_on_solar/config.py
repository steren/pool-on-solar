"""Configuration loader for Pool on Solar (config.json + environment variable overrides)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import List, Optional

from pydantic import BaseModel, Field

DEFAULT_API_BASE_URL = 'https://fleet-api.prd.na.vn.cloud.tesla.com'
REPO_ROOT = Path(__file__).resolve().parent.parent


def parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    return default if raw is None else raw.strip().lower() in {'1', 'true', 'yes', 'on'}


class TeslaConfig(BaseModel):
    client_id: str = ''
    client_secret: str = ''
    energy_site_id: str = ''
    api_base_url: str = DEFAULT_API_BASE_URL


class PoolConfig(BaseModel):
    devices: List[str] = Field(default_factory=lambda: ['pool_pump', 'aux_1'])
    activation_excess_power: int = 2000
    deactivation_excess_power: int = 500
    max_operating_window_start: int = 8
    max_operating_window_end: int = 18
    min_operating_window_start: int = -1
    min_operating_window_end: int = -1
    minimum_battery: int = 50


class LightConfig(BaseModel):
    devices: List[str] = Field(default_factory=lambda: ['aux_B1', 'aux_B3', 'aux_B4'])
    minimum_battery: int = 50
    max_operating_window_end: int = 22


class IAquaLinkConfig(BaseModel):
    user_id: str = ''
    password: str = ''
    pool: PoolConfig = Field(default_factory=PoolConfig)
    light: LightConfig = Field(default_factory=LightConfig)


class LocationConfig(BaseModel):
    timezone: str = 'America/Los_Angeles'
    latitude: float = 37.3861
    longitude: float = -122.0839


class AppConfig(BaseModel):
    tesla: TeslaConfig = Field(default_factory=TeslaConfig)
    iaqualink: IAquaLinkConfig = Field(default_factory=IAquaLinkConfig)
    location: LocationConfig = Field(default_factory=LocationConfig)
    dry_run: bool = False
    schedule_cron: str = '*/15 * * * *'
    cache_ttl_seconds: int = 60


def load_config(config_file: Optional[str] = None) -> AppConfig:
    """Loads config from config.json (or POOL_CONFIG_JSON) plus environment overrides."""
    if env_json := os.getenv('POOL_CONFIG_JSON'):
        raw = json.loads(env_json)
    else:
        path = Path(config_file) if config_file else (REPO_ROOT / 'config.json')
        raw = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}

    cfg = AppConfig.model_validate(raw)
    cfg.tesla.client_id = os.getenv('TESLA_CLIENT_ID', cfg.tesla.client_id)
    cfg.tesla.client_secret = os.getenv('TESLA_CLIENT_SECRET', cfg.tesla.client_secret)
    cfg.tesla.energy_site_id = os.getenv('ENERGY_SITE_ID', cfg.tesla.energy_site_id)
    cfg.tesla.api_base_url = os.getenv('TESLA_API_BASE_URL', cfg.tesla.api_base_url)
    cfg.iaqualink.user_id = os.getenv('IAQUALINK_USER_ID', cfg.iaqualink.user_id)
    cfg.iaqualink.password = os.getenv('IAQUALINK_PASSWORD', cfg.iaqualink.password)
    cfg.dry_run = parse_bool_env('DRY_RUN', default=cfg.dry_run)
    cfg.cache_ttl_seconds = max(5, int(os.getenv('STATUS_CACHE_TTL_SECONDS', str(cfg.cache_ttl_seconds))))
    return cfg
