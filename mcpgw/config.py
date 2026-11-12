"""Configuratie laden uit YAML, met ${ENV_VAR}-substitutie."""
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
                raise ValueError(f"Omgevingsvariabele {name} ontbreekt")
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
    client_id: str                      # app-registratie van de gateway
    client_secret: str
    audiences: list[str]                # geaccepteerde 'aud' in tokens van Copilot
    required_scope: Optional[str] = None
    user_role: Optional[str] = None     # optioneel: alleen medewerkers met deze app-rol
    admin_role: str = "Gateway.Admin"   # app-rol voor het beheerportaal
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
    client_id: Optional[str] = None            # leeg = Dynamic Client Registration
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
    auth_type: str = "credentials"             # "credentials" (beheerportaal) of "oauth"
    fields: list[CredentialField] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)   # header -> template, bv. "{username}"
    query: dict[str, str] = field(default_factory=dict)     # queryparameter -> template
    oauth: UpstreamOAuthConfig = field(default_factory=UpstreamOAuthConfig)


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

    def redirect_uri(self) -> str:
        return f"{self.public_base_url}/oauth/callback"

    def entra_redirect_uri(self) -> str:
        return f"{self.public_base_url}/auth/entra/callback"

    def admin_redirect_uri(self) -> str:
        return f"{self.public_base_url}/admin/callback"


def _parse_service(key: str, s: dict) -> ServiceConfig:
    if not re.fullmatch(r"[a-z0-9-]+", key):
        raise ValueError(f"Ongeldige servicenaam '{key}' (alleen a-z, 0-9, -)")
    auth = s.get("auth") or {}
    auth_type = auth.get("type", "credentials")
    if auth_type not in ("credentials", "oauth"):
        raise ValueError(f"{key}: auth.type moet 'credentials' of 'oauth' zijn")
    fields = [CredentialField(**f) for f in auth.get("fields") or []]
    headers = {str(k): str(v) for k, v in (auth.get("headers") or {}).items()}
    query = {str(k): str(v) for k, v in (auth.get("query") or {}).items()}
    if auth_type == "credentials":
        if not fields or not (headers or query):
            raise ValueError(f"{key}: geef 'fields' en minstens één 'headers' of 'query' op")
        names = {f.name for f in fields}
        for tpl in list(headers.values()) + list(query.values()):
            for ph in _PLACEHOLDER.findall(tpl):
                parts = ph.split(":")
                refs = parts[1:] if parts[0] in ("basic", "b64") else parts
                unknown = [r for r in refs if r not in names]
                if unknown:
                    raise ValueError(f"{key}: template '{tpl}' verwijst naar onbekend veld {unknown}")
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
        raw = _subst(yaml.safe_load(f))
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
    )
