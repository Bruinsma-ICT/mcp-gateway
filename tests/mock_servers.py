"""Nep-Entra ID en nep-leverancier (OAuth + MCP) voor de integratietest."""
import base64
import hashlib
import json
import secrets
import time
from urllib.parse import urlencode

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route

TENANT = "11111111-2222-3333-4444-555555555555"
GW_CLIENT_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KID = "test-key"


class MockState:
    def __init__(self, base: str):
        self.base = base
        self.browser_user = "alice-oid"
        self.browser_roles = []
        self.graph_users = {}      # upn -> oid
        self.api_users = {}        # (user, secret) -> naam bij leverancier
        self.entra_codes = {}
        self.vendor_clients = {}
        self.vendor_codes = {}
        self.access_tokens = {}   # token -> user
        self.refresh_tokens = {}  # token -> user
        self.dcr_allowed_redirects = None  # None = alles toegestaan
        self.calls = []


def make_entra_token(base, oid, aud, scp="mcp.access", nonce=None, **extra):
    claims = {"iss": f"{base}/entra/{TENANT}/v2.0", "aud": aud, "oid": oid, "tid": TENANT,
              "preferred_username": f"{oid}@bruinsmakantoor.nl", "exp": int(time.time()) + 3600,
              "iat": int(time.time()), **extra}
    if scp:
        claims["scp"] = scp
    if nonce:
        claims["nonce"] = nonce
    return jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": KID})


