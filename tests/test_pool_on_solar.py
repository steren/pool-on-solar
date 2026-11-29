"""Offline unit and FastAPI integration tests for Pool on Solar on Vercel."""

from __future__ import annotations

import asyncio
import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from vercel.schedules import ScheduleMetadata, get_registered_schedules

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import app as app_mod  # noqa: E402
import jobs as jobs_mod  # noqa: E402
from pool_on_solar.analysis import (  # noqa: E402
    exchange_vercel_oidc_for_gcp_access_token,
    run_daily_analysis,
)
from pool_on_solar.automation import (  # noqa: E402
    Controller,
    run_scheduled_automation,
)
from pool_on_solar.cache import (  # noqa: E402
    DASHBOARD_SNAPSHOT_CACHE_KEY,
    MemoryCache,
    VercelRuntimeCache,
    create_app_cache,
)
from pool_on_solar.config import AppConfig, load_config, parse_bool_env  # noqa: E402
from pool_on_solar.status import StatusCollector  # noqa: E402
from pool_on_solar.storage import (  # noqa: E402
    LocalFileStateStore,
    VercelBlobStateStore,
    create_state_store,
)
from pool_on_solar.tesla_fleet import (  # noqa: E402
    TOKEN_STATE_KEY,
    TeslaFleetClient,
    TokenData,
    build_authorization_url,
    discover_energy_site_id,
    exchange_code_for_tokens,
    register_partner_domain,
)
from pool_on_solar.vercel_schedules import VercelSchedulesClient  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload) if not isinstance(payload, str) else payload

    def json(self):
        return self._payload


class _FakeHttpClient:
    def __init__(self, handlers):
        self._handlers = list(handlers)
        self.calls = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def post(self, url, data=None, json=None, headers=None):
        self.calls.append(('POST', url, {'data': data, 'json': json, 'headers': headers}))
        return self._handlers.pop(0)

    def get(self, url, params=None, headers=None):
        self.calls.append(('GET', url, {'params': params, 'headers': headers}))
        return self._handlers.pop(0)

    def request(self, method, url, params=None, json=None, headers=None):
        self.calls.append((method, url, {'params': params, 'json': json, 'headers': headers}))
        return self._handlers.pop(0)

    def close(self):
        self.closed = True


