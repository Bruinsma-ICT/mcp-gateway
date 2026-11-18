"""Report pages.

Copilot calls the MCP tool ``create_report`` with a title and the report body as a small, fixed HTML
vocabulary. The gateway rebuilds that HTML from an allowlist (nothing else survives), stores it
encrypted for the calling user, and returns a link. Opening the link requires a Microsoft sign-in
as that same user; the page shows the report in the organization's branding and can be saved as PDF.
"""
from __future__ import annotations

import html
import json
import logging
import re
import secrets
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

if TYPE_CHECKING:
    from .app import Ctx
    from .entra import User

log = logging.getLogger("mcpgw.reports")

TOOL_NAME = "create_report"
MAX_CONTENT_CHARS = 400_000

# ----------------------------------------------------------------------------- sanitizer
ALLOWED_TAGS = {"h2", "h3", "p", "ul", "ol", "li", "strong", "em", "b", "i", "br", "small",
                "table", "thead", "tbody", "tr", "th", "td", "span", "div"}
VOID_TAGS = {"br"}
DROP_WITH_CONTENT = {"script", "style", "iframe", "object", "embed", "template", "svg", "math",
                     "noscript", "textarea", "select", "button", "form", "head", "title"}
ALLOWED_CLASSES = {
    "table": {"metrics", "data", "bars"},
    "td": {"alert", "name", "bar", "amount"},
    "th": set(),
    "span": {"value", "label", "status", "critical", "high", "normal", "low", "unknown"},
    "div": {"highlight"},
    "p": {"small"},
}
_WIDTH = re.compile(r"^\s*width\s*:\s*(\d{1,3}(?:\.\d+)?)\s*%\s*;?\s*$", re.I)


