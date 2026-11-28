"""Live status collector (backed by Vercel Runtime Cache) for Tesla, iAquaLink, and Schedules."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import datetime
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from pool_on_solar.cache import (
    AUTOMATION_LAST_RUN_CACHE_KEY,
    DASHBOARD_SNAPSHOT_CACHE_KEY,
    DASHBOARD_STATUS_TAG,
    AppCache,
    MemoryCache,
)
from pool_on_solar.config import AppConfig
from pool_on_solar.storage import StateStore
from pool_on_solar.tesla_fleet import TeslaFleetClient
from pool_on_solar.vercel_schedules import VercelSchedulesClient


def _fetch_tesla_live(
    config: AppConfig,
    state_store: StateStore,
    cache: Optional[AppCache] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    if not config.tesla.client_id:
        return (
            {'status': 'unconfigured', 'error': 'TESLA_CLIENT_ID not configured'},
            {'status': 'unconfigured'},
        )

    with TeslaFleetClient(
        client_id=config.tesla.client_id,
        state_store=state_store,
        api_base_url=config.tesla.api_base_url,
        cache=cache,
    ) as client:
        site_id = config.tesla.energy_site_id or client.get_energy_site_id()
        live = client.get_live_status(site_id)
        token = client.current_token

    solar_power = live.get('solar_power')
    load_power = live.get('load_power')
    excess_power = (
        solar_power - load_power
        if solar_power is not None and load_power is not None
        else None
    )

    total_pack_energy = live.get('total_pack_energy')
    battery_count = (
        max(1, round(float(total_pack_energy) / 13500.0))
        if total_pack_energy and float(total_pack_energy) >= 9000.0
        else None
    )

    tesla_data: Dict[str, Any] = {
        'status': 'ok',
        'solar_power': solar_power,
        'load_power': load_power,
        'excess_power': excess_power,
        'battery_power': live.get('battery_power'),
        'grid_power': live.get('grid_power'),
        'grid_status': live.get('grid_status'),
        'percentage_charged': live.get('percentage_charged'),
        'total_pack_energy': total_pack_energy,
        'battery_count': battery_count,
        'storm_mode_active': live.get('storm_mode_active'),
        'timestamp': live.get('timestamp'),
    }

    token_health: Dict[str, Any] = {'status': 'ok', 'storage': state_store.backend_name}
    if token is not None:
        seconds_left = max(0, int(token.expires_at - time.time()))
        token_health['expires_in_seconds'] = seconds_left
        token_health['expires_at'] = datetime.datetime.fromtimestamp(
            token.expires_at, tz=datetime.timezone.utc
        ).isoformat()

    return tesla_data, token_health


async def _fetch_iaqualink_async(config: AppConfig) -> Dict[str, Any]:
    from iaqualink.client import AqualinkClient

    async with AqualinkClient(config.iaqualink.user_id, config.iaqualink.password) as client:
        systems = await client.get_systems()
        if not systems:
            return {'status': 'error', 'error': 'No iAquaLink systems found'}
        system = list(systems.values())[0]
        devices = await system.get_devices()

    def _serialize_device(key: str) -> Dict[str, Any]:
        dev = devices.get(key)
        if dev is None:
            return {'key': key, 'label': key, 'found': False, 'is_on': False, 'state': None}
        return {
            'key': key,
            'label': getattr(dev, 'label', key) or key,
            'found': True,
            'is_on': bool(getattr(dev, 'is_on', False)),
            'state': getattr(dev, 'state', None),
        }

    temps: Dict[str, Optional[str]] = {}
    for temp_key in ('pool_temp', 'spa_temp', 'air_temp'):
        dev = devices.get(temp_key)
        if dev is not None and getattr(dev, 'state', None) not in (None, ''):
            temps[temp_key] = str(dev.state)

    return {
        'status': 'ok',
        'system_name': getattr(system, 'name', None) or 'iAquaLink',
        'pool': [_serialize_device(k) for k in config.iaqualink.pool.devices],
        'lights': [_serialize_device(k) for k in config.iaqualink.light.devices],
        'temperatures': temps,
    }


def _fetch_iaqualink(config: AppConfig) -> Dict[str, Any]:
    if not config.iaqualink.user_id or not config.iaqualink.password:
        return {'status': 'unconfigured', 'error': 'iAquaLink credentials not configured'}
    return asyncio.run(_fetch_iaqualink_async(config))


def _fetch_schedule_health(
    config: AppConfig,
    oidc_token: Optional[str] = None,
) -> Dict[str, Any]:
    return VercelSchedulesClient(oidc_token=oidc_token).get_health(
        fallback_cron=config.schedule_cron
    )


def _toggle_vercel_schedule(
    config: AppConfig,
    action: str,
    oidc_token: Optional[str] = None,
) -> Dict[str, Any]:
    del config
    if action not in {'pause', 'resume'}:
        raise ValueError(f'Invalid scheduler action: {action}')
    client = VercelSchedulesClient(oidc_token=oidc_token)
    return client.disable() if action == 'pause' else client.enable()


class StatusCollector:
    """Thread-safe collector backed by Vercel Runtime Cache for Tesla, iAquaLink, and Schedules."""

    def __init__(
        self,
        config: AppConfig,
        state_store: StateStore,
        cache: Optional[AppCache] = None,
        tesla_fetcher: Optional[
            Callable[..., Tuple[Dict[str, Any], Dict[str, Any]]]
        ] = None,
        iaqualink_fetcher: Optional[Callable[[AppConfig], Dict[str, Any]]] = None,
        job_health_fetcher: Optional[
            Callable[[AppConfig, Optional[str]], Dict[str, Any]]
        ] = None,
        scheduler_toggler: Optional[
            Callable[[AppConfig, str, Optional[str]], Dict[str, Any]]
        ] = None,
    ) -> None:
        self._config = config
        self._state_store = state_store
        self._cache: AppCache = cache or MemoryCache()
        self._custom_tesla_fetcher = tesla_fetcher is not None
        self._tesla_fetcher = tesla_fetcher or _fetch_tesla_live
        self._iaqualink_fetcher = iaqualink_fetcher or _fetch_iaqualink
        self._job_health_fetcher = job_health_fetcher or _fetch_schedule_health
        self._scheduler_toggler = scheduler_toggler or _toggle_vercel_schedule
        self._lock = threading.Lock()

    def toggle_scheduler(
        self,
        action: str,
        oidc_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        result = self._scheduler_toggler(self._config, action, oidc_token)
        self._cache.expire_tag(DASHBOARD_STATUS_TAG)
        return result

    def get_snapshot(
        self,
        force_refresh: bool = False,
        oidc_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            now = time.time()
            if not force_refresh:
                cached_entry = self._cache.get(DASHBOARD_SNAPSHOT_CACHE_KEY)
                if (
                    isinstance(cached_entry, dict)
                    and isinstance(cached_entry.get('snapshot'), dict)
                ):
                    cached_at = float(cached_entry.get('cached_at', now))
                    age = max(0, int(now - cached_at))
                    if age < self._config.cache_ttl_seconds:
                        return {**cached_entry['snapshot'], 'cached': True, 'age_seconds': age}

            snapshot = self._collect_uncached(oidc_token=oidc_token)
            self._cache.set(
                DASHBOARD_SNAPSHOT_CACHE_KEY,
                {'snapshot': snapshot, 'cached_at': time.time()},
                ttl=self._config.cache_ttl_seconds,
                tags=[DASHBOARD_STATUS_TAG],
                name='dashboard-snapshot',
            )
            return {**snapshot, 'cached': False, 'age_seconds': 0}

    def _collect_uncached(self, oidc_token: Optional[str] = None) -> Dict[str, Any]:
        def safe_tesla() -> Tuple[Dict[str, Any], Dict[str, Any]]:
            try:
                if self._custom_tesla_fetcher:
                    return self._tesla_fetcher(self._config, self._state_store)
                return self._tesla_fetcher(self._config, self._state_store, self._cache)
            except Exception as err:
                return {'status': 'error', 'error': str(err)}, {'status': 'error', 'error': str(err)}

        def safe_iaqualink() -> Dict[str, Any]:
            try:
                return self._iaqualink_fetcher(self._config)
            except Exception as err:
                return {'status': 'error', 'error': str(err)}

        def safe_job_health() -> Dict[str, Any]:
            try:
                health = self._job_health_fetcher(self._config, oidc_token)
                last_run = self._cache.get(AUTOMATION_LAST_RUN_CACHE_KEY)
                if isinstance(last_run, dict):
                    job = dict(health.get('job') or {})
                    for field in ('status', 'started_at', 'completed_at', 'error'):
                        if not job.get(field) and last_run.get(field):
                            job[field] = last_run[field]
                    health = {**health, 'job': job}
                    if last_run.get('actions'):
                        health['last_run_actions'] = list(last_run['actions'])
                return health
            except Exception as err:
                return {'status': 'error', 'error': str(err)}

        with ThreadPoolExecutor(max_workers=3) as pool:
            tesla_future = pool.submit(safe_tesla)
            iaq_future = pool.submit(safe_iaqualink)
            job_future = pool.submit(safe_job_health)
            tesla_data, token_health = tesla_future.result()
            iaq_data = iaq_future.result()
            job_health = job_future.result()

        return {
            'fetched_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
            'cache_ttl_seconds': self._config.cache_ttl_seconds,
            'cache_backend': self._cache.backend_name,
            'thresholds': {
                'activation_excess_power': self._config.iaqualink.pool.activation_excess_power,
                'deactivation_excess_power': self._config.iaqualink.pool.deactivation_excess_power,
            },
            'tesla': tesla_data,
            'iaqualink': iaq_data,
            'job_health': job_health,
            'token_health': token_health,
        }
