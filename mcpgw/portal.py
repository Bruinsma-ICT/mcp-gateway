"""Admin portal: link the right API user per service for each user."""
from __future__ import annotations

import json
import logging
import re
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

def _tz(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001
        return timezone.utc


def _fmt_ts(ts, tz=timezone.utc, fmt="%d-%m-%Y %H:%M") -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, tz).strftime(fmt)


_env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"),
                   autoescape=select_autoescape(["html"]))


def render(request: Request, name: str, status: int = 200, **kw) -> HTMLResponse:
    brand = request.app.state.ctx.cfg.branding
    tz = _tz(brand.timezone)
    kw["brand"] = brand
    kw["ts"] = lambda v: _fmt_ts(v, tz, brand.date_format)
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
        raise AuthError(f"Code exchange failed: {e}") from e
    return await ctx.validator.validate_id_token(id_token, nonce)


async def test_connection(ctx: "Ctx", svc, values: dict) -> tuple[bool, str]:
    """initialize + tools/list at the vendor with these API credentials."""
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
            "clientInfo": {"name": f"{ctx.cfg.branding.slug}-test", "version": "1"}}}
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
            return False, f"Connected to {info.get('name', '?')}, but tools/list fails: {err}"
        n = len(data.get("result", {}).get("tools", []))
        if h.get("mcp-session-id"):
            try:
                await ctx.http.delete(url, headers=h)
            except httpx.HTTPError:
                pass
        return True, f"Connected to {info.get('name', svc.display_name)}: {n} tools available."
    except (httpx.HTTPError, ValueError) as e:
        return False, f"No connection: {e}"


