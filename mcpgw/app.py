"""MCP-authenticatiegateway.

Copilot  --(Entra ID-token)-->  gateway  --(API-gegevens / token van díe medewerker)-->  MCP van leverancier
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
from typing import Optional
from urllib.parse import urlencode

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route

from .config import Config, ServiceConfig, load_config
from .credentials import is_complete, upstream_request_parts
from .entra import AuthError, EntraValidator, GraphClient, User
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


# ----------------------------------------------------------------- hulpfuncties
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


def page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html lang="nl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:560px;margin:15vh auto;padding:0 16px;color:#1f2937}}
h1{{font-size:1.4rem}}p{{line-height:1.5}}</style></head>
<body><h1>{html.escape(title)}</h1>{body}</body></html>""",
        status_code=status,
    )


def stub_mcp(svc: ServiceConfig, body: bytes, tool: str, tool_desc: str, message: str) -> Response:
    """Mini-MCP-server met één tool die uitlegt wat er ontbreekt (account niet gekoppeld e.d.)."""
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
                      "serverInfo": {"name": f"{svc.display_name} (Bruinsma gateway)", "version": VERSION},
                      "instructions": f"{svc.display_name} is voor deze gebruiker nog niet beschikbaar. "
                                      f"Roep {tool} aan en geef het resultaat door."}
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
                        "error": {"code": -32601, "message": f"{svc.display_name} is niet beschikbaar"}})
            continue
        out.append({"jsonrpc": "2.0", "id": rid, "result": result})
    if not out:
        return Response(status_code=202)
    return JSONResponse(out if batch else out[0],
                        headers={"mcp-session-id": session_id} if session_id else {})