class VercelConfigAndStorageTests(unittest.TestCase):
    def test_vercel_json_schedules_and_python_version(self):
        self.assertEqual((REPO_ROOT / '.python-version').read_text(encoding='utf-8').strip(), '3.14')
        pyproject = (REPO_ROOT / 'pyproject.toml').read_text(encoding='utf-8')
        self.assertIn('>=3.14', pyproject)
        self.assertIn('fastapi', pyproject)
        self.assertIn('vercel-schedules', pyproject)

        vcfg = json.loads((REPO_ROOT / 'vercel.json').read_text(encoding='utf-8'))
        self.assertEqual(
            vcfg,
            {'schedules': {'pool-on-solar': {'runtime': 'python', 'root': '.', 'entrypoint': 'jobs'}}},
        )

    def test_all_python_files_compile_without_syntax_errors(self):
        for path in sorted(REPO_ROOT.rglob('*.py')):
            if any(part in {'.git', '.venv', '__pycache__'} for part in path.parts):
                continue
            compile(path.read_text(encoding='utf-8'), str(path.relative_to(REPO_ROOT)), 'exec')

    def test_config_loading_and_bool_env(self):
        with patch.dict(os.environ, {'DRY_RUN': 'false'}):
            self.assertFalse(parse_bool_env('DRY_RUN'))
        with patch.dict(os.environ, {'DRY_RUN': 'true'}):
            self.assertTrue(parse_bool_env('DRY_RUN'))

        with patch.dict(
            os.environ,
            {
                'TESLA_CLIENT_ID': 'cid-test',
                'ENERGY_SITE_ID': '2252243631420713',
                'IAQUALINK_USER_ID': 'u@example.com',
                'IAQUALINK_PASSWORD': 'secret',
            },
            clear=False,
        ):
            cfg = load_config()
            self.assertEqual(cfg.tesla.client_id, 'cid-test')
            self.assertEqual(cfg.tesla.energy_site_id, '2252243631420713')
            self.assertEqual(cfg.iaqualink.pool.devices, ['pool_pump', 'aux_1'])
            self.assertEqual(cfg.location.timezone, 'America/Los_Angeles')

    def test_local_state_store_roundtrip_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalFileStateStore(tmpdir)
            self.assertIsNone(store.get_json('missing/key.json'))
            store.set_json('tesla/token.json', {'access_token': 'a1', 'refresh_token': 'r1'})
            self.assertEqual(
                store.get_json('tesla/token.json'),
                {'access_token': 'a1', 'refresh_token': 'r1'},
            )
            mode = os.stat(Path(tmpdir) / 'tesla' / 'token.json').st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_vercel_blob_state_store_private_overwrite(self):
        stored = {}

        class _FakeBlobModule:
            @staticmethod
            def put_blob(pathname, body, **kwargs):
                assert kwargs['access'] == 'private'
                assert kwargs['allow_overwrite'] is True
                assert kwargs['add_random_suffix'] is False
                stored[pathname] = body

            @staticmethod
            def get_blob(pathname, **kwargs):
                assert kwargs['access'] == 'private'
                if pathname not in stored:
                    raise RuntimeError('BlobNotFoundError: not found')
                return types.SimpleNamespace(body=stored[pathname])

        store = VercelBlobStateStore(blob_module=_FakeBlobModule)
        self.assertIsNone(store.get_json('tesla/token.json'))
        store.set_json('tesla/token.json', {'access_token': 'blob-acc'})
        self.assertEqual(store.get_json('tesla/token.json'), {'access_token': 'blob-acc'})

    def test_create_state_store_precedence(self):
        with patch.dict(os.environ, {'BLOB_READ_WRITE_TOKEN': 'blob-tok'}, clear=True):
            self.assertEqual(create_state_store().backend_name, 'vercel-blob')

        with patch.dict(os.environ, {'BLOB_STORE_ID': 'store_123'}, clear=True):
            self.assertEqual(create_state_store().backend_name, 'vercel-blob')

        with patch.dict(os.environ, {'VERCEL': '1'}, clear=True):
            with self.assertRaises(RuntimeError):
                create_state_store()

    def test_vercel_runtime_cache_wrapper_and_fail_open_fallback(self):
        backed = {}
        backed_tags = {}

        class _FakeRuntimeCache:
            def get(self, key):
                return backed.get(key)

            def set(self, key, value, options=None):
                backed[key] = value
                backed_tags[key] = set((options or {}).get('tags') or ())

            def delete(self, key):
                backed.pop(key, None)
                backed_tags.pop(key, None)

            def expire_tag(self, tag):
                tags = {tag} if isinstance(tag, str) else set(tag)
                for k in list(backed.keys()):
                    if backed_tags.get(k, set()) & tags:
                        backed.pop(k, None)
                        backed_tags.pop(k, None)

        cache = VercelRuntimeCache(runtime_cache=_FakeRuntimeCache())
        cache.set('k1', {'v': 1}, ttl=60, tags=['dashboard-status'], name='test-entry')
        self.assertEqual(cache.get('k1'), {'v': 1})
        cache.expire_tag('dashboard-status')
        self.assertIsNone(cache.get('k1'))

        class _BrokenRuntimeCache:
            def get(self, _key):
                raise RuntimeError('sidecar unavailable')

            def set(self, _key, _value, _options=None):
                raise RuntimeError('sidecar unavailable')

            def delete(self, _key):
                raise RuntimeError('sidecar unavailable')

            def expire_tag(self, _tag):
                raise RuntimeError('sidecar unavailable')

        broken = VercelRuntimeCache(runtime_cache=_BrokenRuntimeCache())
        broken.set('fallback-key', 'ok', ttl=60, tags=['t1'])
        self.assertEqual(broken.get('fallback-key'), 'ok')
        broken.expire_tag('t1')
        self.assertIsNone(broken.get('fallback-key'))

        with patch.dict(os.environ, {'VERCEL': '1'}, clear=True):
            self.assertEqual(create_app_cache().backend_name, 'vercel-runtime-cache')
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(create_app_cache().backend_name, 'memory')