def build_mock(st: MockState) -> Starlette:
    # ---------- Entra ----------
    async def jwks(request):
        jwk = json.loads(RSAAlgorithm.to_jwk(KEY.public_key()))
        jwk.update({"kid": KID, "use": "sig", "alg": "RS256"})
        return JSONResponse({"keys": [jwk]})

    async def entra_authorize(request: Request):
        q = request.query_params
        code = secrets.token_urlsafe(8)
        st.entra_codes[code] = {"user": st.browser_user, "nonce": q["nonce"], "roles": list(st.browser_roles)}
        return RedirectResponse(f"{q['redirect_uri']}?{urlencode({'code': code, 'state': q['state']})}")

    async def entra_token(request: Request):
        f = await request.form()
        if f.get("client_secret") != "gw-secret":
            return JSONResponse({"error": "invalid_client"}, status_code=401)
        if f["grant_type"] == "client_credentials":
            return JSONResponse({"access_token": "graph-token", "expires_in": 3600})
        c = st.entra_codes.pop(f["code"], None)
        if not c:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        return JSONResponse({"id_token": make_entra_token(st.base, c["user"], GW_CLIENT_ID, scp=None,
                                                          nonce=c["nonce"], roles=c["roles"])})

    async def graph_user(request: Request):
        if request.headers.get("authorization") != "Bearer graph-token":
            return JSONResponse({}, status_code=401)
        upn = request.path_params["upn"]
        if upn not in st.graph_users:
            return JSONResponse({"error": {"code": "Request_ResourceNotFound"}}, status_code=404)
        return JSONResponse({"id": st.graph_users[upn], "displayName": upn.split("@")[0].title(),
                             "userPrincipalName": upn, "accountEnabled": True})

    async def header_mcp(request: Request):
        """Leverancier met API-gegevens in headers (zoals Autotask)."""
        user = st.api_users.get((request.headers.get("x-api-user"), request.headers.get("x-api-secret")))
        if not request.headers.get("x-api-user"):
            return JSONResponse({"code": "AUTHENTICATION_FAILED",
                                 "message": "API credentials are incomplete: username is missing or blank."}, status_code=401)
        if not user:
            return JSONResponse({"code": "AUTHENTICATION_FAILED", "message": "Invalid credentials"}, status_code=401)
        if request.method == "DELETE":
            return Response(status_code=200)
        msg = await request.json()
        st.calls.append((user, msg.get("method"), request.query_params.get("tenant")))
        if "id" not in msg:
            return Response(status_code=202)
        if msg["method"] == "initialize":
            return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "header-vendor", "version": "1"}}}, headers={"mcp-session-id": "hv-1"})
        if msg["method"] == "tools/list":
            return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [
                {"name": "search_tickets", "inputSchema": {"type": "object"}},
                {"name": "get_company", "inputSchema": {"type": "object"}}]}})
        async def gen():
            payload = {"jsonrpc": "2.0", "id": msg["id"],
                       "result": {"content": [{"type": "text", "text": f"resultaat voor {user}"}]}}
            yield f"event: message\ndata: {json.dumps(payload)}\n\n".encode()
        return StreamingResponse(gen(), media_type="text/event-stream")

    # ---------- leverancier ----------
    async def prm(request):
        return JSONResponse({"resource": f"{st.base}/vendor/mcp",
                             "authorization_servers": [f"{st.base}/vendor"]})

    async def asmeta(request):
        b = f"{st.base}/vendor"
        return JSONResponse({"issuer": b, "authorization_endpoint": f"{b}/authorize",
                             "token_endpoint": f"{b}/token", "registration_endpoint": f"{b}/register",
                             "code_challenge_methods_supported": ["S256"]})

    async def register(request: Request):
        body = await request.json()
        if st.dcr_allowed_redirects is not None and not set(body["redirect_uris"]) <= st.dcr_allowed_redirects:
            return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)
        cid = "client-" + secrets.token_hex(4)
        st.vendor_clients[cid] = body["redirect_uris"]
        return JSONResponse({"client_id": cid, **body}, status_code=201)

    async def authorize(request: Request):
        q = request.query_params
        assert q["redirect_uri"] in st.vendor_clients[q["client_id"]]
        assert q["code_challenge_method"] == "S256"
        assert q["resource"] == f"{st.base}/vendor/mcp"
        code = secrets.token_urlsafe(8)
        st.vendor_codes[code] = {"user": f"vendor-{st.browser_user}", "challenge": q["code_challenge"],
                                 "client": q["client_id"]}
        return RedirectResponse(f"{q['redirect_uri']}?{urlencode({'code': code, 'state': q['state']})}")

    def issue(user):
        at, rt = secrets.token_urlsafe(16), secrets.token_urlsafe(16)
        st.access_tokens[at] = user
        st.refresh_tokens[rt] = user
        return {"access_token": at, "refresh_token": rt, "token_type": "Bearer", "expires_in": 3600}

    async def token(request: Request):
        f = await request.form()
        if f["grant_type"] == "authorization_code":
            c = st.vendor_codes.pop(f["code"], None)
            ch = base64.urlsafe_b64encode(hashlib.sha256(f["code_verifier"].encode()).digest()).rstrip(b"=").decode()
            if not c or ch != c["challenge"]:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            return JSONResponse(issue(c["user"]))
        user = st.refresh_tokens.pop(f.get("refresh_token"), None)
        if not user:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        return JSONResponse(issue(user))

    async def mcp(request: Request):
        auth = request.headers.get("authorization", "")
        user = st.access_tokens.get(auth[7:]) if auth.startswith("Bearer ") else None
        if not user:
            return JSONResponse({"error": "unauthorized"}, status_code=401, headers={
                "WWW-Authenticate": f'Bearer resource_metadata="{st.base}/.well-known/oauth-protected-resource/vendor/mcp"'})
        msg = await request.json()
        st.calls.append((user, msg.get("method")))
        if "id" not in msg:
            return Response(status_code=202)
        m = msg["method"]
        if m == "initialize":
            res = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                   "serverInfo": {"name": "vendor", "version": "1"}}
            return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "result": res},
                                headers={"mcp-session-id": "vendor-session-1"})
        if m == "tools/list":
            return JSONResponse({"jsonrpc": "2.0", "id": msg["id"],
                                 "result": {"tools": [{"name": "get_ticket", "inputSchema": {"type": "object"}}]}})
        if m == "tools/call":
            async def gen():
                payload = {"jsonrpc": "2.0", "id": msg["id"],
                           "result": {"content": [{"type": "text", "text": f"ticket voor {user}"}]}}
                yield f"event: message\ndata: {json.dumps(payload)}\n\n".encode()
            return StreamingResponse(gen(), media_type="text/event-stream")
        return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "nee"}})

    return Starlette(routes=[
        Route(f"/entra/{TENANT}/discovery/v2.0/keys", jwks),
        Route(f"/entra/{TENANT}/oauth2/v2.0/authorize", entra_authorize),
        Route(f"/entra/{TENANT}/oauth2/v2.0/token", entra_token, methods=["POST"]),
        Route("/graph/v1.0/users/{upn}", graph_user),
        Route("/hvendor/mcp", header_mcp, methods=["GET", "POST", "DELETE"]),
        Route("/.well-known/oauth-protected-resource/vendor/mcp", prm),
        Route("/.well-known/oauth-authorization-server/vendor", asmeta),
        Route("/vendor/register", register, methods=["POST"]),
        Route("/vendor/authorize", authorize),
        Route("/vendor/token", token, methods=["POST"]),
        Route("/vendor/mcp", mcp, methods=["GET", "POST", "DELETE"]),
    ])