# ----------------------------------------------------------------- applicatie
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

    # ---------------------------------------------------- doorsturen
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
            return stub_mcp(svc, body, f"{svc.key.replace('-', '_')}_status",
                            f"Controleer waarom {svc.display_name} nog niet werkt voor deze medewerker.", message)
        return Response(status_code=200 if request.method == "DELETE" else 405)

    async def mcp_credentials(request: Request, svc: ServiceConfig, user: User, body: bytes) -> Response:
        values = store.get_cred(user.oid, svc.key)
        if not values or not is_complete(svc, values):
            return not_available(request, svc, body,
                                 f"Er is nog geen {svc.display_name} API-gebruiker aan jouw account gekoppeld. "
                                 f"Vraag een beheerder dit te doen in het beheerportaal: {cfg.public_base_url}/admin")
        url, extra = upstream_request_parts(svc, values)
        try:
            upstream = await forward(request, body, url, extra)
        except httpx.HTTPError as e:
            log.warning("Upstream %s onbereikbaar: %s", svc.key, e)
            return JSONResponse({"error": f"{svc.display_name} is niet bereikbaar"}, status_code=502)
        if upstream.status_code in (401, 403):
            detail = (await upstream.aread())[:300].decode(errors="replace")
            await upstream.aclose()
            log.warning("%s: %s weigert API-gegevens (%s): %s", user.upn, svc.key, upstream.status_code, detail)
            return not_available(request, svc, body,
                                 f"{svc.display_name} weigert de gekoppelde API-gegevens ({detail}). "
                                 "Vraag een beheerder ze te controleren in het beheerportaal.")
        log.info("%s %s %s -> %s", user.upn, request.method, svc.key, upstream.status_code)
        return stream_back(upstream)

    async def mcp_oauth(request: Request, svc: ServiceConfig, user: User, body: bytes) -> Response:
        token = await ctx.oauth.access_token(user.oid, svc)
        reason = "Je account is nog niet gekoppeld."
        for attempt in (1, 2):
            if not token:
                break
            try:
                upstream = await forward(request, body, svc.upstream_url, {"authorization": f"Bearer {token}"})
            except httpx.HTTPError as e:
                log.warning("Upstream %s onbereikbaar: %s", svc.key, e)
                return JSONResponse({"error": f"{svc.display_name} is niet bereikbaar"}, status_code=502)
            if upstream.status_code in (401, 403):
                await upstream.aclose()
                if attempt == 1:
                    token = await ctx.oauth.access_token(user.oid, svc, force_refresh=True)
                    reason = "Je koppeling is verlopen."
                    continue
                store.delete_token(user.oid, svc.key)
                token, reason = None, "Je koppeling is ingetrokken of verlopen."
                break
            log.info("%s %s %s -> %s", user.upn, request.method, svc.key, upstream.status_code)
            return stream_back(upstream)
        link = f"{cfg.public_base_url}/connect/{svc.key}?t=" + sign_link(
            cfg.link_secret, user.oid, svc.key, cfg.link_ttl_seconds)
        return not_available(request, svc, body,
                             f"{reason} Open deze link om je {svc.display_name}-account te koppelen "
                             f"(geldig {cfg.link_ttl_seconds // 60} minuten): {link}\n"
                             "Begin daarna een nieuw gesprek in Copilot.")

    async def mcp_endpoint(request: Request):
        svc = cfg.services.get(request.path_params["service"])
        if not svc:
            return JSONResponse({"error": "onbekende service"}, status_code=404)
        auth = request.headers.get("authorization", "")
        try:
            if not auth.lower().startswith("bearer "):
                raise AuthError("Geen bearer-token")
            user = await ctx.validator.validate_access_token(auth[7:].strip())
        except AuthError as e:
            return JSONResponse(
                {"error": "unauthorized", "error_description": str(e)}, status_code=401,
                headers={"WWW-Authenticate": f'Bearer resource_metadata="{resource_metadata_url(svc.key)}"'},
            )
        note_seen(user)
        body = await request.body()
        if svc.auth_type == "oauth":
            return await mcp_oauth(request, svc, user, body)
        return await mcp_credentials(request, svc, user, body)

    # ---------------------------------------------------- koppelflow (alleen auth.type oauth)
    async def connect(request: Request):
        svc = cfg.services.get(request.path_params["service"])
        data = verify_link(cfg.link_secret, request.query_params.get("t", ""))
        if not svc or svc.auth_type != "oauth" or not data or data["svc"] != svc.key:
            return page("Link ongeldig of verlopen",
                        "<p>Vraag Copilot opnieuw om je account te koppelen voor een nieuwe link.</p>", 400)
        st, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        store.put_pending(f"e:{st}", {"oid": data["oid"], "svc": svc.key, "nonce": nonce}, ttl=600)
        params = {"client_id": cfg.entra.client_id, "response_type": "code", "response_mode": "query",
                  "redirect_uri": cfg.entra_redirect_uri(), "scope": "openid profile",
                  "state": st, "nonce": nonce}
        return RedirectResponse(f"{cfg.entra.authorize_endpoint}?{urlencode(params)}", status_code=302)

    async def entra_callback(request: Request):
        pending = store.pop_pending(f"e:{request.query_params.get('state', '')}")
        if not pending:
            return page("Sessie verlopen", "<p>Start het koppelen opnieuw vanuit Copilot.</p>", 400)
        try:
            user = await portal.entra_code_to_user(ctx, request, cfg.entra_redirect_uri(), pending["nonce"])
        except AuthError as e:
            log.warning("Entra-callback mislukt: %s", e)
            return page("Inloggen mislukt", "<p>Je Microsoft-login kon niet worden gecontroleerd.</p>", 400)
        if user.oid != pending["oid"]:
            log.warning("Koppellink van %s gebruikt door %s", pending["oid"], user.oid)
            return page("Verkeerde gebruiker", "<p>Deze link is voor een andere medewerker aangemaakt. "
                                               "Vraag Copilot zelf om een koppellink.</p>", 403)
        svc = cfg.services[pending["svc"]]
        verifier, challenge = pkce_pair()
        st2 = secrets.token_urlsafe(24)
        store.put_pending(f"u:{st2}", {"oid": user.oid, "name": user.upn, "svc": svc.key, "verifier": verifier}, ttl=600)
        try:
            url = await ctx.oauth.authorize_url(svc, st2, challenge)
        except UpstreamAuthError as e:
            log.error("Autorisatie-URL %s: %s", svc.key, e)
            return page("Koppelen niet mogelijk", f"<p>{html.escape(str(e))}</p>", 502)
        return RedirectResponse(url, status_code=302)

    async def oauth_callback(request: Request):
        pending = store.pop_pending(f"u:{request.query_params.get('state', '')}")
        if not pending:
            return page("Sessie verlopen", "<p>Start het koppelen opnieuw vanuit Copilot.</p>", 400)
        svc = cfg.services[pending["svc"]]
        if "error" in request.query_params:
            msg = request.query_params.get("error_description") or request.query_params["error"]
            return page("Koppelen geannuleerd", f"<p>{html.escape(msg)}</p>", 400)
        try:
            tok = await ctx.oauth.exchange_code(svc, request.query_params.get("code", ""), pending["verifier"])
        except UpstreamAuthError as e:
            log.error("Code inwisselen %s: %s", svc.key, e)
            return page("Koppelen mislukt", f"<p>{html.escape(str(e))}</p>", 502)
        store.put_token(pending["oid"], svc.key, tok)
        store.audit(pending["name"], "oauth-gekoppeld", pending["oid"], svc.key)
        return page(f"{svc.display_name} is gekoppeld",
                    "<p>Je kunt dit venster sluiten en in Copilot een nieuw gesprek beginnen.</p>")

    routes = [
        Route("/health", health),
        Route("/.well-known/oauth-protected-resource", protected_resource),
        Route("/.well-known/oauth-protected-resource/mcp/{service}", protected_resource),
        Route("/mcp/{service}", mcp_endpoint, methods=["GET", "POST", "DELETE"]),
        Route("/connect/{service}", connect),
        Route("/auth/entra/callback", entra_callback),
        Route("/oauth/callback", oauth_callback),
        *portal.routes(ctx),
    ]
    middleware = [Middleware(SessionMiddleware, secret_key=cfg.session_secret, session_cookie="mcpgw_admin",
                             max_age=8 * 3600, same_site="lax",
                             https_only=cfg.public_base_url.startswith("https://"))]
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.ctx = ctx
    return app


def app_from_env() -> Starlette:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return create_app(load_config(os.environ.get("MCPGW_CONFIG", "/app/config.yaml")))
