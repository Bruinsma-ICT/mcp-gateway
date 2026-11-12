"""Beheerportaal: per medewerker de juiste API-gebruiker per service koppelen."""
from __future__ import annotations

import json
import logging
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import httpx
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse
from starlette.routing import Route

from .credentials import is_complete, upstream_request_parts
from .entra import AuthError, User

if TYPE_CHECKING:
    from .app import Ctx

log = logging.getLogger("mcpgw.portal")

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Europe/Amsterdam")
except Exception:  # noqa: BLE001
    _TZ = timezone.utc


def _fmt_ts(ts) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, _TZ).strftime("%d-%m-%Y %H:%M")


_env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"),
                   autoescape=select_autoescape(["html"]))
_env.filters["ts"] = _fmt_ts


def render(request: Request, name: str, status: int = 200, **kw) -> HTMLResponse:
    kw.setdefault("admin", request.session.get("admin"))
    kw.setdefault("csrf", request.session.get("csrf", ""))
    kw["flash"] = request.session.pop("flash", None)
    return HTMLResponse(_env.get_template(name).render(**kw), status_code=status)


async def entra_code_to_user(ctx: "Ctx", request: Request, redirect_uri: str, nonce: str) -> User:
    if "error" in request.query_params:
        raise AuthError(request.query_params.get("error_description") or request.query_params["error"])
    cfg = ctx.cfg.entra
    try:
        r = await ctx.http.post(cfg.token_endpoint, data={
            "grant_type": "authorization_code", "code": request.query_params.get("code", ""),
            "redirect_uri": redirect_uri, "client_id": cfg.client_id,
            "client_secret": cfg.client_secret, "scope": "openid profile",
        })
        r.raise_for_status()
        id_token = r.json()["id_token"]
    except (httpx.HTTPError, KeyError, ValueError) as e:
        raise AuthError(f"Code inwisselen mislukt: {e}") from e
    return await ctx.validator.validate_id_token(id_token, nonce)


async def test_connection(ctx: "Ctx", svc, values: dict) -> tuple[bool, str]:
    """initialize + tools/list bij de leverancier met deze API-gegevens."""
    url, extra = upstream_request_parts(svc, values)
    base = {"content-type": "application/json", "accept": "application/json, text/event-stream",
            "mcp-protocol-version": "2025-06-18", **extra}

    def parse(r: httpx.Response) -> dict:
        if r.headers.get("content-type", "").startswith("text/event-stream"):
            for line in r.text.splitlines():
                if line.startswith("data:"):
                    return json.loads(line[5:].strip())
            return {}
        return r.json()

    try:
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "bruinsma-gateway-test", "version": "1"}}}
        r = await ctx.http.post(url, json=init, headers=base)
        if r.status_code != 200:
            return False, f"HTTP {r.status_code}: {r.text[:300]}"
        info = parse(r).get("result", {}).get("serverInfo", {})
        h = dict(base)
        if r.headers.get("mcp-session-id"):
            h["mcp-session-id"] = r.headers["mcp-session-id"]
        await ctx.http.post(url, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=h)
        r2 = await ctx.http.post(url, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=h)
        data = parse(r2) if r2.status_code == 200 else {}
        if "error" in data or r2.status_code != 200:
            err = data.get("error", {}).get("message") or f"HTTP {r2.status_code}: {r2.text[:200]}"
            return False, f"Verbonden met {info.get('name', '?')}, maar tools/list faalt: {err}"
        n = len(data.get("result", {}).get("tools", []))
        if h.get("mcp-session-id"):
            try:
                await ctx.http.delete(url, headers=h)
            except httpx.HTTPError:
                pass
        return True, f"Verbonden met {info.get('name', svc.display_name)}: {n} tools beschikbaar."
    except (httpx.HTTPError, ValueError) as e:
        return False, f"Geen verbinding: {e}"


