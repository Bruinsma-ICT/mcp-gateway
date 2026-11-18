import os
import re
import socket
import threading
import time

os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"

import httpx
import pytest
import uvicorn
from cryptography.fernet import Fernet
from starlette.testclient import TestClient

from mcpgw.app import create_app
from mcpgw.config import BrandingConfig, Config, CredentialField, EntraConfig, ServiceConfig, UpstreamOAuthConfig
from mcpgw.credentials import render
from tests.mock_servers import GW_CLIENT_ID, TENANT, MockState, build_mock, make_entra_token

GW = "http://testserver"
H = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="module")
def mock():
    port = free_port()
    st = MockState(f"http://127.0.0.1:{port}")
    server = uvicorn.Server(uvicorn.Config(build_mock(st), port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    yield st
    server.should_exit = True


@pytest.fixture()
def gw(mock, tmp_path):
    mock.browser_user, mock.browser_roles = "alice-oid", []
    mock.api_users.clear()
    mock.calls.clear()
    cfg = Config(
        public_base_url=GW,
        entra=EntraConfig(tenant_id=TENANT, client_id=GW_CLIENT_ID, client_secret="gw-secret",
                          audiences=[f"api://{GW_CLIENT_ID}"], required_scope="mcp.access",
                          authority=f"{mock.base}/entra", graph_base=f"{mock.base}/graph"),
        sqlite_path=str(tmp_path / "t.db"), encryption_key=Fernet.generate_key().decode(),
        session_secret="session-secret", link_secret="s3cret",
        branding=BrandingConfig(organization="Contoso", accent_color="#0b6e4f",
                                email_placeholder="name@contoso.example", support_text="Questions? Call the service desk."),
        services={
            "autotask": ServiceConfig(
                "autotask", "Autotask", f"{mock.base}/hvendor/mcp", "credentials",
                fields=[CredentialField("username", "API username"),
                        CredentialField("secret", "Secret", secret=True),
                        CredentialField("tenant", "Tenant")],
                headers={"X-Api-User": "{username}", "X-Api-Secret": "{secret}"},
                query={"tenant": "{tenant}"}),
            "oauthsvc": ServiceConfig("oauthsvc", "OAuth service", f"{mock.base}/vendor/mcp", "oauth",
                                      oauth=UpstreamOAuthConfig()),
        },
    )
    app = create_app(cfg, http_client=httpx.AsyncClient(trust_env=False, timeout=10))
    with TestClient(app, base_url=GW) as c:
        yield c


def bearer(mock, oid="alice-oid", **kw):
    kw.setdefault("preferred_username", f"{oid}@contoso.example")
    return {**H, "authorization": "Bearer " + make_entra_token(mock.base, oid, f"api://{GW_CLIENT_ID}", **kw)}


def rpc(method, id_=1, **params):
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params}


def browse(gw, url):
    ext = httpx.Client(trust_env=False)
    for _ in range(10):
        r = gw.get(url[len(GW):], follow_redirects=False) if url.startswith(GW) else ext.get(url, follow_redirects=False)
        if r.status_code in (302, 303, 307):
            loc = r.headers["location"]
            url = GW + loc if loc.startswith("/") else loc
            continue
        return r
    raise AssertionError("too many redirects")


def csrf_of(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def admin_login(gw, mock, oid="admin-oid"):
    mock.browser_user, mock.browser_roles = oid, ["Gateway.Admin"]
    r = browse(gw, GW + "/admin")
    mock.browser_user, mock.browser_roles = "alice-oid", []
    assert r.status_code == 200, r.text
    return csrf_of(r.text)


# ------------------------------------------------------------------ general
def test_render_templates():
    v = {"u": "api@x.com", "s": "secret"}
    assert render("{u}", v) == "api@x.com"
    assert render("Basic {basic:u:s}", v) == "Basic YXBpQHguY29tOnNlY3JldA=="
    assert render("{b64:s}", v) == "c2VjcmV0"


def test_missing_or_invalid_token(gw, mock):
    r = gw.post("/mcp/autotask", json=rpc("initialize"), headers=H)
    assert r.status_code == 401 and "resource_metadata" in r.headers["www-authenticate"]
    assert gw.post("/mcp/autotask", json=rpc("initialize"), headers=bearer(mock, scp="x")).status_code == 401
    bad = {**H, "authorization": "Bearer " + make_entra_token(mock.base, "x", "api://other-app")}
    assert gw.post("/mcp/autotask", json=rpc("initialize"), headers=bad).status_code == 401


# ------------------------------------------------------------------ API credentials via portal
def test_portal_requires_sign_in_and_role(gw, mock):
    r = gw.get("/admin", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/admin/login")
    mock.browser_user, mock.browser_roles = "bob-oid", []
    r = browse(gw, GW + "/admin")
    assert r.status_code == 403 and "Gateway.Admin" in r.text
    assert gw.get("/admin", follow_redirects=False).status_code == 302


def test_unlinked_user_sees_explanation(gw, mock):
    r = gw.post("/mcp/autotask", json=rpc("tools/list"), headers=bearer(mock))
    assert [t["name"] for t in r.json()["result"]["tools"]] == ["autotask_status"]
    r = gw.post("/mcp/autotask", json=rpc("tools/call", name="autotask_status"), headers=bearer(mock))
    assert "/admin" in r.json()["result"]["content"][0]["text"]


def test_full_admin_flow(gw, mock):
    # alice uses Copilot -> appears automatically in the portal
    gw.post("/mcp/autotask", json=rpc("initialize"), headers=bearer(mock))
    csrf = admin_login(gw, mock)
    assert "alice-oid@contoso.example" in gw.get("/admin").text

    # add a new user via Graph
    mock.graph_users["carol@contoso.example"] = "carol-oid"
    r = gw.post("/admin/users", data={"csrf": csrf, "upn": "carol@contoso.example"}, follow_redirects=False)
    assert r.headers["location"] == "/admin/users/carol-oid"
    r = gw.post("/admin/users", data={"csrf": csrf, "upn": "unknown@contoso.example"})
    assert "does not exist" in r.text

    # link API credentials + test
    mock.api_users[("api-alice", "secret-1")] = "Alice (API)"
    r = gw.post("/admin/users/alice-oid/autotask", follow_redirects=True, data={
        "csrf": csrf, "action": "save_test", "username": "api-alice", "secret": "secret-1", "tenant": "t1"})
    assert "saved" in r.text and "2 tools available" in r.text
    assert "secret-1" not in r.text           # the secret is never shown again
    assert 'value="api-alice"' in r.text

    # Copilot requests are forwarded with alice's API credentials
    r = gw.post("/mcp/autotask", json=rpc("initialize"), headers=bearer(mock))
    assert r.headers["mcp-session-id"] == "hv-1"
    r = gw.post("/mcp/autotask", json=rpc("tools/call", name="search_tickets"), headers=bearer(mock))
    assert "result for Alice (API)" in r.text
    assert mock.calls[-1] == ("Alice (API)", "tools/call", "t1")

    # leaving the secret empty = unchanged; changing the username works
    mock.api_users[("api-alice-2", "secret-1")] = "Alice 2"
    gw.post("/admin/users/alice-oid/autotask", data={
        "csrf": csrf, "action": "save", "username": "api-alice-2", "secret": "", "tenant": "t1"})
    r = gw.post("/mcp/autotask", json=rpc("tools/call", name="x"), headers=bearer(mock))
    assert "result for Alice 2" in r.text

    # bob stays unlinked
    r = gw.post("/mcp/autotask", json=rpc("tools/list"), headers=bearer(mock, "bob-oid"))
    assert r.json()["result"]["tools"][0]["name"] == "autotask_status"

    # vendor rejects credentials -> explanation instead of 401 (otherwise Copilot asks to sign in again)
    mock.api_users.clear()
    r = gw.post("/mcp/autotask", json=rpc("tools/call", name="autotask_status"), headers=bearer(mock))
    assert r.status_code == 200 and "rejects" in r.json()["result"]["content"][0]["text"]

    # unlink + audit log
    gw.post("/admin/users/alice-oid/autotask/unlink", data={"csrf": csrf})
    r = gw.post("/mcp/autotask", json=rpc("tools/list"), headers=bearer(mock))
    assert r.json()["result"]["tools"][0]["name"] == "autotask_status"
    audit = gw.get("/admin/audit").text
    for action in ("signed-in", "user-added", "credentials-saved", "connection-tested", "unlinked"):
        assert action in audit
    assert "secret-1" not in audit

    # delete user
    gw.post("/admin/users/carol-oid/delete", data={"csrf": csrf})
    assert "carol@" not in gw.get("/admin").text


def test_csrf_required(gw, mock):
    admin_login(gw, mock)
    gw.post("/mcp/autotask", json=rpc("initialize"), headers=bearer(mock))
    r = gw.post("/admin/users/alice-oid/autotask", data={"csrf": "wrong", "username": "a", "secret": "b", "tenant": "c"})
    assert r.status_code == 400
    assert gw.app.state.ctx.store.get_cred("alice-oid", "autotask") is None


def test_incomplete_credentials_rejected(gw, mock):
    csrf = admin_login(gw, mock)
    gw.post("/mcp/autotask", json=rpc("initialize"), headers=bearer(mock))
    r = gw.post("/admin/users/alice-oid/autotask", data={"csrf": csrf, "action": "save", "username": "a", "secret": ""})
    assert "fill in all fields" in r.text


def test_secrets_stored_encrypted(gw, mock, tmp_path):
    gw.app.state.ctx.store.put_cred("x", "autotask", {"secret": "topsecret"}, "test")
    assert b"topsecret" not in (tmp_path / "t.db").read_bytes()


# ------------------------------------------------------------------ OAuth mode (still supported)
def oauth_link(gw, mock, oid="alice-oid"):
    r = gw.post("/mcp/oauthsvc", json=rpc("tools/call", name="oauthsvc_status"), headers=bearer(mock, oid))
    text = r.json()["result"]["content"][0]["text"]
    return text[text.index(GW):].split()[0]


def test_oauth_flow_and_colleague_link(gw, mock):
    link = oauth_link(gw, mock)
    mock.browser_user = "bob-oid"
    assert browse(gw, link).status_code == 403
    mock.browser_user = "alice-oid"
    r = browse(gw, oauth_link(gw, mock))
    assert r.status_code == 200 and "linked" in r.text
    r = gw.post("/mcp/oauthsvc", json=rpc("tools/call", name="get_ticket"), headers=bearer(mock))
    assert "ticket for vendor-alice-oid" in r.text
    mock.access_tokens.clear()
    r = gw.post("/mcp/oauthsvc", json=rpc("tools/list"), headers=bearer(mock))
    assert r.json()["result"]["tools"][0]["name"] == "get_ticket"


# ------------------------------------------------------------------ configuration in the repository
def test_repository_config_loads(monkeypatch, tmp_path):
    from pathlib import Path

    from mcpgw.config import load_config
    env = {"PUBLIC_BASE_URL": "https://gw.example", "ENTRA_TENANT_ID": "t", "ENTRA_CLIENT_ID": "c",
           "ENTRA_CLIENT_SECRET": "s", "TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode(),
           "SESSION_SECRET": "x", "ITGLUE_MCP_URL": "https://i", "DATTO_RMM_MCP_URL": "https://d",
           "SQLITE_PATH": str(tmp_path / "g.db")}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AUTOTASK_MCP_URL", raising=False)
    cfg = load_config(str(Path(__file__).parent.parent / "config" / "config.yaml"))
    assert set(cfg.services) == {"autotask", "itglue", "datto-rmm"}
    assert cfg.services["autotask"].upstream_url == "https://mcp19.autotask.net/mcp"
    assert all(s.auth_type == "credentials" for s in cfg.services.values())
    assert cfg.branding.full_name == "MCP Gateway" and cfg.branding.timezone == "Europe/Amsterdam"
    monkeypatch.setenv("BRAND_ORGANIZATION", "Fabrikam")
    monkeypatch.setenv("BRAND_ACCENT_COLOR", "#123456")
    cfg = load_config(str(Path(__file__).parent.parent / "config" / "config.yaml"))
    assert cfg.branding.full_name == "MCP Gateway Fabrikam" and cfg.branding.accent_color == "#123456"


# ------------------------------------------------------------------ whitelabel
def test_branding_in_portal_and_mcp(gw, mock):
    admin_login(gw, mock)
    html = gw.get("/admin").text
    assert "MCP Gateway Contoso" in html and "#0b6e4f" in html
    assert "name@contoso.example" in html and "Questions? Call the service desk." in html
    r = gw.post("/mcp/autotask", json=rpc("initialize"), headers=bearer(mock))
    assert r.json()["result"]["serverInfo"]["name"] == "Autotask (MCP Gateway Contoso)"


@pytest.mark.parametrize("branding, error", [
    ("accent_color: red", "hex color"),
    ("accent_color: '#123456;}body{x'", "hex color"),
    ("logo_url: javascript:alert(1)", "logo_url"),
    ("support_url: http://x", "support_url"),
    ("timezone: Mars/Olympus", "timezone"),
    ("colour: '#fff'", "unknown setting"),
])
def test_branding_is_validated(branding, error):
    from mcpgw.config import parse_config
    base = ("public_base_url: https://gw\nentra: {tenant_id: t, client_id: c, client_secret: s}\n"
            "storage: {sqlite_path: x, encryption_key: k}\nsession_secret: s\nbranding:\n  ")
    with pytest.raises(ValueError, match=error):
        parse_config(base + branding)


def test_config_inline_via_environment_variable(monkeypatch, tmp_path):
    from mcpgw.app import app_from_env
    key = Fernet.generate_key().decode()
    yaml_text = ("public_base_url: https://gw\nentra: {tenant_id: t, client_id: c, client_secret: s}\n"
                 f"storage: {{sqlite_path: '{(tmp_path / 'g.db').as_posix()}', encryption_key: '{key}'}}\n"
                 "session_secret: s\nbranding: {organization: Fabrikam}\n")
    monkeypatch.setenv("MCPGW_CONFIG_YAML", yaml_text)
    monkeypatch.setenv("MCPGW_CONFIG", "/does/not/exist.yaml")
    app = app_from_env()
    assert app.state.ctx.cfg.branding.organization == "Fabrikam"


# ------------------------------------------------------------------ security hardening
def test_security_headers(gw, mock):
    r = gw.get("/health")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert "content-security-policy" not in r.headers  # CSP only on HTML
    admin_login(gw, mock)
    r = gw.get("/admin")
    csp = r.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp and "script-src 'self'" in csp
    assert r.headers["cache-control"] == "no-store"
    assert "oninput=" not in r.text and "onsubmit=" not in r.text
    assert gw.get("/static/portal.js").headers["content-type"].startswith("text/javascript")


def test_confirm_dialog_text_is_escaped(gw, mock):
    csrf = admin_login(gw, mock)
    mock.graph_users["eve@contoso.example"] = "eve-oid"
    gw.post("/admin/users", data={"csrf": csrf, "upn": "eve@contoso.example"})
    gw.app.state.ctx.store.upsert_user("eve-oid", "eve@contoso.example", 'Eve "><script>x</script>')
    html = gw.get("/admin/users/eve-oid").text
    assert "<script>x</script>" not in html


def sign_in_once(gw, url):
    """Follow the sign-in redirects until the gateway sends the admin back into the portal."""
    ext = httpx.Client(trust_env=False)
    for _ in range(10):
        r = gw.get(url[len(GW):], follow_redirects=False) if url.startswith(GW) else ext.get(url, follow_redirects=False)
        loc = r.headers.get("location", "")
        if "/admin/callback" in url:
            return r
        url = GW + loc if loc.startswith("/") else loc
    raise AssertionError("sign-in did not complete")


def test_admin_session_expires_and_rechecks_role(gw, mock):
    sec = gw.app.state.ctx.cfg.security
    sec.admin_session_minutes = 0
    mock.browser_user, mock.browser_roles = "admin-oid", ["Gateway.Admin"]
    r = sign_in_once(gw, GW + "/admin/login")
    assert r.status_code == 302
    # the session has already expired: back to sign-in, without the account picker
    r = gw.get("/admin", follow_redirects=False)
    assert r.status_code == 302 and "renew=1" in r.headers["location"]
    r = gw.get(r.headers["location"], follow_redirects=False)
    assert "prompt=select_account" not in r.headers["location"]
    # role removed in Entra in the meantime: signing in again is refused
    sec.admin_session_minutes = 60
    mock.browser_roles = []
    assert browse(gw, GW + "/admin").status_code == 403


def test_expired_session_on_form_post_returns_to_user_page(gw, mock):
    sec = gw.app.state.ctx.cfg.security
    gw.app.state.ctx.store.upsert_user("carol-oid", "carol@contoso.example", "Carol")
    sec.admin_session_minutes = 0
    mock.browser_user, mock.browser_roles = "admin-oid", ["Gateway.Admin"]
    sign_in_once(gw, GW + "/admin/login")
    # the session has expired while filling in the form: posting it must not end in a GET to a POST-only URL
    r = gw.post("/admin/users/carol-oid/autotask", data={"csrf": "x", "username": "u"}, follow_redirects=False)
    assert r.status_code == 302
    loc = r.headers["location"]
    assert "next=%2Fadmin%2Fusers%2Fcarol-oid&" in loc and "lost=1" in loc
    sec.admin_session_minutes = 60
    r = sign_in_once(gw, GW + loc)
    assert r.status_code == 302 and r.headers["location"] == "/admin/users/carol-oid"
    page = gw.get("/admin/users/carol-oid")
    assert page.status_code == 200 and "your last change was not saved" in page.text


def test_rate_limit_on_failed_authentication(gw, mock):
    gw.app.state.ctx.cfg.security.auth_failures_per_minute = 3
    bad = {**H, "authorization": "Bearer nonsense"}
    codes = [gw.post("/mcp/autotask", json=rpc("initialize"), headers=bad).status_code for _ in range(4)]
    assert codes == [401, 401, 401, 429]
    # another client IP (last X-Forwarded-For entry) is not affected; spoofing the first entry does not help
    r = gw.post("/mcp/autotask", json=rpc("initialize"), headers={**bad, "x-forwarded-for": "testclient, 10.0.0.9"})
    assert r.status_code == 401
    r = gw.post("/mcp/autotask", json=rpc("initialize"), headers={**bad, "x-forwarded-for": "10.0.0.8, testclient"})
    assert r.status_code == 429 and "retry-after" in r.headers


def test_rate_limit_on_sign_in(gw, mock):
    gw.app.state.ctx.cfg.security.sign_ins_per_minute = 2
    codes = [gw.get("/admin/login", follow_redirects=False).status_code for _ in range(3)]
    assert codes == [302, 302, 429]


@pytest.mark.parametrize("security, error", [
    ("admin_session_minutes: 1", "between 5 and 720"),
    ("auth_failures_per_minute: -1", "negative"),
    ("sign_ins_per_minute: many", "whole numbers"),
    ("max_requests: 5", "unknown"),
])
def test_security_settings_are_validated(security, error):
    from mcpgw.config import parse_config
    base = ("public_base_url: https://gw\nentra: {tenant_id: t, client_id: c, client_secret: s}\n"
            "storage: {sqlite_path: x, encryption_key: k}\nsession_secret: s\nsecurity:\n  ")
    with pytest.raises(ValueError, match=error):
        parse_config(base + security)


# ------------------------------------------------------------------ report pages
def _create_report(gw, mock, oid="alice-oid", content=None, **extra):
    args = {"title": "Customer overview Contoso", "accent_word": "Contoso", "subtitle": "Autotask and Datto RMM",
            "content": content or '<table class="data"><tr><th>Status</th></tr>'
                                  '<tr><td><span class="status critical">Critical</span></td></tr></table>', **extra}
    r = gw.post("/mcp/report", json=rpc("tools/call", name="create_report", arguments=args), headers=bearer(mock, oid))
    assert r.status_code == 200, r.text
    return r.json()["result"]


def test_report_tool_is_listed(gw, mock):
    r = gw.post("/mcp/report", json=rpc("initialize"), headers=bearer(mock))
    assert r.json()["result"]["serverInfo"]["name"].startswith("Reports")
    tools = gw.post("/mcp/report", json=rpc("tools/list"), headers=bearer(mock)).json()["result"]["tools"]
    assert [t["name"] for t in tools] == ["create_report"]
    assert gw.post("/mcp/report", json=rpc("tools/list"), headers=H).status_code == 401


def test_report_page_only_for_owner(gw, mock):
    result = _create_report(gw, mock)
    assert result["isError"] is False
    url = re.search(r"http://testserver/report/[A-Za-z0-9_-]+", result["content"][0]["text"]).group(0)
    # not signed in: redirect to the report sign-in
    r = gw.get(url[len(GW):], follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/auth/report?next=%2Freport%2F")
    # the owner sees the branded page
    mock.browser_user = "alice-oid"
    page = browse(gw, url)
    assert page.status_code == 200
    assert '<span class="accent">Contoso</span>' in page.text and "status critical" in page.text
    assert "Save as PDF" in page.text and "frame-ancestors 'none'" in page.headers["content-security-policy"]
    # someone else gets no access, also after signing in
    gw.cookies.clear()
    mock.browser_user = "bob-oid"
    assert browse(gw, url).status_code == 403


def test_report_content_is_sanitized():
    from mcpgw.reports import sanitize, title_html
    dirty = ('<h2 onclick="x()">Kop</h2><script>alert(1)</script><img src=x onerror=y>'
             '<p style="color:red" class="small evil">tekst &lt;b&gt; <a href="javascript:x">link</a></p>'
             '<table class="bars"><tr><td class="bar"><div style="width:150%"></div></td>'
             '<td class="bar"><div style="width:40%; background:url(x)"></div></td></tr></table>'
             '<iframe src="https://evil"><p>verborgen</p></iframe><span class="status high">Hoog</span>')
    clean = sanitize(dirty)
    assert "<script" not in clean and "alert(1)" not in clean and "<img" not in clean and "<iframe" not in clean
    assert "onclick" not in clean and "javascript" not in clean and "<a" not in clean and "verborgen" not in clean
    assert '<p class="small">tekst &lt;b&gt; link</p>' in clean
    assert 'style="width:100%"' in clean and "url(" not in clean
    assert '<span class="status high">Hoog</span>' in clean
    assert title_html("A <b> & Co", "Co") == 'A &lt;b&gt; &amp; <span class="accent">Co</span>'


def test_report_expires_and_validates_input(gw, mock):
    ctx = gw.app.state.ctx
    ctx.store.put_report("old", "alice-oid", {"title": "t", "content": "<p>x</p>"}, ttl_seconds=-1)
    assert gw.get("/report/old", follow_redirects=False).status_code == 404
    assert _create_report(gw, mock, content=" ")["isError"] is True


@pytest.mark.parametrize("reports, error", [
    ("service: autotask", "already used"),
    ("ttl_hours: 0", "between 1 and 2160"),
    ("service: 'Rap port'", "a-z, 0-9"),
])
def test_report_settings_are_validated(reports, error):
    from mcpgw.config import parse_config
    base = ("public_base_url: https://gw\nentra: {tenant_id: t, client_id: c, client_secret: s}\n"
            "storage: {sqlite_path: x, encryption_key: k}\nsession_secret: s\n"
            "services: {autotask: {upstream_url: 'https://a', auth: {fields: [{name: u, label: U}], headers: {X: '{u}'}}}}\n"
            "reports:\n  ")
    with pytest.raises(ValueError, match=error):
        parse_config(base + reports)


def test_date_format_is_configurable_and_validated():
    from mcpgw.config import parse_config
    base = ("public_base_url: https://gw\nentra: {tenant_id: t, client_id: c, client_secret: s}\n"
            "storage: {sqlite_path: x, encryption_key: k}\nsession_secret: s\nbranding:\n  date_format: ")
    assert parse_config(base + "'%m/%d/%Y %I:%M %p'").branding.date_format == "%m/%d/%Y %I:%M %p"
    with pytest.raises(ValueError, match="date_format"):
        parse_config(base + "'%d <script>'")
