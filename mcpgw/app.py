"""MCP authentication gateway.

Copilot  --(Entra ID token)-->  gateway  --(API credentials / token of that specific user)-->  vendor MCP
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urlencode

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route

from . import reports
from .config import BrandingConfig, Config, ServiceConfig, load_config, parse_config
from .credentials import is_complete, upstream_request_parts
from .entra import AuthError, EntraValidator, GraphClient, User
from .security import PORTAL_JS, RateLimiter, SecurityHeadersMiddleware, client_ip
from .store import Store
from .upstream_oauth import UpstreamAuthError, UpstreamOAuth, pkce_pair

log = logging.getLogger("mcpgw")
VERSION = os.environ.get("APP_VERSION", "dev")
FORWARD_REQ_HEADERS = ("content-type", "accept", "mcp-session-id", "mcp-protocol-version", "last-event-id")
FORWARD_RESP_HEADERS = ("content-type", "mcp-session-id", "cache-control")


@dataclass
class Ctx:
    cfg: Config
    store: Store
    validator: EntraValidator
    http: Optional[httpx.AsyncClient] = None
    oauth: Optional[UpstreamOAuth] = None
    graph: Optional[GraphClient] = None
    seen: dict = field(default_factory=dict)
    limiter: RateLimiter = field(default_factory=RateLimiter)
    sign_in_allowed: Optional[Callable[[Request], Optional[Response]]] = None


# ----------------------------------------------------------------- helpers
def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign_link(secret: str, oid: str, service: str, ttl: int) -> str:
    payload = _b64(json.dumps({"oid": oid, "svc": service, "exp": int(time.time()) + ttl}).encode())
    sig = _b64(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def verify_link(secret: str, token: str) -> Optional[dict]:
    try:
        payload, sig = token.split(".", 1)
        expected = _b64(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return None
        data = json.loads(_unb64(payload))
        return data if data["exp"] >= time.time() else None
    except Exception:  # noqa: BLE001
        return None


def page(brand: BrandingConfig, title: str, body: str, status: int = 200) -> HTMLResponse:
    logo = f'<img src="{html.escape(brand.logo_url)}" alt="" style="max-height:40px">' if brand.logo_url else ""
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} · {html.escape(brand.full_name)}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:560px;margin:15vh auto;padding:0 16px;color:#1f2937}}
h1{{font-size:1.4rem}}p{{line-height:1.5}}.brand{{display:flex;gap:10px;align-items:center;color:#6b7280;
font-size:.9rem;border-bottom:3px solid {brand.accent_color};padding-bottom:10px}}</style></head>
<body><div class="brand">{logo}{html.escape(brand.full_name)}</div><h1>{html.escape(title)}</h1>{body}</body></html>""",
        status_code=status,
    )