def routes(ctx: "Ctx") -> list[Route]:
    cfg, store = ctx.cfg, ctx.store

    def admin_of(request: Request):
        a = request.session.get("admin")
        return a if a and a.get("exp", 0) > time.time() else None

    def guard(handler):
        async def wrapped(request: Request):
            admin = admin_of(request)
            if not admin:
                request.session.clear()
                return RedirectResponse(f"/admin/login?{urlencode({'next': request.url.path})}", status_code=302)
            if request.method == "POST":
                form = await request.form()
                if not secrets.compare_digest(str(form.get("csrf", "")), request.session.get("csrf", "-")):
                    return render(request, "message.html", 400, title="Ongeldig verzoek",
                                  text="Het formulier is verlopen. Ga terug en probeer het opnieuw.")
                request.state.form = form
            return await handler(request, admin)
        return wrapped

    def flash(request: Request, kind: str, text: str):
        request.session["flash"] = {"kind": kind, "text": text}

    # ------------------------------------------------ inloggen
    async def login(request: Request):
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        nxt = request.query_params.get("next", "/admin")
        request.session["login"] = {"state": state, "nonce": nonce,
                                    "next": nxt if nxt.startswith("/admin") else "/admin"}
        params = {"client_id": cfg.entra.client_id, "response_type": "code", "response_mode": "query",
                  "redirect_uri": cfg.admin_redirect_uri(), "scope": "openid profile",
                  "state": state, "nonce": nonce, "prompt": "select_account"}
        return RedirectResponse(f"{cfg.entra.authorize_endpoint}?{urlencode(params)}", status_code=302)

    async def callback(request: Request):
        pending = request.session.pop("login", None)
        if not pending or not secrets.compare_digest(request.query_params.get("state", ""), pending["state"]):
            return render(request, "message.html", 400, title="Sessie verlopen",
                          text="Inloggen is verlopen. Probeer het opnieuw.", link="/admin/login")
        try:
            user = await entra_code_to_user(ctx, request, cfg.admin_redirect_uri(), pending["nonce"])
        except AuthError as e:
            log.warning("Beheerlogin mislukt: %s", e)
            return render(request, "message.html", 400, title="Inloggen mislukt",
                          text="Je Microsoft-login kon niet worden gecontroleerd.", link="/admin/login")
        if cfg.entra.admin_role not in user.roles:
            log.warning("Geen beheerrechten: %s", user.upn)
            store.audit(user.upn, "toegang-geweigerd")
            return render(request, "message.html", 403, title="Geen toegang",
                          text=f"Je account heeft de app-rol '{cfg.entra.admin_role}' niet. "
                               "Vraag een Entra-beheerder om je deze rol te geven.")
        request.session.clear()
        request.session["admin"] = {"oid": user.oid, "upn": user.upn, "name": user.name,
                                    "exp": time.time() + 8 * 3600}
        request.session["csrf"] = secrets.token_urlsafe(32)
        store.audit(user.upn, "ingelogd")
        return RedirectResponse(pending["next"], status_code=302)

    async def logout(request: Request):
        request.session.clear()
        return render(request, "message.html", title="Uitgelogd", text="Je bent uitgelogd.",
                      link="/admin/login", admin=None)

    # ------------------------------------------------ overzicht
    async def overview(request: Request, admin):
        users = store.list_users()
        creds, tokens = store.cred_status(), store.token_status()
        rows = []
        for u in users:
            status = {}
            for key, svc in cfg.services.items():
                if svc.auth_type == "oauth":
                    status[key] = "oauth" if (u["oid"], key) in tokens else None
                else:
                    status[key] = "ok" if (u["oid"], key) in creds else None
            rows.append({**u, "status": status})
        return render(request, "overview.html", rows=rows, services=cfg.services)

    async def add_user(request: Request, admin):
        upn = str(request.state.form.get("upn", "")).strip()
        if "@" not in upn:
            flash(request, "error", "Vul een geldig e-mailadres in.")
            return RedirectResponse("/admin", status_code=303)
        try:
            found = await ctx.graph.find_user(upn)
        except (AuthError, httpx.HTTPError) as e:
            flash(request, "error", f"Opzoeken in Entra ID mislukt: {e}")
            return RedirectResponse("/admin", status_code=303)
        if not found:
            flash(request, "error", f"{upn} bestaat niet in Entra ID.")
            return RedirectResponse("/admin", status_code=303)
        store.upsert_user(found["oid"], found["upn"], found["name"])
        store.audit(admin["upn"], "medewerker-toegevoegd", found["upn"])
        return RedirectResponse(f"/admin/users/{found['oid']}", status_code=303)

    # ------------------------------------------------ medewerker
    def load_user(oid: str):
        return store.get_user(oid)

    async def user_page(request: Request, admin):
        u = load_user(request.path_params["oid"])
        if not u:
            return render(request, "message.html", 404, title="Niet gevonden", text="Onbekende medewerker.", link="/admin")
        cards = []
        creds = store.cred_status()
        for key, svc in cfg.services.items():
            if svc.auth_type == "oauth":
                cards.append({"svc": svc, "oauth": True, "linked": store.get_token(u["oid"], key) is not None})
                continue
            values = store.get_cred(u["oid"], key) or {}
            meta = creds.get((u["oid"], key))
            fields = [{"f": f, "value": "" if f.secret else values.get(f.name, ""),
                       "is_set": bool(values.get(f.name))} for f in svc.fields]
            cards.append({"svc": svc, "oauth": False, "linked": bool(values), "fields": fields,
                          "updated": meta[0] if meta else None, "updated_by": meta[1] if meta else None})
        return render(request, "user.html", u=u, cards=cards,
                      test=request.session.pop("test", None))

    async def save(request: Request, admin):
        oid, key = request.path_params["oid"], request.path_params["service"]
        u, svc = load_user(oid), cfg.services.get(key)
        if not u or not svc or svc.auth_type != "credentials":
            return RedirectResponse("/admin", status_code=303)
        form = request.state.form
        old = store.get_cred(oid, key) or {}
        values, changed = {}, []
        for f in svc.fields:
            v = str(form.get(f.name, "")).strip()
            if f.secret and not v:
                v = old.get(f.name, "")
            if v != old.get(f.name, ""):
                changed.append(f.name)
            values[f.name] = v
        if not is_complete(svc, values):
            flash(request, "error", f"{svc.display_name}: vul alle velden in.")
            return RedirectResponse(f"/admin/users/{oid}#{key}", status_code=303)
        try:
            upstream_request_parts(svc, values)
        except ValueError as e:
            flash(request, "error", str(e))
            return RedirectResponse(f"/admin/users/{oid}#{key}", status_code=303)
        store.put_cred(oid, key, values, admin["upn"])
        store.audit(admin["upn"], "api-gegevens-opgeslagen", u["upn"], key, ", ".join(changed) or "geen wijziging")
        msg = f"{svc.display_name} opgeslagen voor {u['name']}."
        if form.get("action") == "save_test":
            ok, detail = await test_connection(ctx, svc, values)
            store.audit(admin["upn"], "verbinding-getest", u["upn"], key, ("OK: " if ok else "FOUT: ") + detail[:200])
            request.session["test"] = {"service": key, "ok": ok, "text": detail}
        flash(request, "ok", msg)
        return RedirectResponse(f"/admin/users/{oid}#{key}", status_code=303)

    async def test(request: Request, admin):
        oid, key = request.path_params["oid"], request.path_params["service"]
        u, svc = load_user(oid), cfg.services.get(key)
        values = store.get_cred(oid, key) if u and svc else None
        if not values:
            flash(request, "error", "Nog geen API-gegevens opgeslagen.")
            return RedirectResponse(f"/admin/users/{oid}", status_code=303)
        ok, detail = await test_connection(ctx, svc, values)
        store.audit(admin["upn"], "verbinding-getest", u["upn"], key, ("OK: " if ok else "FOUT: ") + detail[:200])
        request.session["test"] = {"service": key, "ok": ok, "text": detail}
        return RedirectResponse(f"/admin/users/{oid}#{key}", status_code=303)

    async def unlink(request: Request, admin):
        oid, key = request.path_params["oid"], request.path_params["service"]
        u, svc = load_user(oid), cfg.services.get(key)
        if u and svc:
            store.delete_cred(oid, key)
            store.delete_token(oid, key)
            store.audit(admin["upn"], "ontkoppeld", u["upn"], key)
            flash(request, "ok", f"{svc.display_name} ontkoppeld voor {u['name']}.")
        return RedirectResponse(f"/admin/users/{oid}", status_code=303)

    async def delete_user(request: Request, admin):
        u = load_user(request.path_params["oid"])
        if u:
            store.delete_user(u["oid"])
            store.audit(admin["upn"], "medewerker-verwijderd", u["upn"])
            flash(request, "ok", f"{u['name']} en alle gekoppelde API-gegevens zijn verwijderd.")
        return RedirectResponse("/admin", status_code=303)

    async def audit(request: Request, admin):
        return render(request, "audit.html", items=store.list_audit(300))

    return [
        Route("/admin/login", login),
        Route("/admin/callback", callback),
        Route("/admin/logout", logout),
        Route("/admin", guard(overview)),
        Route("/admin/users", guard(add_user), methods=["POST"]),
        Route("/admin/users/{oid}", guard(user_page)),
        Route("/admin/users/{oid}/delete", guard(delete_user), methods=["POST"]),
        Route("/admin/users/{oid}/{service}", guard(save), methods=["POST"]),
        Route("/admin/users/{oid}/{service}/test", guard(test), methods=["POST"]),
        Route("/admin/users/{oid}/{service}/unlink", guard(unlink), methods=["POST"]),
        Route("/admin/audit", guard(audit)),
    ]