def routes(ctx: "Ctx") -> list[Route]:
    cfg, store = ctx.cfg, ctx.store

    def admin_of(request: Request):
        a = request.session.get("admin")
        return a if a and a.get("exp", 0) > time.time() else None

    def guard(handler):
        async def wrapped(request: Request):
            admin = admin_of(request)
            if not admin:
                renew = "admin" in request.session  # session expired: sign in again (Entra SSO, role re-checked)
                request.session.clear()
                if request.method == "GET":
                    params = {"next": request.url.path}
                else:
                    # A form was posted with an expired session. Its data is lost; after signing in, go back to
                    # the page the form was on (a GET to a POST-only URL would give "Method Not Allowed").
                    m = re.match(r"^/admin/users/[^/]+", request.url.path)
                    params = {"next": m.group(0) if m else "/admin", "lost": "1"}
                if renew:
                    params["renew"] = "1"
                return RedirectResponse(f"/admin/login?{urlencode(params)}", status_code=302)
            if request.method == "POST":
                form = await request.form()
                if not secrets.compare_digest(str(form.get("csrf", "")), request.session.get("csrf", "-")):
                    return render(request, "message.html", 400, title="Invalid request",
                                  text="The form has expired. Go back and try again.")
                request.state.form = form
            return await handler(request, admin)
        return wrapped

    def flash(request: Request, kind: str, text: str):
        request.session["flash"] = {"kind": kind, "text": text}

    # ------------------------------------------------ sign-in
    async def login(request: Request):
        if (blocked := ctx.sign_in_allowed(request)) is not None:
            return blocked
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        nxt = request.query_params.get("next", "/admin")
        request.session["login"] = {"state": state, "nonce": nonce,
                                    "next": nxt if nxt.startswith("/admin") else "/admin",
                                    "lost": request.query_params.get("lost") == "1"}
        params = {"client_id": cfg.entra.client_id, "response_type": "code", "response_mode": "query",
                  "redirect_uri": cfg.admin_redirect_uri(), "scope": "openid profile",
                  "state": state, "nonce": nonce}
        if request.query_params.get("renew") != "1":
            params["prompt"] = "select_account"
        return RedirectResponse(f"{cfg.entra.authorize_endpoint}?{urlencode(params)}", status_code=302)

    async def callback(request: Request):
        pending = request.session.pop("login", None)
        if not pending or not secrets.compare_digest(request.query_params.get("state", ""), pending["state"]):
            return render(request, "message.html", 400, title="Session expired",
                          text="Sign-in has expired. Please try again.", link="/admin/login")
        try:
            user = await entra_code_to_user(ctx, request, cfg.admin_redirect_uri(), pending["nonce"])
        except AuthError as e:
            log.warning("Admin sign-in failed: %s", e)
            return render(request, "message.html", 400, title="Sign-in failed",
                          text="Your Microsoft sign-in could not be verified.", link="/admin/login")
        if cfg.entra.admin_role not in user.roles:
            log.warning("No admin rights: %s", user.upn)
            store.audit(user.upn, "access-denied")
            return render(request, "message.html", 403, title="Access denied",
                          text=f"Your account does not have the app role '{cfg.entra.admin_role}'. "
                               "Ask an Entra administrator to assign this role to you.")
        request.session.clear()
        request.session["admin"] = {"oid": user.oid, "upn": user.upn, "name": user.name,
                                    "exp": time.time() + cfg.security.admin_session_minutes * 60}
        request.session["csrf"] = secrets.token_urlsafe(32)
        store.audit(user.upn, "signed-in")
        if pending.get("lost"):
            flash(request, "error", "Your session had expired, so your last change was not saved. Please enter it again.")
        return RedirectResponse(pending["next"], status_code=302)

    async def logout(request: Request):
        request.session.clear()
        return render(request, "message.html", title="Signed out", text="You have been signed out.",
                      link="/admin/login", admin=None)

    # ------------------------------------------------ overview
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
            flash(request, "error", "Enter a valid email address.")
            return RedirectResponse("/admin", status_code=303)
        try:
            found = await ctx.graph.find_user(upn)
        except (AuthError, httpx.HTTPError) as e:
            flash(request, "error", f"Lookup in Entra ID failed: {e}")
            return RedirectResponse("/admin", status_code=303)
        if not found:
            flash(request, "error", f"{upn} does not exist in Entra ID.")
            return RedirectResponse("/admin", status_code=303)
        store.upsert_user(found["oid"], found["upn"], found["name"])
        store.audit(admin["upn"], "user-added", found["upn"])
        return RedirectResponse(f"/admin/users/{found['oid']}", status_code=303)

    # ------------------------------------------------ user
    def load_user(oid: str):
        return store.get_user(oid)

    async def user_page(request: Request, admin):
        u = load_user(request.path_params["oid"])
        if not u:
            return render(request, "message.html", 404, title="Not found", text="Unknown user.", link="/admin")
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
            flash(request, "error", f"{svc.display_name}: fill in all fields.")
            return RedirectResponse(f"/admin/users/{oid}#{key}", status_code=303)
        try:
            upstream_request_parts(svc, values)
        except ValueError as e:
            flash(request, "error", str(e))
            return RedirectResponse(f"/admin/users/{oid}#{key}", status_code=303)
        store.put_cred(oid, key, values, admin["upn"])
        store.audit(admin["upn"], "credentials-saved", u["upn"], key, ", ".join(changed) or "no change")
        msg = f"{svc.display_name} saved for {u['name']}."
        if form.get("action") == "save_test":
            ok, detail = await test_connection(ctx, svc, values)
            store.audit(admin["upn"], "connection-tested", u["upn"], key, ("OK: " if ok else "ERROR: ") + detail[:200])
            request.session["test"] = {"service": key, "ok": ok, "text": detail}
        flash(request, "ok", msg)
        return RedirectResponse(f"/admin/users/{oid}#{key}", status_code=303)

    async def test(request: Request, admin):
        oid, key = request.path_params["oid"], request.path_params["service"]
        u, svc = load_user(oid), cfg.services.get(key)
        values = store.get_cred(oid, key) if u and svc else None
        if not values:
            flash(request, "error", "No API credentials saved yet.")
            return RedirectResponse(f"/admin/users/{oid}", status_code=303)
        ok, detail = await test_connection(ctx, svc, values)
        store.audit(admin["upn"], "connection-tested", u["upn"], key, ("OK: " if ok else "ERROR: ") + detail[:200])
        request.session["test"] = {"service": key, "ok": ok, "text": detail}
        return RedirectResponse(f"/admin/users/{oid}#{key}", status_code=303)

    async def unlink(request: Request, admin):
        oid, key = request.path_params["oid"], request.path_params["service"]
        u, svc = load_user(oid), cfg.services.get(key)
        if u and svc:
            store.delete_cred(oid, key)
            store.delete_token(oid, key)
            store.audit(admin["upn"], "unlinked", u["upn"], key)
            flash(request, "ok", f"{svc.display_name} unlinked for {u['name']}.")
        return RedirectResponse(f"/admin/users/{oid}", status_code=303)

    async def delete_user(request: Request, admin):
        u = load_user(request.path_params["oid"])
        if u:
            store.delete_user(u["oid"])
            store.audit(admin["upn"], "user-deleted", u["upn"])
            flash(request, "ok", f"{u['name']} and all linked API credentials have been deleted.")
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
