"""FastAPI application serving the Pool on Solar dashboard, API, and Tesla Fleet OAuth routes."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from html import escape
import json
import os
import secrets
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from pool_on_solar.cache import (
    DASHBOARD_STATUS_TAG,
    TESLA_SITE_TAG,
    AppCache,
    create_app_cache,
)
from pool_on_solar.config import AppConfig, load_config, parse_bool_env
from pool_on_solar.dashboard import StatusCollector, render_dashboard_html
from pool_on_solar.oauth import (
    build_authorization_url,
    discover_energy_site_id,
    exchange_code_for_tokens,
    register_partner_domain,
)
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


def _render_simple_html(title: str, body_html: str, status_code: int = 200) -> HTMLResponse:
    doc = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escape(title)}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 680px; margin: 2rem auto; padding: 0 1rem; line-height: 1.5; background: #0c0d10; color: #f3f4f6; }}
    code, pre {{ background: #15171d; border: 1px solid #252832; padding: 0.15rem 0.35rem; border-radius: 6px; }}
    pre {{ padding: 0.75rem; overflow-x: auto; }}
    a {{ color: #60a5fa; }}
    .btn {{ display: inline-block; padding: 0.55rem 1rem; background: #f3f4f6; color: #0c0d10; text-decoration: none; border-radius: 8px; border: 0; cursor: pointer; font-size: 0.95rem; font-weight: 600; margin-right: 0.5rem; }}
    .btn.secondary {{ background: #252832; color: #f3f4f6; }}
    .box {{ background: #15171d; border: 1px solid #252832; border-radius: 12px; padding: 1rem 1.25rem; margin: 1rem 0; }}
    .ok {{ color: #4ade80; font-weight: 600; }}
    .warn {{ color: #fbbf24; font-weight: 600; }}
  </style>
</head>
<body>
  <h1>{escape(title)}</h1>
  {body_html}
</body>
</html>
"""
    return HTMLResponse(content=doc, status_code=status_code, headers=NO_STORE_HEADERS)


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
        f'{_request_scheme(request)}://{_request_host(request)}/oauth/callback'
    )


def _effective_partner_domain(request: Request) -> str:
    override = os.getenv('TESLA_PARTNER_DOMAIN')
    if override:
        return override.strip().lower()
    return (urlparse(_effective_redirect_uri(request)).hostname or '').lower()


def _check_access_gate(request: Request) -> Optional[Response]:
    """Optional token gate (DASHBOARD_ACCESS_TOKEN) when not using Deployment Protection."""
    expected = os.getenv('DASHBOARD_ACCESS_TOKEN', '')
    if not expected:
        return None

    cookie_val = request.cookies.get(SESSION_COOKIE_NAME) or ''
    if cookie_val and secrets.compare_digest(cookie_val, expected):
        return None

    query_val = request.query_params.get('token') or ''
    if query_val and secrets.compare_digest(query_val, expected):
        resp = RedirectResponse(
            url=request.url.path or '/',
            status_code=303,
            headers=NO_STORE_HEADERS,
        )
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

    return _render_simple_html(
        'Access Restricted',
        '<p>Sign in with your access token: append <code>?token=...</code> to the URL.</p>',
        status_code=401,
    )


def _oauth_disabled_response(message: str) -> HTMLResponse:
    return _render_simple_html('OAuth Flow Disabled', f'<p>{message}</p>', status_code=403)


def _missing_tesla_creds_response() -> HTMLResponse:
    return _render_simple_html(
        'Missing Configuration',
        '<p><code>TESLA_CLIENT_ID</code> and <code>TESLA_CLIENT_SECRET</code> must be set.</p>',
        status_code=500,
    )