class _Sanitizer(HTMLParser):
    """Rebuilds HTML from scratch: only allowlisted tags, classes and a width on bar <div>s survive."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.stack: list[str] = []
        self.skip = 0  # depth inside a dropped element

    def handle_starttag(self, tag, attrs):
        if self.skip or tag in DROP_WITH_CONTENT:
            if tag not in VOID_TAGS:
                self.skip += 1
            return
        if tag not in ALLOWED_TAGS:
            return
        parts = []
        for name, value in attrs:
            value = value or ""
            if name == "class":
                keep = [c for c in value.split() if c in ALLOWED_CLASSES.get(tag, set())]
                if keep:
                    parts.append(f' class="{" ".join(dict.fromkeys(keep))}"')
            elif name == "style" and tag == "div":
                m = _WIDTH.match(value)
                if m:
                    parts.append(f' style="width:{min(float(m.group(1)), 100):g}%"')
            elif name == "colspan" and tag in ("td", "th") and value.isdigit() and 1 <= int(value) <= 20:
                parts.append(f' colspan="{int(value)}"')
        self.out.append(f"<{tag}{''.join(parts)}>")
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag in VOID_TAGS:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.skip:
            if tag in DROP_WITH_CONTENT or tag not in VOID_TAGS:
                self.skip -= 1
            return
        if tag in self.stack:
            while self.stack:
                t = self.stack.pop()
                self.out.append(f"</{t}>")
                if t == tag:
                    break

    def handle_data(self, data):
        if not self.skip:
            self.out.append(html.escape(data, quote=False))

    def result(self) -> str:
        self.close()
        while self.stack:
            self.out.append(f"</{self.stack.pop()}>")
        return "".join(self.out)


def sanitize(content: str) -> str:
    s = _Sanitizer()
    s.feed(content)
    return s.result()


def title_html(title: str, accent_word: str) -> str:
    t = html.escape(title)
    a = html.escape(accent_word.strip())
    if a and a in t:
        t = t.replace(a, f'<span class="accent">{a}</span>', 1)
    return t


# ----------------------------------------------------------------------------- MCP tool
TOOL_DESCRIPTION = (
    "Creates a branded report page from a report you composed and returns a link that only the current "
    "user can open (and save as PDF). Call it after gathering the data. Write the content as HTML using ONLY: "
    "<h2>, <h3>, <p>, <p class=\"small\">, <ul>/<ol>/<li>, <strong>, <em>, <br>; "
    "key figures: <table class=\"metrics\"><tr><td><span class=\"value\">12</span>"
    "<span class=\"label\">open tickets</span></td>…</tr></table> "
    "(up to four cells; add class=\"alert\" to the cell that needs attention); "
    "tables: <table class=\"data\"><tr><th>Status</th>…</tr>"
    "<tr><td><span class=\"status critical\">Critical</span></td>…</tr></table> "
    "with status classes critical, high, normal, low, unknown; "
    "bar chart: <table class=\"bars\"><tr><td class=\"name\">Online</td>"
    "<td class=\"bar\"><div style=\"width:84%\"></div></td><td class=\"amount\">42</td></tr></table> "
    "(width = share of the largest value); highlighted block: <div class=\"highlight\"><p>…</p></div>. "
    "Anything else (other tags, attributes, styles, scripts, images, links) is removed."
)

TOOL = {
    "name": TOOL_NAME,
    "description": TOOL_DESCRIPTION,
    "inputSchema": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Plain-text title, e.g. 'Customer overview Contoso'."},
            "accent_word": {"type": "string",
                            "description": "One word from the title to highlight, usually the customer name. Optional."},
            "subtitle": {"type": "string", "description": "Short line under the title: sources or period. Optional."},
            "content": {"type": "string",
                        "description": "The report body as HTML, using only the elements listed in the tool description."},
        },
        "required": ["title", "content"],
    },
}


def _fmt(ts: float, tz, fmt: str = "%d-%m-%Y %H:%M") -> str:
    return datetime.fromtimestamp(ts, tz).strftime(fmt)


def _tz(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001
        return timezone.utc


def create_report(ctx: "Ctx", user: "User", args: dict) -> tuple[bool, str]:
    cfg = ctx.cfg
    title = str(args.get("title") or "").strip()[:200]
    content = str(args.get("content") or "")
    if not title or not content.strip():
        return False, "Both 'title' and 'content' are required."
    if len(content) > MAX_CONTENT_CHARS:
        return False, f"The content is too large ({len(content)} characters, at most {MAX_CONTENT_CHARS})."
    report_id = secrets.token_urlsafe(18)
    data = {
        "title": title,
        "accent_word": str(args.get("accent_word") or "").strip()[:80],
        "subtitle": str(args.get("subtitle") or "").strip()[:300],
        "content": sanitize(content),
    }
    expires = ctx.store.put_report(report_id, user.oid, data, cfg.reports.ttl_hours * 3600)
    url = f"{cfg.public_base_url}/{cfg.reports.service}/{report_id}"
    log.info("%s created report %s", user.upn, report_id)
    until = _fmt(expires, _tz(cfg.branding.timezone), cfg.branding.date_format)
    return True, (f"Report ready: {url}\nOnly {user.upn or 'this user'} can open it (Microsoft sign-in). "
                  f"Available until {until}. Give the user this link.")


def mcp_response(ctx: "Ctx", request: Request, user: "User", body: bytes) -> Response:
    if request.method == "DELETE":
        return Response(status_code=200)
    if request.method != "POST":
        return Response(status_code=405)
    try:
        msg = json.loads(body or b"null")
    except ValueError:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                            status_code=400)
    batch = isinstance(msg, list)
    out, session_id = [], None
    for m in (msg if batch else [msg]):
        if not isinstance(m, dict) or "id" not in m or "method" not in m:
            continue  # notifications need no answer
        method, rid, params = m["method"], m["id"], m.get("params") or {}
        if method == "initialize":
            session_id = secrets.token_hex(16)
            result = {"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": f"Reports ({ctx.cfg.branding.full_name})", "version": "1"},
                      "instructions": f"Use {TOOL_NAME} to turn a finished report into a branded page with a link."}
        elif method == "tools/list":
            result = {"tools": [TOOL]}
        elif method == "tools/call":
            if params.get("name") != TOOL_NAME:
                out.append({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "Unknown tool"}})
                continue
            ok, text = create_report(ctx, user, params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}], "isError": not ok}
        elif method == "ping":
            result = {}
        elif method in ("resources/list", "prompts/list"):
            result = {method.split("/")[0]: []}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        else:
            out.append({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}})
            continue
        out.append({"jsonrpc": "2.0", "id": rid, "result": result})
    if not out:
        return Response(status_code=202)
    return JSONResponse(out if batch else out[0], headers={"mcp-session-id": session_id} if session_id else {})


# ----------------------------------------------------------------------------- report page
def viewer_of(request: Request) -> Optional[dict]:
    v = request.session.get("viewer")
    return v if v and v.get("exp", 0) > time.time() else None


def start_sign_in(ctx: "Ctx", request: Request) -> Response:
    """Sign in to view a report. Reuses the registered redirect URI /auth/entra/callback."""
    cfg = ctx.cfg
    nxt = request.query_params.get("next", "")
    if not re.fullmatch(rf"/{re.escape(cfg.reports.service)}/[A-Za-z0-9_-]+", nxt):
        nxt = "/"
    st, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    ctx.store.put_pending(f"e:{st}", {"kind": "report", "nonce": nonce, "next": nxt}, ttl=600)
    params = {"client_id": cfg.entra.client_id, "response_type": "code", "response_mode": "query",
              "redirect_uri": cfg.entra_redirect_uri(), "scope": "openid profile", "state": st, "nonce": nonce}
    return RedirectResponse(f"{cfg.entra.authorize_endpoint}?{urlencode(params)}", status_code=302)


def finish_sign_in(ctx: "Ctx", request: Request, user: "User", pending: dict) -> Response:
    request.session["viewer"] = {"oid": user.oid, "exp": time.time() + ctx.cfg.security.admin_session_minutes * 60}
    return RedirectResponse(pending.get("next") or "/", status_code=302)


def render_page(ctx: "Ctx", report: dict) -> str:
    from .portal import _env  # shared Jinja environment (autoescaping on)
    cfg, brand = ctx.cfg, ctx.cfg.branding
    tz = _tz(brand.timezone)
    created = _fmt(report["created"], tz, brand.date_format)
    footer = cfg.reports.footer.replace("{product}", brand.full_name).replace("{date}", created)
    return _env.get_template("report.html").render(
        brand=brand, reports=cfg.reports, title=report["title"],
        title_html=title_html(report["title"], report.get("accent_word", "")),
        subtitle=report.get("subtitle", ""), created=created, expires=_fmt(report["expires"], tz, brand.date_format),
        content=report["content"], footer=footer)