def stub_mcp(svc: ServiceConfig, brand: BrandingConfig, body: bytes, tool: str, tool_desc: str, message: str) -> Response:
    """Minimal MCP server with a single tool that explains what is missing (account not linked, etc.)."""
    try:
        msg = json.loads(body or b"null")
    except ValueError:
        return JSONResponse({"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": "Parse error"}}, status_code=400)
    batch = isinstance(msg, list)
    out, session_id = [], None
    for m in (msg if batch else [msg]):
        if not isinstance(m, dict) or "id" not in m or "method" not in m:
            continue
        method, rid = m["method"], m["id"]
        if method == "initialize":
            session_id = uuid.uuid4().hex
            result = {"protocolVersion": (m.get("params") or {}).get("protocolVersion") or "2025-06-18",
                      "capabilities": {"tools": {"listChanged": True}},
                      "serverInfo": {"name": f"{svc.display_name} ({brand.full_name})", "version": VERSION},
                      "instructions": f"{svc.display_name} is not yet available for this user. "
                                      f"Call {tool} and pass on the result."}
        elif method == "tools/list":
            result = {"tools": [{"name": tool, "description": tool_desc,
                                 "inputSchema": {"type": "object", "properties": {}}}]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": message}]}
        elif method in ("resources/list", "prompts/list"):
            result = {method.split("/")[0]: []}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        elif method == "ping":
            result = {}
        else:
            out.append({"jsonrpc": "2.0", "id": rid,
                        "error": {"code": -32601, "message": f"{svc.display_name} is not available"}})
            continue
        out.append({"jsonrpc": "2.0", "id": rid, "result": result})
    if not out:
        return Response(status_code=202)
    return JSONResponse(out if batch else out[0],
                        headers={"mcp-session-id": session_id} if session_id else {})


# ----------------------------------------------------------------- application
def _origin(url: str) -> str:
    from urllib.parse import urlsplit
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


def create_app(cfg: Config, *, jwks_uri: Optional[str] = None,
               http_client: Optional[httpx.AsyncClient] = None) -> Starlette:
    from . import portal

    store = Store(cfg.sqlite_path, cfg.encryption_key)
    ctx = Ctx(cfg=cfg, store=store, validator=EntraValidator(cfg.entra, jwks_uri=jwks_uri))

    @asynccontextmanager
    async def lifespan(app):
        ctx.http = http_client or httpx.AsyncClient(timeout=httpx.Timeout(30, read=300))
        ctx.oauth = UpstreamOAuth(cfg, store, ctx.http)
        ctx.graph = GraphClient(cfg.entra, ctx.http)
        yield
        if http_client is None:
            await ctx.http.aclose()

    def resource_metadata_url(key: str) -> str:
        return f"{cfg.public_base_url}/.well-known/oauth-protected-resource/mcp/{key}"

    def too_many(request: Request, key: str) -> Response:
        retry = str(ctx.limiter.retry_after(key))
        log.warning("Rate limit reached: %s", key)
        if request.url.path.startswith("/mcp/"):
            return JSONResponse({"error": "too_many_requests"}, status_code=429, headers={"Retry-After": retry})
        return page(cfg.branding, "Too many attempts", "<p>Wait a minute and try again.</p>", 429)

    def sign_in_allowed(request: Request) -> Optional[Response]:
        key = f"sign-in:{client_ip(request)}"
        if not ctx.limiter.hit(key, cfg.security.sign_ins_per_minute):
            return too_many(request, key)
        return None

    def note_seen(user: User) -> None:
        if time.time() - ctx.seen.get(user.oid, 0) > 300:
            ctx.seen[user.oid] = time.time()
            store.upsert_user(user.oid, user.upn, user.name, seen=True)

    # ---------------------------------------------------- metadata & health
    async def health(request: Request):
        return JSONResponse({"status": "ok", "version": VERSION, "services": list(cfg.services)})

    async def protected_resource(request: Request):
        key = request.path_params.get("service")
        scope = cfg.entra.required_scope
        return JSONResponse({
            "resource": f"{cfg.public_base_url}/mcp/{key}" if key else cfg.public_base_url,
            "authorization_servers": [cfg.entra.issuer],
            "scopes_supported": [f"api://{cfg.entra.client_id}/{scope}"] if scope else [],
            "bearer_methods_supported": ["header"],
        })

    # ---------------------------------------------------- forwarding
    async def forward(request: Request, body: bytes, url: str, extra_headers: dict) -> httpx.Response:
        headers = {h: request.headers[h] for h in FORWARD_REQ_HEADERS if h in request.headers}
        headers.update(extra_headers)
        headers["accept-encoding"] = "identity"
        req = ctx.http.build_request(request.method, url, headers=headers,
                                     content=body if request.method == "POST" else None)
        return await ctx.http.send(req, stream=True)

    def stream_back(upstream: httpx.Response) -> StreamingResponse:
        resp_headers = {h: upstream.headers[h] for h in FORWARD_RESP_HEADERS if h in upstream.headers}
        return StreamingResponse(upstream.aiter_bytes(), status_code=upstream.status_code,
                                 headers=resp_headers, background=BackgroundTask(upstream.aclose))

    def not_available(request: Request, svc: ServiceConfig, body: bytes, message: str) -> Response:
        if request.method == "POST":
            return stub_mcp(svc, cfg.branding, body, f"{svc.key.replace('-', '_')}_status",
                            f"Check why {svc.display_name} does not work yet for this user.", message)
        return Response(status_code=200 if request.method == "DELETE" else 405)

    async def mcp_credentials(request: Request, svc: ServiceConfig, user: User, body: bytes) -> Response:
        values = store.get_cred(user.oid, svc.key)
        if not values or not is_complete(svc, values):
            return not_available(request, svc, body,
                                 f"No {svc.display_name} API user has been linked to your account yet. "
                                 f"Ask an administrator to do this in the admin portal: {cfg.public_base_url}/admin")
        url, extra = upstream_request_parts(svc, values)
        try:
            upstream = await forward(request, body, url, extra)
        except httpx.HTTPError as e:
            log.warning("Upstream %s unreachable: %s", svc.key, e)
            return JSONResponse({"error": f"{svc.display_name} is unreachable"}, status_code=502)
        if upstream.status_code in (401, 403):
            detail = (await upstream.aread())[:300].decode(errors="replace")
            await upstream.aclose()
            log.warning("%s: %s rejects API credentials (%s): %s", user.upn, svc.key, upstream.status_code, detail)
            return not_available(request, svc, body,
                                 f"{svc.display_name} rejects the linked API credentials ({detail}). "
                                 "Ask an administrator to check them in the admin portal.")
        log.info("%s %s %s -> %s", user.upn, request.method, svc.key, upstream.status_code)
        return stream_back(upstream)

    async def mcp_oauth(request: Request, svc: ServiceConfig, user: User, body: bytes) -> Response:
        token = await ctx.oauth.access_token(user.oid, svc)
        reason = "Your account is not linked yet."
        for attempt in (1, 2):
            if not token:
                break
            try:
                upstream = await forward(request, body, svc.upstream_url, {"authorization": f"Bearer {token}"})
            except httpx.HTTPError as e:
                log.warning("Upstream %s unreachable: %s", svc.key, e)
                return JSONResponse({"error": f"{svc.display_name} is unreachable"}, status_code=502)
            if upstream.status_code in (401, 403):
                await upstream.aclose()
                if attempt == 1:
                    token = await ctx.oauth.access_token(user.oid, svc, force_refresh=True)
                    reason = "Your link has expired."
                    continue
                store.delete_token(user.oid, svc.key)
                token, reason = None, "Your link has been revoked or has expired."
                break
            log.info("%s %s %s -> %s", user.upn, request.method, svc.key, upstream.status_code)
            return stream_back(upstream)
        link = f"{cfg.public_base_url}/connect/{svc.key}?t=" + sign_link(
            cfg.link_secret, user.oid, svc.key, cfg.link_ttl_seconds)
        return not_available(request, svc, body,
                             f"{reason} Open this link to link your {svc.display_name} account "
                             f"(valid for {cfg.link_ttl_seconds // 60} minutes): {link}\n"
                             "Then start a new conversation in Copilot.")

    async def mcp_endpoint(request: Request):
        key = request.path_params["service"]
        is_reports = cfg.reports.enabled and key == cfg.reports.service
        svc = cfg.services.get(key)
        if not svc and not is_reports:
            return JSONResponse({"error": "unknown service"}, status_code=404)
        fail_key = f"auth-fail:{client_ip(request)}"
        if ctx.limiter.exceeded(fail_key, cfg.security.auth_failures_per_minute):
            return too_many(request, fail_key)
        auth = request.headers.get("authorization", "")
        try:
            if not auth.lower().startswith("bearer "):
                raise AuthError("No bearer token")
            user = await ctx.validator.validate_access_token(auth[7:].strip())
        except AuthError as e:
            ctx.limiter.record(fail_key)
            return JSONResponse(
                {"error": "unauthorized", "error_description": str(e)}, status_code=401,
                headers={"WWW-Authenticate": f'Bearer resource_metadata="{resource_metadata_url(key)}"'},
            )
        note_seen(user)
        body = await request.body()
        if is_reports:
            return reports.mcp_response(ctx, request, user, body)
        if svc.auth_type == "oauth":
            return await mcp_oauth(request, svc, user, body)
        return await mcp_credentials(request, svc, user, body)

    # ---------------------------------------------------- link flow (auth.type oauth only)
    async def connect(request: Request):
        if (blocked := sign_in_allowed(request)) is not None:
            return blocked
        svc = cfg.services.get(request.path_params["service"])
        data = verify_link(cfg.link_secret, request.query_params.get("t", ""))
        if not svc or svc.auth_type != "oauth" or not data or data["svc"] != svc.key:
            return page(cfg.branding, "Link invalid or expired",
                        "<p>Ask Copilot again to link your account to get a new link.</p>", 400)
        st, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        store.put_pending(f"e:{st}", {"oid": data["oid"], "svc": svc.key, "nonce": nonce}, ttl=600)
        params = {"client_id": cfg.entra.client_id, "response_type": "code", "response_mode": "query",
                  "redirect_uri": cfg.entra_redirect_uri(), "scope": "openid profile",
                  "state": st, "nonce": nonce}
        return RedirectResponse(f"{cfg.entra.authorize_endpoint}?{urlencode(params)}", status_code=302)

    async def entra_callback(request: Request):
        pending = store.pop_pending(f"e:{request.query_params.get('state', '')}")
        if not pending:
            return page(cfg.branding, "Session expired", "<p>Start linking again from Copilot.</p>", 400)
        try:
            user = await portal.entra_code_to_user(ctx, request, cfg.entra_redirect_uri(), pending["nonce"])
        except AuthError as e:
            log.warning("Entra callback failed: %s", e)
            return page(cfg.branding, "Sign-in failed", "<p>Your Microsoft sign-in could not be verified.</p>", 400)
        if pending.get("kind") == "report":
            return reports.finish_sign_in(ctx, request, user, pending)
        if user.oid != pending["oid"]:
            log.warning("Link for %s used by %s", pending["oid"], user.oid)
            return page(cfg.branding, "Wrong user", "<p>This link was created for a different user. "
                                               "Ask Copilot for a link yourself.</p>", 403)
        svc = cfg.services[pending["svc"]]
        verifier, challenge = pkce_pair()
        st2 = secrets.token_urlsafe(24)
        store.put_pending(f"u:{st2}", {"oid": user.oid, "name": user.upn, "svc": svc.key, "verifier": verifier}, ttl=600)
        try:
            url = await ctx.oauth.authorize_url(svc, st2, challenge)
        except UpstreamAuthError as e:
            log.error("Authorization URL %s: %s", svc.key, e)
            return page(cfg.branding, "Linking not possible", f"<p>{html.escape(str(e))}</p>", 502)
        return RedirectResponse(url, status_code=302)

    async def oauth_callback(request: Request):
        pending = store.pop_pending(f"u:{request.query_params.get('state', '')}")
        if not pending:
            return page(cfg.branding, "Session expired", "<p>Start linking again from Copilot.</p>", 400)
        svc = cfg.services[pending["svc"]]
        if "error" in request.query_params:
            msg = request.query_params.get("error_description") or request.query_params["error"]
            return page(cfg.branding, "Linking cancelled", f"<p>{html.escape(msg)}</p>", 400)
        try:
            tok = await ctx.oauth.exchange_code(svc, request.query_params.get("code", ""), pending["verifier"])
        except UpstreamAuthError as e:
            log.error("Code exchange %s: %s", svc.key, e)
            return page(cfg.branding, "Linking failed", f"<p>{html.escape(str(e))}</p>", 502)
        store.put_token(pending["oid"], svc.key, tok)
        store.audit(pending["name"], "oauth-linked", pending["oid"], svc.key)
        return page(cfg.branding, f"{svc.display_name} is linked",
                    "<p>You can close this window and start a new conversation in Copilot.</p>")

    async def portal_js(request: Request):
        return Response(PORTAL_JS, media_type="text/javascript", headers={"cache-control": "public, max-age=3600"})

    ctx.sign_in_allowed = sign_in_allowed

    # ---------------------------------------------------- report pages
    async def report_page(request: Request):
        report = store.get_report(request.path_params["report_id"])
        if not report:
            store.delete_expired_reports()
            return page(cfg.branding, "Report not found",
                        "<p>This report does not exist or has expired. Ask Copilot to create it again.</p>", 404)
        viewer = reports.viewer_of(request)
        if not viewer:
            return RedirectResponse(f"/auth/report?{urlencode({'next': request.url.path})}", status_code=302)
        if viewer["oid"] != report["owner_oid"]:
            log.warning("Report %s opened by someone else (%s)", request.path_params["report_id"], viewer["oid"])
            return page(cfg.branding, "No access", "<p>This report belongs to someone else.</p>", 403)
        return HTMLResponse(reports.render_page(ctx, report))

    async def report_sign_in(request: Request):
        if (blocked := sign_in_allowed(request)) is not None:
            return blocked
        return reports.start_sign_in(ctx, request)

    routes = [
        Route("/health", health),
        Route("/static/portal.js", portal_js),
        Route("/.well-known/oauth-protected-resource", protected_resource),
        Route("/.well-known/oauth-protected-resource/mcp/{service}", protected_resource),
        Route("/mcp/{service}", mcp_endpoint, methods=["GET", "POST", "DELETE"]),
        Route("/connect/{service}", connect),
        Route("/auth/entra/callback", entra_callback),
        Route("/oauth/callback", oauth_callback),
        *([Route(f"/{cfg.reports.service}/{{report_id}}", report_page),
           Route("/auth/report", report_sign_in)] if cfg.reports.enabled else []),
        *portal.routes(ctx),
    ]
    https = cfg.public_base_url.startswith("https://")
    middleware = [
        Middleware(SecurityHeadersMiddleware, https=https, form_action_extra=[cfg.entra.authority],
                   style_extra=[_origin(cfg.branding.font_css_url)] if cfg.branding.font_css_url else [],
                   font_extra=["https:"] if cfg.branding.font_css_url else []),
        Middleware(SessionMiddleware, secret_key=cfg.session_secret, session_cookie="mcpgw_admin",
                   max_age=cfg.security.admin_session_minutes * 60, same_site="lax", https_only=https),
    ]
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.ctx = ctx
    return app


def app_from_env() -> Starlette:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    inline = os.environ.get("MCPGW_CONFIG_YAML", "").strip()
    cfg = parse_config(inline) if inline else load_config(os.environ.get("MCPGW_CONFIG", "/app/config.yaml"))
    return create_app(cfg)