def create_app(
    config: Optional[AppConfig] = None,
    state_store: Optional[StateStore] = None,
    collector: Optional[StatusCollector] = None,
    cache: Optional[AppCache] = None,
    http_client_factory: Callable[[], Any] = build_httpx_client,
    public_key_loader: Callable[[], Optional[str]] = load_public_key_pem,
) -> FastAPI:
    app = FastAPI(title='Pool on Solar', docs_url=None, redoc_url=None, openapi_url=None)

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

    @app.get('/healthz')
    def healthz() -> PlainTextResponse:
        return PlainTextResponse('ok\n', headers=NO_STORE_HEADERS)

    @app.get('/')
    def dashboard(request: Request) -> Response:
        if gate := _check_access_gate(request):
            return gate
        rt = _runtime()
        force = (request.query_params.get('refresh') or '').lower() in {'1', 'true', 'yes'}
        snapshot = rt.collector.get_snapshot(
            force_refresh=force,
            oidc_token=request.headers.get('x-vercel-oidc-token'),
        )
        return Response(
            content=render_dashboard_html(snapshot),
            media_type='text/html; charset=utf-8',
            headers=NO_STORE_HEADERS,
        )

    @app.get('/api/status')
    def api_status(request: Request) -> Response:
        if gate := _check_access_gate(request):
            return gate
        rt = _runtime()
        force = (request.query_params.get('refresh') or '').lower() in {'1', 'true', 'yes'}
        snapshot = rt.collector.get_snapshot(
            force_refresh=force,
            oidc_token=request.headers.get('x-vercel-oidc-token'),
        )
        return JSONResponse(content=snapshot, headers=NO_STORE_HEADERS)

    @app.post('/scheduler/{action}')
    def toggle_scheduler(action: str, request: Request) -> Response:
        if action not in {'pause', 'resume'}:
            return PlainTextResponse('Not Found\n', status_code=404, headers=NO_STORE_HEADERS)
        if gate := _check_access_gate(request):
            return gate
        if not _is_same_origin(request):
            return PlainTextResponse(
                'Cross-origin POST rejected.\n', status_code=403, headers=NO_STORE_HEADERS
            )
        rt = _runtime()
        try:
            rt.collector.toggle_scheduler(
                action, oidc_token=request.headers.get('x-vercel-oidc-token')
            )
        except Exception as err:
            return _render_simple_html(
                f'Failed to {action} schedule',
                f'<pre>{escape(str(err))}</pre><p><a href="/">Back</a></p>',
                status_code=502,
            )
        return RedirectResponse(url='/', status_code=303, headers=NO_STORE_HEADERS)

    @app.get('/oauth')
    def oauth_index(request: Request) -> Response:
        if gate := _check_access_gate(request):
            return gate
        if not parse_bool_env('OAUTH_ENABLED', default=False):
            return _oauth_disabled_response(
                'Set <code>OAUTH_ENABLED=true</code> in Vercel environment variables '
                'to run interactive Tesla OAuth setup. The public key endpoint remains active.'
            )
        rt = _runtime()
        key_status = (
            '<span class="ok">Configured</span>'
            if public_key_loader()
            else '<span class="warn">Missing (set TESLA_PUBLIC_KEY_PEM)</span>'
        )
        creds_status = (
            '<span class="ok">Configured</span>'
            if rt.config.tesla.client_id and rt.config.tesla.client_secret
            else '<span class="warn">Missing TESLA_CLIENT_ID / TESLA_CLIENT_SECRET</span>'
        )
        body = (
            '<div class="box">'
            f'<p><strong>Partner Domain:</strong> <code>{escape(_effective_partner_domain(request))}</code></p>'
            f'<p><strong>Redirect URI:</strong> <code>{escape(_effective_redirect_uri(request))}</code></p>'
            f'<p><strong>Public Key URL:</strong> <a href="{WELL_KNOWN_KEY_PATH}"><code>{WELL_KNOWN_KEY_PATH}</code></a> ({key_status})</p>'
            f'<p><strong>Tesla Client Credentials:</strong> {creds_status}</p>'
            f'<p><strong>Storage Backend:</strong> <code>{escape(rt.store.backend_name)}</code></p>'
            '</div>'
            '<div class="box">'
            '<form method="post" action="/oauth/register" style="display:inline">'
            '<button class="btn secondary" type="submit">1. Register Partner Domain</button></form>'
            '<a class="btn" href="/oauth/login">2. Login with Tesla</a>'
            '</div>'
        )
        return _render_simple_html('Tesla Fleet API OAuth Setup', body)

    @app.post('/oauth/register')
    def oauth_register(request: Request) -> Response:
        if gate := _check_access_gate(request):
            return gate
        if not _is_same_origin(request):
            return PlainTextResponse(
                'Cross-origin POST rejected.\n', status_code=403, headers=NO_STORE_HEADERS
            )
        if not parse_bool_env('OAUTH_ENABLED', default=False):
            return _oauth_disabled_response('Set <code>OAUTH_ENABLED=true</code> first.')

        cfg = _runtime().config
        if not (cfg.tesla.client_id and cfg.tesla.client_secret):
            return _missing_tesla_creds_response()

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
            return _render_simple_html(
                'Partner Registration Failed',
                f'<p>Failed to register <code>{escape(domain)}</code>:</p><pre>{escape(str(err))}</pre>'
                '<p><a href="/oauth">Back</a></p>',
                status_code=502,
            )

        return _render_simple_html(
            'Partner Domain Registered',
            f'<p class="ok">Registered <code>{escape(domain)}</code> with Tesla Fleet API.</p>'
            f'<pre>{escape(json.dumps(result, indent=2))}</pre>'
            '<p><a class="btn" href="/oauth/login">Continue to Tesla Login</a> <a href="/oauth">Back</a></p>',
        )

    @app.get('/oauth/login')
    def oauth_login(request: Request) -> Response:
        if gate := _check_access_gate(request):
            return gate
        if not parse_bool_env('OAUTH_ENABLED', default=False):
            return _oauth_disabled_response('Set <code>OAUTH_ENABLED=true</code> first.')

        cfg = _runtime().config
        if not (cfg.tesla.client_id and cfg.tesla.client_secret):
            return _missing_tesla_creds_response()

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

    @app.get('/oauth/callback')
    def oauth_callback(request: Request) -> Response:
        if gate := _check_access_gate(request):
            return gate
        if not parse_bool_env('OAUTH_ENABLED', default=False):
            return _oauth_disabled_response('Set <code>OAUTH_ENABLED=true</code> first.')

        query = request.query_params
        if 'error' in query:
            err = query.get('error') or ''
            desc = query.get('error_description') or ''
            return _render_simple_html(
                'Tesla Authorization Error',
                f'<p>Tesla returned an error: <code>{escape(err)}</code> {escape(desc)}</p>',
                status_code=400,
            )

        code = query.get('code') or ''
        returned_state = query.get('state') or ''
        expected_state = request.cookies.get(STATE_COOKIE_NAME)

        if not code:
            return _render_simple_html(
                'Missing Code',
                '<p>Callback URL did not contain a <code>code</code> parameter.</p>',
                status_code=400,
            )
        if not expected_state or not secrets.compare_digest(returned_state, expected_state):
            return _render_simple_html(
                'Invalid State',
                '<p>OAuth <code>state</code> cookie missing or mismatched. '
                'Please <a href="/oauth/login">start the login flow again</a>.</p>',
                status_code=400,
            )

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
        except Exception as err:
            return _render_simple_html(
                'Token Exchange Failed',
                f'<p>Could not exchange authorization code with Tesla:</p><pre>{escape(str(err))}</pre>',
                status_code=502,
            )

        try:
            rt.store.set_json(TOKEN_STATE_KEY, token_data)
            rt.cache.expire_tag([DASHBOARD_STATUS_TAG, TESLA_SITE_TAG])
        except Exception as err:
            return _render_simple_html(
                'Failed to Persist Tokens',
                f'<p>Tokens were received from Tesla, but could not be saved:</p><pre>{escape(str(err))}</pre>',
                status_code=500,
            )

        site_html = (
            f'<p><strong>Discovered <code>ENERGY_SITE_ID</code>:</strong> <code>{escape(energy_site_id)}</code></p>'
            if energy_site_id
            else ''
        )
        resp = _render_simple_html(
            'Tesla Authentication Complete',
            f'<p class="ok">OAuth tokens saved to <code>{escape(rt.store.backend_name)}</code>.</p>'
            f'{site_html}'
            '<p>Set <code>OAUTH_ENABLED=false</code> in Vercel project settings '
            'so only the dashboard and public key endpoint remain active.</p>'
            '<p><a class="btn" href="/">Open Dashboard</a></p>',
        )
        resp.delete_cookie(key=STATE_COOKIE_NAME, path='/')
        return resp

    return app


app = create_app()
