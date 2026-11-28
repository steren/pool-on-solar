"""FastAPI JSON & OAuth API for Pool on Solar (static frontend served from public/)."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import os
import secrets
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response

from pool_on_solar.cache import (
    DASHBOARD_STATUS_TAG,
    TESLA_SITE_TAG,
    AppCache,
    create_app_cache,
)
from pool_on_solar.config import AppConfig, load_config, parse_bool_env
from pool_on_solar.oauth import (
    build_authorization_url,
    discover_energy_site_id,
    exchange_code_for_tokens,
    register_partner_domain,
)
from pool_on_solar.status import StatusCollector
from pool_on_solar.storage import StateStore, create_state_store
from pool_on_solar.tesla_fleet import (
    DEFAULT_SCOPES,
    TOKEN_STATE_KEY,
    build_httpx_client,
)

STATE_COOKIE_NAME = 'tesla_oauth_state'
SESSION_COOKIE_NAME = 'pool_dashboard_session'
WELL_KNOWN_KEY_PATH = '/.well-known/appspecific/com.tesla.3p.public-key.pem'
NO_STORE_HEADERS = {'Cache-Control': 'no-store'}


@dataclass(frozen=True)
class _Runtime:
    config: AppConfig
    store: StateStore
    cache: AppCache
    collector: StatusCollector


@lru_cache(maxsize=1)
def _default_runtime() -> _Runtime:
    cfg = load_config()
    store = create_state_store()
    cache = create_app_cache()
    return _Runtime(
        config=cfg,
        store=store,
        cache=cache,
        collector=StatusCollector(cfg, store, cache=cache),
    )


def load_public_key_pem() -> Optional[str]:
    env_pem = os.getenv('TESLA_PUBLIC_KEY_PEM')
    return (env_pem.replace('\\n', '\n').strip() + '\n') if env_pem else None


def _json_error(status_code: int, message: str) -> JSONResponse:
    return JSONResponse(
        content={'error': message},
        status_code=status_code,
        headers=NO_STORE_HEADERS,
    )


def _request_host(request: Request) -> str:
    forwarded = request.headers.get('x-forwarded-host')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return (request.headers.get('host') or 'localhost:3000').strip()


def _request_scheme(request: Request) -> str:
    forwarded = request.headers.get('x-forwarded-proto')
    if forwarded:
        return forwarded.split(',')[0].strip()
    host = _request_host(request)
    return 'http' if host.startswith(('localhost', '127.0.0.1')) else 'https'


def _is_same_origin(request: Request) -> bool:
    host = _request_host(request).lower()
    for header in ('origin', 'referer'):
        value = request.headers.get(header)
        if value:
            return (urlparse(value).netloc or '').lower() == host
    return True


def _effective_redirect_uri(request: Request) -> str:
    return os.getenv('TESLA_REDIRECT_URI') or (
        f'{_request_scheme(request)}://{_request_host(request)}/api/oauth/callback'
    )


def _effective_partner_domain(request: Request) -> str:
    override = os.getenv('TESLA_PARTNER_DOMAIN')
    if override:
        return override.strip().lower()
    return (urlparse(_effective_redirect_uri(request)).hostname or '').lower()


def _check_access_gate(request: Request) -> Optional[JSONResponse]:
    """Optional token gate (DASHBOARD_ACCESS_TOKEN) when not using Deployment Protection."""
    expected = os.getenv('DASHBOARD_ACCESS_TOKEN', '')
    if not expected:
        return None
    cookie_val = request.cookies.get(SESSION_COOKIE_NAME) or ''
    if cookie_val and secrets.compare_digest(cookie_val, expected):
        return None
    return _json_error(401, 'Authentication required.')


def create_app(
    config: Optional[AppConfig] = None,
    state_store: Optional[StateStore] = None,
    collector: Optional[StatusCollector] = None,
    cache: Optional[AppCache] = None,
    http_client_factory: Callable[[], Any] = build_httpx_client,
    public_key_loader: Callable[[], Optional[str]] = load_public_key_pem,
) -> FastAPI:
    app = FastAPI(title='Pool on Solar API', docs_url=None, redoc_url=None, openapi_url=None)

    def _runtime() -> _Runtime:
        if config and state_store and collector and cache:
            return _Runtime(config=config, store=state_store, cache=cache, collector=collector)
        default = _default_runtime()
        return _Runtime(
            config=config or default.config,
            store=state_store or default.store,
            cache=cache or default.cache,
            collector=collector or default.collector,
        )

    @app.get(WELL_KNOWN_KEY_PATH)
    def tesla_public_key() -> Response:
        pem = public_key_loader()
        if not pem:
            return PlainTextResponse(
                'Public key not configured (set TESLA_PUBLIC_KEY_PEM).\n',
                status_code=404,
                headers=NO_STORE_HEADERS,
            )
        return Response(
            content=pem.encode('utf-8'),
            media_type='application/x-pem-file',
            headers=NO_STORE_HEADERS,
        )

    @app.get('/api/healthz')
    def healthz() -> JSONResponse:
        return JSONResponse(content={'status': 'ok'}, headers=NO_STORE_HEADERS)

    @app.post('/api/auth')
    async def authenticate(request: Request) -> JSONResponse:
        expected = os.getenv('DASHBOARD_ACCESS_TOKEN', '')
        if not expected:
            return JSONResponse(content={'authenticated': True}, headers=NO_STORE_HEADERS)

        try:
            body = await request.json()
        except Exception:
            body = {}
        provided = str(body.get('token') or '') if isinstance(body, dict) else ''
        if not provided or not secrets.compare_digest(provided, expected):
            return _json_error(401, 'Invalid access token.')

        resp = JSONResponse(content={'authenticated': True}, headers=NO_STORE_HEADERS)
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=expected,
            max_age=2592000,
            path='/',
            httponly=True,
            samesite='lax',
            secure=_request_scheme(request) == 'https',
        )
        return resp

    @app.get('/api/status')
    def api_status(request: Request) -> JSONResponse:
        if gate := _check_access_gate(request):
            return gate
        rt = _runtime()
        force = (request.query_params.get('refresh') or '').lower() in {'1', 'true', 'yes'}
        snapshot = rt.collector.get_snapshot(
            force_refresh=force,
            oidc_token=request.headers.get('x-vercel-oidc-token'),
        )
        return JSONResponse(content=snapshot, headers=NO_STORE_HEADERS)

    @app.post('/api/scheduler/{action}')
    def toggle_scheduler(action: str, request: Request) -> JSONResponse:
        if action not in {'pause', 'resume'}:
            return _json_error(404, 'Not found.')
        if gate := _check_access_gate(request):
            return gate
        if not _is_same_origin(request):
            return _json_error(403, 'Cross-origin POST rejected.')

        rt = _runtime()
        try:
            scheduler = rt.collector.toggle_scheduler(
                action, oidc_token=request.headers.get('x-vercel-oidc-token')
            )
        except Exception as err:
            return _json_error(502, f'Failed to {action} schedule: {err}')
        return JSONResponse(
            content={'status': 'ok', 'scheduler': scheduler},
            headers=NO_STORE_HEADERS,
        )

    @app.post('/api/oauth/register')
    def oauth_register(request: Request) -> JSONResponse:
        if gate := _check_access_gate(request):
            return gate
        if not _is_same_origin(request):
            return _json_error(403, 'Cross-origin POST rejected.')
        if not parse_bool_env('OAUTH_ENABLED', default=False):
            return _json_error(403, 'OAuth flow disabled. Set OAUTH_ENABLED=true first.')

        cfg = _runtime().config
        if not (cfg.tesla.client_id and cfg.tesla.client_secret):
            return _json_error(500, 'TESLA_CLIENT_ID and TESLA_CLIENT_SECRET must be set.')

        domain = _effective_partner_domain(request)
        try:
            with http_client_factory() as http:
                result = register_partner_domain(
                    http=http,
                    client_id=cfg.tesla.client_id,
                    client_secret=cfg.tesla.client_secret,
                    domain=domain,
                    api_base_url=cfg.tesla.api_base_url,
                    scopes=os.getenv('TESLA_SCOPES', DEFAULT_SCOPES),
                )
        except Exception as err:
            return _json_error(502, f'Failed to register {domain}: {err}')
        return JSONResponse(content=result, headers=NO_STORE_HEADERS)

    @app.get('/api/oauth/login')
    def oauth_login(request: Request) -> Response:
        if gate := _check_access_gate(request):
            return gate
        if not parse_bool_env('OAUTH_ENABLED', default=False):
            return _json_error(403, 'OAuth flow disabled. Set OAUTH_ENABLED=true first.')

        cfg = _runtime().config
        if not (cfg.tesla.client_id and cfg.tesla.client_secret):
            return _json_error(500, 'TESLA_CLIENT_ID and TESLA_CLIENT_SECRET must be set.')

        state = secrets.token_urlsafe(24)
        auth_url = build_authorization_url(
            client_id=cfg.tesla.client_id,
            redirect_uri=_effective_redirect_uri(request),
            state=state,
            scopes=os.getenv('TESLA_SCOPES', DEFAULT_SCOPES),
        )
        resp = RedirectResponse(url=auth_url, status_code=302, headers=NO_STORE_HEADERS)
        resp.set_cookie(
            key=STATE_COOKIE_NAME,
            value=state,
            max_age=600,
            path='/',
            httponly=True,
            samesite='lax',
            secure=_request_scheme(request) == 'https',
        )
        return resp

    @app.get('/api/oauth/callback')
    def oauth_callback(request: Request) -> JSONResponse:
        if gate := _check_access_gate(request):
            return gate
        if not parse_bool_env('OAUTH_ENABLED', default=False):
            return _json_error(403, 'OAuth flow disabled. Set OAUTH_ENABLED=true first.')

        query = request.query_params
        if 'error' in query:
            err = query.get('error') or ''
            desc = query.get('error_description') or ''
            return _json_error(400, f'Tesla authorization error: {err} {desc}'.strip())

        code = query.get('code') or ''
        returned_state = query.get('state') or ''
        expected_state = request.cookies.get(STATE_COOKIE_NAME)

        if not code:
            return _json_error(400, 'Missing authorization code.')
        if not expected_state or not secrets.compare_digest(returned_state, expected_state):
            return _json_error(400, 'Invalid or missing OAuth state cookie.')

        rt = _runtime()
        cfg = rt.config
        try:
            with http_client_factory() as http:
                token_data = exchange_code_for_tokens(
                    http=http,
                    client_id=cfg.tesla.client_id,
                    client_secret=cfg.tesla.client_secret,
                    code=code,
                    redirect_uri=_effective_redirect_uri(request),
                    api_base_url=cfg.tesla.api_base_url,
                    scopes=os.getenv('TESLA_SCOPES', DEFAULT_SCOPES),
                )
                energy_site_id = discover_energy_site_id(
                    http=http,
                    access_token=token_data['access_token'],
                    api_base_url=cfg.tesla.api_base_url,
                )
            rt.store.set_json(TOKEN_STATE_KEY, token_data)
            rt.cache.expire_tag([DASHBOARD_STATUS_TAG, TESLA_SITE_TAG])
        except Exception as err:
            return _json_error(502, str(err))

        resp = JSONResponse(
            content={
                'status': 'connected',
                'storage': rt.store.backend_name,
                'energy_site_id': energy_site_id,
            },
            headers=NO_STORE_HEADERS,
        )
        resp.delete_cookie(key=STATE_COOKIE_NAME, path='/')
        return resp

    return app


app = create_app()
