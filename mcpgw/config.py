"""Load configuration from YAML, with ${ENV_VAR} substitution."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Optional

import yaml

_ENV = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")
_PLACEHOLDER = re.compile(r"\{([a-z0-9_]+(?::[a-z0-9_]+)*)\}")


def _subst(value):
    if isinstance(value, str):
        def repl(m):
            name, default = m.group(1), m.group(2)
            v = os.environ.get(name, default)
            if v is None:
                raise ValueError(f"Environment variable {name} is missing")
            return v
        return _ENV.sub(repl, value)
    if isinstance(value, dict):
        return {k: _subst(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_subst(v) for v in value]
    return value


@dataclass
class EntraConfig:
    tenant_id: str
    client_id: str                      # app registration of the gateway
    client_secret: str
    audiences: list[str]                # accepted 'aud' in tokens from Copilot
    required_scope: Optional[str] = None
    user_role: Optional[str] = None     # optional: only users with this app role
    admin_role: str = "Gateway.Admin"   # app role for the admin portal
    authority: str = "https://login.microsoftonline.com"
    graph_base: str = "https://graph.microsoft.com"

    @property
    def issuer(self) -> str:
        return f"{self.authority}/{self.tenant_id}/v2.0"

    @property
    def valid_issuers(self) -> list[str]:
        return [self.issuer, f"https://sts.windows.net/{self.tenant_id}/"]

    @property
    def jwks_uri(self) -> str:
        return f"{self.authority}/{self.tenant_id}/discovery/v2.0/keys"

    @property
    def authorize_endpoint(self) -> str:
        return f"{self.authority}/{self.tenant_id}/oauth2/v2.0/authorize"

    @property
    def token_endpoint(self) -> str:
        return f"{self.authority}/{self.tenant_id}/oauth2/v2.0/token"


@dataclass
class CredentialField:
    name: str
    label: str
    secret: bool = False
    help: str = ""


@dataclass
class UpstreamOAuthConfig:
    client_id: Optional[str] = None            # empty = Dynamic Client Registration
    client_secret: Optional[str] = None
    scopes: list[str] = field(default_factory=list)
    authorization_endpoint: Optional[str] = None
    token_endpoint: Optional[str] = None
    registration_endpoint: Optional[str] = None
    send_resource_parameter: bool = True


@dataclass
class ServiceConfig:
    key: str
    display_name: str
    upstream_url: str
    auth_type: str = "credentials"             # "credentials" (admin portal) or "oauth"
    fields: list[CredentialField] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)   # header -> template, e.g. "{username}"
    query: dict[str, str] = field(default_factory=dict)     # query parameter -> template
    oauth: UpstreamOAuthConfig = field(default_factory=UpstreamOAuthConfig)


_COLOR = re.compile(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?")


@dataclass
class BrandingConfig:
    """Branding and texts, so every organization can deploy the gateway under its own name."""
    product_name: str = "MCP Gateway"
    organization: str = ""                     # e.g. "Contoso"; empty = not shown
    logo_url: str = ""                         # https URL or data:image/ URI; empty = no logo
    accent_color: str = "#1f5fbf"              # accent color (light theme)
    accent_color_dark: str = "#6aa0ff"         # accent color (dark theme)
    primary_color: str = ""                    # main brand color (headings, table headers, buttons); empty = accent
    surface_color: str = "#f5f7fa"             # light surfaces in reports (tiles, alternating rows)
    font_family: str = "system-ui, -apple-system, 'Segoe UI', sans-serif"   # CSS font stack for reports
    font_css_url: str = ""                     # optional https stylesheet that loads the font (e.g. an Adobe Fonts kit)
    email_placeholder: str = "name@organization.com"
    support_text: str = ""                     # e.g. "Questions? Contact the service desk."
    support_url: str = ""                      # https:// or mailto:
    timezone: str = "Europe/Amsterdam"
    date_format: str = "%d-%m-%Y %H:%M"         # strftime format for dates in the portal and reports
    client_name: str = ""                      # name registered with vendors (Dynamic Client Registration)

    @property
    def full_name(self) -> str:
        return f"{self.product_name} {self.organization}".strip() if self.organization else self.product_name

    @property
    def ink(self) -> str:
        return self.primary_color or self.accent_color

    @property
    def registration_name(self) -> str:
        return self.client_name or self.full_name

    @property
    def slug(self) -> str:
        return re.sub(r"[^a-z0-9]+", "-", self.registration_name.lower()).strip("-") or "mcp-gateway"


def _parse_branding(b: dict) -> BrandingConfig:
    unknown = set(b) - set(BrandingConfig.__dataclass_fields__)
    if unknown:
        raise ValueError(f"branding: unknown setting(s) {sorted(unknown)}")
    br = BrandingConfig(**{k: str(v).strip() for k, v in b.items() if v not in (None, "")})
    for k in ("accent_color", "accent_color_dark", "surface_color") + (("primary_color",) if br.primary_color else ()):
        if not _COLOR.fullmatch(getattr(br, k)):
            raise ValueError(f"branding.{k} must be a hex color, e.g. #1f5fbf")
    if br.logo_url and not br.logo_url.startswith(("https://", "/", "data:image/")):
        raise ValueError("branding.logo_url must start with https:// or data:image/")
    if br.support_url and not br.support_url.startswith(("https://", "mailto:")):
        raise ValueError("branding.support_url must start with https:// or mailto:")
    if br.font_css_url and not br.font_css_url.startswith("https://"):
        raise ValueError("branding.font_css_url must start with https://")
    if re.search(r"[;{}<>]", br.font_family):
        raise ValueError("branding.font_family may only contain font names, quotes and commas")
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(br.timezone)
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"branding.timezone '{br.timezone}' is unknown") from e
    if not re.fullmatch(r"(?:%[dmyYHIMpbBaA]|[ .,:/\-])+", br.date_format):
        raise ValueError("branding.date_format may only use %d %m %y %Y %H %I %M %p %b %B %a %A and . , : / - spaces")
    return br


@dataclass
class ReportsConfig:
    """Report pages: Copilot sends a report, the gateway shows it as a branded page for that user only."""
    enabled: bool = True
    service: str = "report"                    # MCP endpoint /mcp/<service>
    ttl_hours: int = 168                       # reports are deleted after this time
    print_label: str = "Save as PDF"
    available_label: str = "Available until {date}"
    language: str = "en"                       # lang attribute of the report page
    footer: str = "Confidential. Generated by {product} on {date}."


def _parse_reports(r: dict, services: dict) -> ReportsConfig:
    unknown = set(r) - set(ReportsConfig.__dataclass_fields__)
    if unknown:
        raise ValueError(f"reports: unknown setting(s) {sorted(unknown)}")
    vals = {k: v for k, v in r.items() if v not in (None, "")}
    if "enabled" in vals:
        vals["enabled"] = str(vals["enabled"]).strip().lower() in ("1", "true", "yes", "on")
    try:
        if "ttl_hours" in vals:
            vals["ttl_hours"] = int(vals["ttl_hours"])
    except ValueError as e:
        raise ValueError("reports.ttl_hours must be a whole number") from e
    rep = ReportsConfig(**{k: (v if k in ("enabled", "ttl_hours") else str(v)) for k, v in vals.items()})
    if not re.fullmatch(r"[a-z0-9-]+", rep.service):
        raise ValueError("reports.service may only contain a-z, 0-9 and -")
    if rep.enabled and rep.service in services:
        raise ValueError(f"reports.service '{rep.service}' is already used by a service")
    if not 1 <= rep.ttl_hours <= 2160:
        raise ValueError("reports.ttl_hours must be between 1 and 2160 (90 days)")
    return rep


@dataclass
class SecurityConfig:
    admin_session_minutes: int = 60       # admin portal session; the admin role is re-checked at each sign-in
    auth_failures_per_minute: int = 30    # failed MCP authentications per client IP before HTTP 429
    sign_ins_per_minute: int = 20         # sign-in/link starts per client IP before HTTP 429


def _parse_security(s: dict) -> SecurityConfig:
    unknown = set(s) - set(SecurityConfig.__dataclass_fields__)
    if unknown:
        raise ValueError(f"security: unknown setting(s) {sorted(unknown)}")
    try:
        sec = SecurityConfig(**{k: int(v) for k, v in s.items() if v not in (None, "")})
    except (TypeError, ValueError) as e:
        raise ValueError("security: all settings must be whole numbers") from e
    if not 5 <= sec.admin_session_minutes <= 720:
        raise ValueError("security.admin_session_minutes must be between 5 and 720")
    if sec.auth_failures_per_minute < 0 or sec.sign_ins_per_minute < 0:
        raise ValueError("security: rate limits cannot be negative (0 = off)")
    return sec


@dataclass
class Config:
    public_base_url: str
    entra: EntraConfig
    sqlite_path: str
    encryption_key: str
    session_secret: str
    services: dict[str, ServiceConfig]
    link_secret: str = ""
    link_ttl_seconds: int = 900
    branding: BrandingConfig = field(default_factory=BrandingConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    reports: ReportsConfig = field(default_factory=ReportsConfig)

    def redirect_uri(self) -> str:
        return f"{self.public_base_url}/oauth/callback"

    def entra_redirect_uri(self) -> str:
        return f"{self.public_base_url}/auth/entra/callback"

    def admin_redirect_uri(self) -> str:
        return f"{self.public_base_url}/admin/callback"


def _parse_service(key: str, s: dict) -> ServiceConfig:
    if not re.fullmatch(r"[a-z0-9-]+", key):
        raise ValueError(f"Invalid service name '{key}' (only a-z, 0-9, -)")
    auth = s.get("auth") or {}
    auth_type = auth.get("type", "credentials")
    if auth_type not in ("credentials", "oauth"):
        raise ValueError(f"{key}: auth.type must be 'credentials' or 'oauth'")
    fields = [CredentialField(**f) for f in auth.get("fields") or []]
    headers = {str(k): str(v) for k, v in (auth.get("headers") or {}).items()}
    query = {str(k): str(v) for k, v in (auth.get("query") or {}).items()}
    if auth_type == "credentials":
        if not fields or not (headers or query):
            raise ValueError(f"{key}: specify 'fields' and at least one 'headers' or 'query'")
        names = {f.name for f in fields}
        for tpl in list(headers.values()) + list(query.values()):
            for ph in _PLACEHOLDER.findall(tpl):
                parts = ph.split(":")
                refs = parts[1:] if parts[0] in ("basic", "b64") else parts
                unknown = [r for r in refs if r not in names]
                if unknown:
                    raise ValueError(f"{key}: template '{tpl}' refers to unknown field {unknown}")
    return ServiceConfig(
        key=key,
        display_name=s.get("display_name", key),
        upstream_url=s["upstream_url"],
        auth_type=auth_type,
        fields=fields,
        headers=headers,
        query=query,
        oauth=UpstreamOAuthConfig(**(auth.get("oauth") or {})),
    )


def load_config(path: str) -> Config:
    with open(path, encoding="utf-8") as f:
        return parse_config(f.read())


def parse_config(text: str) -> Config:
    raw = _subst(yaml.safe_load(text))
    e = raw["entra"]
    entra = EntraConfig(
        tenant_id=e["tenant_id"],
        client_id=e["client_id"],
        client_secret=e["client_secret"],
        audiences=e.get("audiences") or [f"api://{e['client_id']}", e["client_id"]],
        required_scope=e.get("required_scope"),
        user_role=e.get("user_role"),
        admin_role=e.get("admin_role", "Gateway.Admin"),
        authority=e.get("authority", "https://login.microsoftonline.com").rstrip("/"),
        graph_base=e.get("graph_base", "https://graph.microsoft.com").rstrip("/"),
    )
    services = {k: _parse_service(k, s) for k, s in (raw.get("services") or {}).items()}
    st = raw["storage"]
    return Config(
        public_base_url=raw["public_base_url"].rstrip("/"),
        entra=entra,
        sqlite_path=st["sqlite_path"],
        encryption_key=st["encryption_key"],
        session_secret=raw["session_secret"],
        services=services,
        link_secret=raw.get("link_secret") or raw["session_secret"],
        link_ttl_seconds=int(raw.get("link_ttl_seconds", 900)),
        branding=_parse_branding(raw.get("branding") or {}),
        security=_parse_security(raw.get("security") or {}),
        reports=_parse_reports(raw.get("reports") or {}, services),
    )
