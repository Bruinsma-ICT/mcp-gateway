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
from mcpgw.config import Config, CredentialField, EntraConfig, ServiceConfig, UpstreamOAuthConfig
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
        session_secret="sessie-geheim", link_secret="s3cret",
        services={
            "autotask": ServiceConfig(
                "autotask", "Autotask", f"{mock.base}/hvendor/mcp", "credentials",
                fields=[CredentialField("username", "API-gebruikersnaam"),
                        CredentialField("secret", "Secret", secret=True),
                        CredentialField("tenant", "Tenant")],
                headers={"X-Api-User": "{username}", "X-Api-Secret": "{secret}"},
                query={"tenant": "{tenant}"}),
            "oauthsvc": ServiceConfig("oauthsvc", "OAuth-dienst", f"{mock.base}/vendor/mcp", "oauth",
                                      oauth=UpstreamOAuthConfig()),
        },
    )
    app = create_app(cfg, http_client=httpx.AsyncClient(trust_env=False, timeout=10))
    with TestClient(app, base_url=GW) as c:
        yield c


def bearer(mock, oid="alice-oid", **kw):
    kw.setdefault("preferred_username", f"{oid}@bruinsmakantoor.nl")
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
    raise AssertionError("te veel redirects")


def csrf_of(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def admin_login(gw, mock, oid="admin-oid"):
    mock.browser_user, mock.browser_roles = oid, ["Gateway.Admin"]
    r = browse(gw, GW + "/admin")
    mock.browser_user, mock.browser_roles = "alice-oid", []
    assert r.status_code == 200, r.text
    return csrf_of(r.text)


# ------------------------------------------------------------------ algemeen
def test_render_templates():
    v = {"u": "api@x.nl", "s": "geheim"}
    assert render("{u}", v) == "api@x.nl"
    assert render("Basic {basic:u:s}", v) == "Basic YXBpQHgubmw6Z2VoZWlt"
    assert render("{b64:s}", v) == "Z2VoZWlt"


def test_geen_of_ongeldig_token(gw, mock):
    r = gw.post("/mcp/autotask", json=rpc("initialize"), headers=H)
    assert r.status_code == 401 and "resource_metadata" in r.headers["www-authenticate"]
    assert gw.post("/mcp/autotask", json=rpc("initialize"), headers=bearer(mock, scp="x")).status_code == 401
    bad = {**H, "authorization": "Bearer " + make_entra_token(mock.base, "x", "api://andere-app")}
    assert gw.post("/mcp/autotask", json=rpc("initialize"), headers=bad).status_code == 401


# ------------------------------------------------------------------ API-gegevens via portaal
def test_portaal_vereist_login_en_rol(gw, mock):
    r = gw.get("/admin", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/admin/login")
    mock.browser_user, mock.browser_roles = "bob-oid", []
    r = browse(gw, GW + "/admin")
    assert r.status_code == 403 and "Gateway.Admin" in r.text
    assert gw.get("/admin", follow_redirects=False).status_code == 302


def test_niet_gekoppelde_medewerker_ziet_uitleg(gw, mock):
    r = gw.post("/mcp/autotask", json=rpc("tools/list"), headers=bearer(mock))
    assert [t["name"] for t in r.json()["result"]["tools"]] == ["autotask_status"]
    r = gw.post("/mcp/autotask", json=rpc("tools/call", name="autotask_status"), headers=bearer(mock))
    assert "/admin" in r.json()["result"]["content"][0]["text"]


def test_volledige_beheerflow(gw, mock):
    # alice gebruikt Copilot -> verschijnt automatisch in het portaal
    gw.post("/mcp/autotask", json=rpc("initialize"), headers=bearer(mock))
    csrf = admin_login(gw, mock)
    assert "alice-oid@bruinsmakantoor.nl" in gw.get("/admin").text

    # nieuwe medewerker toevoegen via Graph
    mock.graph_users["carol@bruinsmakantoor.nl"] = "carol-oid"
    r = gw.post("/admin/users", data={"csrf": csrf, "upn": "carol@bruinsmakantoor.nl"}, follow_redirects=False)
    assert r.headers["location"] == "/admin/users/carol-oid"
    r = gw.post("/admin/users", data={"csrf": csrf, "upn": "onbekend@bruinsmakantoor.nl"})
    assert "bestaat niet" in r.text

    # API-gegevens koppelen + testen
    mock.api_users[("api-alice", "geheim-1")] = "Alice (API)"
    r = gw.post("/admin/users/alice-oid/autotask", follow_redirects=True, data={
        "csrf": csrf, "action": "save_test", "username": "api-alice", "secret": "geheim-1", "tenant": "t1"})
    assert "opgeslagen" in r.text and "2 tools beschikbaar" in r.text
    assert "geheim-1" not in r.text           # secret wordt nooit teruggetoond
    assert 'value="api-alice"' in r.text

    # Copilot-verzoeken worden doorgestuurd met alice' API-gegevens
    r = gw.post("/mcp/autotask", json=rpc("initialize"), headers=bearer(mock))
    assert r.headers["mcp-session-id"] == "hv-1"
    r = gw.post("/mcp/autotask", json=rpc("tools/call", name="search_tickets"), headers=bearer(mock))
    assert "resultaat voor Alice (API)" in r.text
    assert mock.calls[-1] == ("Alice (API)", "tools/call", "t1")

    # secret leeg laten = ongewijzigd; gebruikersnaam wijzigen werkt
    mock.api_users[("api-alice-2", "geheim-1")] = "Alice 2"
    gw.post("/admin/users/alice-oid/autotask", data={
        "csrf": csrf, "action": "save", "username": "api-alice-2", "secret": "", "tenant": "t1"})
    r = gw.post("/mcp/autotask", json=rpc("tools/call", name="x"), headers=bearer(mock))
    assert "resultaat voor Alice 2" in r.text

    # bob blijft niet gekoppeld
    r = gw.post("/mcp/autotask", json=rpc("tools/list"), headers=bearer(mock, "bob-oid"))
    assert r.json()["result"]["tools"][0]["name"] == "autotask_status"

    # leverancier weigert gegevens -> uitleg i.p.v. 401 (anders vraagt Copilot opnieuw om in te loggen)
    mock.api_users.clear()
    r = gw.post("/mcp/autotask", json=rpc("tools/call", name="autotask_status"), headers=bearer(mock))
    assert r.status_code == 200 and "weigert" in r.json()["result"]["content"][0]["text"]

    # ontkoppelen + auditlog
    gw.post("/admin/users/alice-oid/autotask/unlink", data={"csrf": csrf})
    r = gw.post("/mcp/autotask", json=rpc("tools/list"), headers=bearer(mock))
    assert r.json()["result"]["tools"][0]["name"] == "autotask_status"
    audit = gw.get("/admin/audit").text
    for actie in ("ingelogd", "medewerker-toegevoegd", "api-gegevens-opgeslagen", "verbinding-getest", "ontkoppeld"):
        assert actie in audit
    assert "geheim-1" not in audit

    # medewerker verwijderen
    gw.post("/admin/users/carol-oid/delete", data={"csrf": csrf})
    assert "carol@" not in gw.get("/admin").text


def test_csrf_verplicht(gw, mock):
    admin_login(gw, mock)
    gw.post("/mcp/autotask", json=rpc("initialize"), headers=bearer(mock))
    r = gw.post("/admin/users/alice-oid/autotask", data={"csrf": "fout", "username": "a", "secret": "b", "tenant": "c"})
    assert r.status_code == 400
    assert gw.app.state.ctx.store.get_cred("alice-oid", "autotask") is None


def test_onvolledige_gegevens_geweigerd(gw, mock):
    csrf = admin_login(gw, mock)
    gw.post("/mcp/autotask", json=rpc("initialize"), headers=bearer(mock))
    r = gw.post("/admin/users/alice-oid/autotask", data={"csrf": csrf, "action": "save", "username": "a", "secret": ""})
    assert "vul alle velden in" in r.text


def test_secrets_versleuteld_opgeslagen(gw, mock, tmp_path):
    gw.app.state.ctx.store.put_cred("x", "autotask", {"secret": "supergeheim"}, "test")
    assert b"supergeheim" not in (tmp_path / "t.db").read_bytes()


# ------------------------------------------------------------------ OAuth-modus (blijft ondersteund)
def oauth_link(gw, mock, oid="alice-oid"):
    r = gw.post("/mcp/oauthsvc", json=rpc("tools/call", name="oauthsvc_status"), headers=bearer(mock, oid))
    text = r.json()["result"]["content"][0]["text"]
    return text[text.index(GW):].split()[0]


def test_oauth_flow_en_link_van_collega(gw, mock):
    link = oauth_link(gw, mock)
    mock.browser_user = "bob-oid"
    assert browse(gw, link).status_code == 403
    mock.browser_user = "alice-oid"
    r = browse(gw, oauth_link(gw, mock))
    assert r.status_code == 200 and "gekoppeld" in r.text
    r = gw.post("/mcp/oauthsvc", json=rpc("tools/call", name="get_ticket"), headers=bearer(mock))
    assert "ticket voor vendor-alice-oid" in r.text
    mock.access_tokens.clear()
    r = gw.post("/mcp/oauthsvc", json=rpc("tools/list"), headers=bearer(mock))
    assert r.json()["result"]["tools"][0]["name"] == "get_ticket"


# ------------------------------------------------------------------ configuratie in de repository
def test_repository_config_laadt(monkeypatch, tmp_path):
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