class TeslaFleetAndAutomationTests(unittest.TestCase):
    def test_token_refresh_rotation_and_401_retry(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalFileStateStore(tmpdir)
            store.set_json(
                TOKEN_STATE_KEY,
                TokenData('revoked-acc', 'ref-1', expires_at=time.time() + 10000).to_dict(),
            )
            fake_http = _FakeHttpClient([
                _FakeResponse(401, {'error': 'unauthorized'}),
                _FakeResponse(200, {
                    'access_token': 'new-acc',
                    'refresh_token': 'ref-2',
                    'expires_in': 28800,
                }),
                _FakeResponse(200, {'response': {'solar_power': 3500, 'load_power': 900}}),
            ])
            with TeslaFleetClient('cid', store, http_client=fake_http) as client:
                live = client.get_live_status('12345')
            self.assertEqual(live['solar_power'], 3500)
            self.assertEqual(store.get_json(TOKEN_STATE_KEY)['refresh_token'], 'ref-2')

    def test_energy_site_id_cached_across_clients(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalFileStateStore(tmpdir)
            store.set_json(
                TOKEN_STATE_KEY,
                TokenData('acc-1', 'ref-1', expires_at=time.time() + 10000).to_dict(),
            )
            cache = MemoryCache()
            fake_http = _FakeHttpClient([
                _FakeResponse(200, {'response': [{'energy_site_id': 2252243631420713, 'resource_type': 'battery'}]}),
            ])
            with TeslaFleetClient('cid', store, http_client=fake_http, cache=cache) as c1:
                self.assertEqual(c1.get_energy_site_id(), '2252243631420713')
            with TeslaFleetClient('cid', store, http_client=_FakeHttpClient([]), cache=cache) as c2:
                self.assertEqual(c2.get_energy_site_id(), '2252243631420713')
            self.assertEqual(len(fake_http.calls), 1)

    def test_oauth_helpers(self):
        url = build_authorization_url(
            client_id='cid',
            redirect_uri='https://hilo.steren.fr/api/oauth/callback',
            state='s123',
        )
        self.assertIn('energy_device_data', url)
        fake_http = _FakeHttpClient([
            _FakeResponse(200, {'access_token': 'p-tok'}),
            _FakeResponse(200, {'response': {'domain': 'hilo.steren.fr'}}),
            _FakeResponse(200, {'access_token': 'u-acc', 'refresh_token': 'u-ref', 'expires_in': 28800}),
            _FakeResponse(200, {'response': [{'energy_site_id': 999111, 'resource_type': 'battery'}]}),
        ])
        reg = register_partner_domain(
            fake_http, 'cid', 'csec', 'hilo.steren.fr', 'https://fleet-api.prd.na.vn.cloud.tesla.com'
        )
        self.assertEqual(reg['response']['domain'], 'hilo.steren.fr')
        toks = exchange_code_for_tokens(
            fake_http,
            'cid',
            'csec',
            'NA_1',
            'https://hilo.steren.fr/api/oauth/callback',
            'https://fleet-api.prd.na.vn.cloud.tesla.com',
        )
        self.assertEqual(toks['refresh_token'], 'u-ref')
        self.assertEqual(
            discover_energy_site_id(fake_http, toks['access_token'], 'https://fleet-api.prd.na.vn.cloud.tesla.com'),
            '999111',
        )

    def test_scheduled_automation_pool_control_and_stale_skip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalFileStateStore(tmpdir)
            cfg = AppConfig()
            controller = Controller(cfg, store)

            pump = types.SimpleNamespace(
                label='Pool Pump', state='0', is_on=False, turn_on=AsyncMock(), turn_off=AsyncMock()
            )
            cleaner = types.SimpleNamespace(
                label='Cleaner', state='0', is_on=False, turn_on=AsyncMock(), turn_off=AsyncMock()
            )
            with patch.object(controller, 'get_forced_operation_mode', return_value='flexible'):
                asyncio.run(
                    controller.update_pool({'pool_pump': pump, 'aux_1': cleaner}, 2600, 85.0)
                )
            pump.turn_on.assert_awaited_once()
            cleaner.turn_on.assert_not_awaited()

            cache = MemoryCache()
            cache.set(DASHBOARD_SNAPSHOT_CACHE_KEY, {'snapshot': {}, 'cached_at': time.time()}, ttl=60, tags=['dashboard-status'])

            mock_ctrl = MagicMock()
            mock_ctrl.control_home = AsyncMock(
                return_value={'excess_power': 2400, 'battery_percentage': 90.0, 'actions': ['Turned Pool Pump ON']}
            )
            res = asyncio.run(
                run_scheduled_automation(cfg, store, execution_id='exec-2', controller=mock_ctrl, cache=cache)
            )
            self.assertEqual(res['status'], 'succeeded')
            self.assertEqual(res['execution_id'], 'exec-2')
            self.assertIsNone(cache.get(DASHBOARD_SNAPSHOT_CACHE_KEY))

            dup = asyncio.run(
                run_scheduled_automation(cfg, store, execution_id='exec-2', controller=mock_ctrl, cache=cache)
            )
            self.assertEqual(dup['status'], 'skipped')
            self.assertEqual(dup['reason'], 'duplicate_execution')
            mock_ctrl.control_home.assert_awaited_once()

            stale_ts = (
                datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=30)
            ).isoformat()
            stale = asyncio.run(
                run_scheduled_automation(
                    cfg,
                    store,
                    execution_id='exec-3',
                    scheduled_at=stale_ts,
                    controller=mock_ctrl,
                    cache=cache,
                )
            )
            self.assertEqual(stale['reason'], 'stale_occurrence')

    def test_vercel_schedules_client_uses_official_sdk(self):
        calls = []
        session_options_seen = []

        class _FakeSession:
            def __init__(self, *, service_options):
                session_options_seen.append(service_options)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

        class _FakeOptions:
            def __init__(self, *, credentials_factory):
                self.credentials_factory = credentials_factory

        class _FakeSchedulesSdk:
            SchedulesServiceOptions = _FakeOptions

            @staticmethod
            def static_credentials_factory(token):
                return lambda: token

            @staticmethod
            def get_schedule(name, **kwargs):
                calls.append(('get', name, kwargs))
                return types.SimpleNamespace(
                    name=name,
                    is_active=True,
                    expression='*/15 * * * *',
                    timezone='America/Los_Angeles',
                )

            @staticmethod
            def disable_schedule(name, **kwargs):
                calls.append(('disable', name, kwargs))
                return types.SimpleNamespace(
                    name=name,
                    is_active=False,
                    expression='*/15 * * * *',
                    timezone='America/Los_Angeles',
                )

            @staticmethod
            def enable_schedule(name, **kwargs):
                calls.append(('enable', name, kwargs))
                return types.SimpleNamespace(
                    name=name,
                    is_active=True,
                    expression='*/15 * * * *',
                    timezone='America/Los_Angeles',
                )

        client = VercelSchedulesClient(
            schedule_name='pool-on-solar.automation',
            oidc_token='oidc-jwt-123',
            schedules_sdk=_FakeSchedulesSdk,
            session_factory=_FakeSession,
        )
        health = client.get_health()
        self.assertEqual(health['scheduler']['state'], 'ENABLED')
        self.assertEqual(health['scheduler']['schedule'], '*/15 * * * *')

        disabled = client.disable()
        self.assertEqual(disabled['state'], 'PAUSED')
        enabled = client.enable()
        self.assertEqual(enabled['state'], 'ENABLED')

        self.assertEqual([c[0] for c in calls], ['get', 'disable', 'enable'])
        self.assertEqual(len(session_options_seen), 3)
        self.assertEqual(session_options_seen[0][0].credentials_factory(), 'oidc-jwt-123')

    def test_daily_analysis_inserts_into_bigquery_and_wif_exchange(self):
        fake_sts_http = _FakeHttpClient([
            _FakeResponse(200, {'access_token': 'fed-tok'}),
            _FakeResponse(200, {'accessToken': 'gcp-bq-tok'}),
        ])
        bq_token = exchange_vercel_oidc_for_gcp_access_token(
            oidc_token='vercel-jwt',
            project_number='794799107782',
            pool_id='vercel-pool',
            provider_id='vercel-provider',
            service_account_email='bq-writer@pool-on-solar.iam.gserviceaccount.com',
            http_client=fake_sts_http,
        )
        self.assertEqual(bq_token, 'gcp-bq-tok')

        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalFileStateStore(tmpdir)
            store.set_json(
                TOKEN_STATE_KEY,
                TokenData('acc', 'ref', expires_at=time.time() + 10000).to_dict(),
            )
            cfg = AppConfig()
            cfg.tesla.client_id = 'cid'
            cfg.tesla.energy_site_id = '777'

            fake_http = _FakeHttpClient([
                _FakeResponse(200, {'response': {'time_series': [{'solar_power': 1000}]}}),
                _FakeResponse(200, {'response': {'time_series': [{'solar_energy_exported': 5000}]}}),
            ])
            fake_bq = MagicMock()
            fake_bq.insert_rows_json.return_value = []

            cache = MemoryCache()
            with (
                patch('pool_on_solar.tesla_fleet.build_httpx_client', return_value=fake_http),
                patch.dict(
                    os.environ,
                    {
                        'POWER_TABLE_ID': 'pool-on-solar.hilo_tesla.power',
                        'ENERGY_TABLE_ID': 'pool-on-solar.hilo_tesla.energy',
                    },
                ),
            ):
                res = run_daily_analysis(cfg, store, execution_id='daily-1', bq_client=fake_bq, cache=cache)
                dup = run_daily_analysis(cfg, store, execution_id='daily-1', bq_client=fake_bq, cache=cache)

            self.assertEqual(res['status'], 'succeeded')
            self.assertEqual(res['power_points'], 1)
            self.assertEqual(res['energy_points'], 1)
            self.assertEqual(dup['status'], 'skipped')
            self.assertEqual(dup['reason'], 'duplicate_execution')
            self.assertEqual(fake_bq.insert_rows_json.call_count, 2)
            fake_bq.insert_rows_json.assert_any_call(
                'pool-on-solar.hilo_tesla.power',
                [{'solar_power': 1000}],
                ignore_unknown_values=True,
            )
            fake_bq.insert_rows_json.assert_any_call(
                'pool-on-solar.hilo_tesla.energy',
                [{'solar_energy_exported': 5000}],
                ignore_unknown_values=True,
            )


class VercelWebAndJobFunctionsTests(unittest.TestCase):
    def test_static_frontend_assets(self):
        index_html = (REPO_ROOT / 'public' / 'index.html').read_text(encoding='utf-8')
        app_js = (REPO_ROOT / 'public' / 'app.js').read_text(encoding='utf-8')
        self.assertTrue((REPO_ROOT / 'public' / 'styles.css').is_file())

        for label in ('SOLAR', 'HOME', 'POWERWALL', 'GRID'):
            self.assertIn(label, index_html)
        self.assertIn('/api/status', app_js)
        self.assertIn('/api/scheduler/', app_js)

    def test_fastapi_endpoints_public_key_status_schedule_toggle_and_oauth(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalFileStateStore(tmpdir)
            cfg = AppConfig()
            cfg.tesla.client_id = 'cid-1'
            cfg.tesla.client_secret = 'csec-1'

            def fake_tesla(_cfg, _store):
                return (
                    {
                        'status': 'ok',
                        'solar_power': 300,
                        'load_power': 4200,
                        'excess_power': -3900,
                        'battery_power': 0,
                        'grid_power': 3900,
                        'grid_status': 'Active',
                        'percentage_charged': 97.0,
                        'battery_count': 2,
                    },
                    {'status': 'ok', 'expires_in_seconds': 7200},
                )

            def fake_iaq(_cfg):
                return {
                    'status': 'ok',
                    'system_name': 'Pool',
                    'pool': [{'key': 'pool_pump', 'label': 'Filter Pump', 'found': True, 'is_on': True}],
                    'lights': [{'key': 'aux_B1', 'label': 'Light Back', 'found': True, 'is_on': False}],
                    'temperatures': {'pool_temp': '78'},
                }

            sched_state = {'state': 'ENABLED'}
            toggled = []

            def fake_job_health(_cfg, _oidc):
                return {
                    'status': 'ok',
                    'job': {'name': 'pool-on-solar.automation', 'status': 'succeeded', 'completed_at': '2026-11-23T05:00:00Z'},
                    'scheduler': {'name': 'pool-on-solar.automation', 'state': sched_state['state'], 'schedule': '*/15 * * * *'},
                }

            def fake_toggle(_cfg, action, oidc):
                toggled.append((action, oidc))
                sched_state['state'] = 'PAUSED' if action == 'pause' else 'ENABLED'
                return {'name': 'pool-on-solar.automation', 'state': sched_state['state'], 'schedule': '*/15 * * * *'}

            shared_cache = MemoryCache()
            collector = StatusCollector(
                cfg,
                store,
                cache=shared_cache,
                tesla_fetcher=fake_tesla,
                iaqualink_fetcher=fake_iaq,
                job_health_fetcher=fake_job_health,
                scheduler_toggler=fake_toggle,
            )
            fake_http = _FakeHttpClient([
                _FakeResponse(200, {'access_token': 'partner-tok'}),
                _FakeResponse(200, {'response': {'domain': 'hilo.steren.fr'}}),
                _FakeResponse(200, {
                    'access_token': 'secret-acc',
                    'refresh_token': 'secret-ref',
                    'expires_in': 28800,
                    'token_type': 'Bearer',
                }),
                _FakeResponse(200, {'response': [{'energy_site_id': 2252243631420713, 'resource_type': 'battery'}]}),
            ])
            pem = '-----BEGIN PUBLIC KEY-----\nTESTKEY\n-----END PUBLIC KEY-----\n'

            app_obj = app_mod.create_app(
                config=cfg,
                state_store=store,
                collector=collector,
                cache=shared_cache,
                http_client_factory=lambda: fake_http,
                public_key_loader=lambda: pem,
            )

            with (
                patch.dict(os.environ, {'OAUTH_ENABLED': 'true'}),
                TestClient(app_obj, base_url='https://hilo.steren.fr', follow_redirects=False) as client,
            ):
                resp = client.get('/.well-known/appspecific/com.tesla.3p.public-key.pem')
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.text, pem)
                self.assertEqual(resp.headers.get('cache-control'), 'no-store')

                resp = client.get('/api/status')
                self.assertEqual(resp.status_code, 200)
                payload = resp.json()
                self.assertEqual(payload['tesla']['solar_power'], 300)
                self.assertEqual(payload['tesla']['battery_count'], 2)
                self.assertEqual(payload['job_health']['scheduler']['state'], 'ENABLED')

                resp = client.post(
                    '/api/scheduler/pause',
                    headers={
                        'Origin': 'https://hilo.steren.fr',
                        'x-vercel-oidc-token': 'req-oidc-tok',
                    },
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()['scheduler']['state'], 'PAUSED')
                self.assertEqual(toggled, [('pause', 'req-oidc-tok')])

                resp = client.post(
                    '/api/oauth/register',
                    headers={
                        'X-Forwarded-Host': 'hilo.steren.fr',
                        'X-Forwarded-Proto': 'https',
                        'Origin': 'https://hilo.steren.fr',
                    },
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()['response']['domain'], 'hilo.steren.fr')

                resp = client.get(
                    '/api/oauth/login',
                    headers={
                        'X-Forwarded-Host': 'hilo.steren.fr',
                        'X-Forwarded-Proto': 'https',
                    },
                )
                self.assertEqual(resp.status_code, 302)
                state = parse_qs(urlparse(resp.headers['location']).query)['state'][0]

                # TestClient automatically sends the Secure HttpOnly tesla_oauth_state cookie set by /api/oauth/login
                resp = client.get(
                    f'/api/oauth/callback?code=NA_ok&state={state}',
                    headers={
                        'X-Forwarded-Host': 'hilo.steren.fr',
                        'X-Forwarded-Proto': 'https',
                    },
                )
                self.assertEqual(resp.status_code, 200)
                cb = resp.json()
                self.assertEqual(cb['status'], 'connected')
                self.assertEqual(cb['energy_site_id'], '2252243631420713')
                self.assertEqual(store.get_json(TOKEN_STATE_KEY)['refresh_token'], 'secret-ref')

    def test_code_declared_schedule_jobs(self):
        names = [s.name for s in get_registered_schedules()]
        self.assertIn('automation', names)
        self.assertIn('analysis', names)

        meta = ScheduleMetadata(
            schedule_id='sched-1',
            execution_id='exec-1',
            name='pool-on-solar.automation',
            namespace='default',
            scheduled_at=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=30),
            source='static',
            expression='*/15 * * * *',
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalFileStateStore(tmpdir)
            cache = MemoryCache()
            with (
                patch.object(jobs_mod, 'create_state_store', return_value=store),
                patch.object(jobs_mod, 'create_app_cache', return_value=cache),
                patch.object(jobs_mod, 'load_config', return_value=AppConfig()),
                patch.object(
                    jobs_mod,
                    'run_scheduled_automation',
                    new=AsyncMock(return_value={'status': 'skipped', 'reason': 'stale_occurrence'}),
                ) as mock_run,
            ):
                asyncio.run(jobs_mod.automation_job(meta))
                mock_run.assert_awaited_once()
                self.assertEqual(mock_run.call_args.kwargs['execution_id'], 'exec-1')


if __name__ == '__main__':
    unittest.main()
