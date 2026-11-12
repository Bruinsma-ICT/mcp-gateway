"""OAuth-client richting de MCP-server van de leverancier (per gebruiker).

Ondersteunt: ontdekking via RFC 9728 / RFC 8414, Dynamic Client Registration (RFC 7591)
of een vooraf geregistreerde client, PKCE (S256), resource-indicator (RFC 8707) en refresh.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import secrets
import time
from typing import Optional
from urllib.parse import urlencode, urlsplit

import httpx

from .config import Config, ServiceConfig
from .store import Store


class UpstreamAuthError(Exception):
    pass


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


def _well_known(base: str, name: str) -> list[str]:
    p = urlsplit(base)
    path = p.path.rstrip("/")
    urls = []
    if path:
        urls.append(f"{p.scheme}://{p.netloc}/.well-known/{name}{path}")
    urls.append(f"{p.scheme}://{p.netloc}/.well-known/{name}")
    if path and name != "oauth-protected-resource":
        urls.append(f"{p.scheme}://{p.netloc}{path}/.well-known/{name}")
    return urls


class UpstreamOAuth:
    def __init__(self, cfg: Config, store: Store, http: httpx.AsyncClient):
        self.cfg = cfg
        self.store = store
        self.http = http
        self._meta: dict[str, dict] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    async def _get_json(self, urls: list[str]) -> Optional[dict]:
        for u in urls:
            try:
                r = await self.http.get(u, headers={"Accept": "application/json"})
                if r.status_code == 200:
                    return r.json()
            except (httpx.HTTPError, ValueError):
                continue
        return None

    async def metadata(self, svc: ServiceConfig) -> dict:
        """Endpoints van de autorisatieserver van een service (gecachet)."""
        if svc.key in self._meta:
            return self._meta[svc.key]
        o = svc.oauth
        meta: dict = {}
        if not (o.authorization_endpoint and o.token_endpoint):
            # 1. Protected resource metadata (via WWW-Authenticate of well-known)
            prm_urls = []
            try:
                r = await self.http.post(
                    svc.upstream_url,
                    json={"jsonrpc": "2.0", "id": 0, "method": "ping"},
                    headers={"Accept": "application/json, text/event-stream"},
                )
                m = re.search(r'resource_metadata="([^"]+)"', r.headers.get("www-authenticate", ""))
                if m:
                    prm_urls.append(m.group(1))
            except httpx.HTTPError:
                pass
            prm_urls += _well_known(svc.upstream_url, "oauth-protected-resource")
            prm = await self._get_json(prm_urls) or {}
            issuer = (prm.get("authorization_servers") or [_origin(svc.upstream_url)])[0]
            # 2. Authorization server metadata
            meta = await self._get_json(
                _well_known(issuer, "oauth-authorization-server") + _well_known(issuer, "openid-configuration")
            ) or {}
            if not meta:
                raise UpstreamAuthError(f"Kon OAuth-metadata van {svc.display_name} niet vinden")
            if prm.get("scopes_supported") and not o.scopes:
                meta["_prm_scopes"] = prm["scopes_supported"]
        meta["authorization_endpoint"] = o.authorization_endpoint or meta.get("authorization_endpoint")
        meta["token_endpoint"] = o.token_endpoint or meta.get("token_endpoint")
        meta["registration_endpoint"] = o.registration_endpoint or meta.get("registration_endpoint")
        self._meta[svc.key] = meta
        return meta

    async def client(self, svc: ServiceConfig) -> dict:
        """client_id/secret: vast geconfigureerd of via Dynamic Client Registration."""
        if svc.oauth.client_id:
            return {"client_id": svc.oauth.client_id, "client_secret": svc.oauth.client_secret}
        async with self._lock(f"client:{svc.key}"):
            existing = self.store.get_client(svc.key)
            if existing and existing.get("redirect_uri") == self.cfg.redirect_uri():
                return existing
            meta = await self.metadata(svc)
            reg = meta.get("registration_endpoint")
            if not reg:
                raise UpstreamAuthError(
                    f"{svc.display_name} biedt geen Dynamic Client Registration; "
                    "vul oauth.client_id in de configuratie in."
                )
            body = {
                "client_name": "Bruinsma MCP-gateway",
                "redirect_uris": [self.cfg.redirect_uri()],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            }
            r = await self.http.post(reg, json=body)
            if r.status_code not in (200, 201):
                raise UpstreamAuthError(
                    f"Registratie bij {svc.display_name} geweigerd ({r.status_code}): {r.text[:300]}. "
                    "Waarschijnlijk staat de redirect-URI van de gateway niet op hun allowlist."
                )
            data = r.json()
            client = {
                "client_id": data["client_id"],
                "client_secret": data.get("client_secret"),
                "redirect_uri": self.cfg.redirect_uri(),
            }
            self.store.put_client(svc.key, client)
            return client

    def _scopes(self, svc: ServiceConfig, meta: dict) -> list[str]:
        return svc.oauth.scopes or meta.get("_prm_scopes") or []

    async def authorize_url(self, svc: ServiceConfig, state: str, challenge: str) -> str:
        meta = await self.metadata(svc)
        client = await self.client(svc)
        params = {
            "response_type": "code",
            "client_id": client["client_id"],
            "redirect_uri": self.cfg.redirect_uri(),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        scopes = self._scopes(svc, meta)
        if scopes:
            params["scope"] = " ".join(scopes)
        if svc.oauth.send_resource_parameter:
            params["resource"] = svc.upstream_url
        sep = "&" if "?" in meta["authorization_endpoint"] else "?"
        return f"{meta['authorization_endpoint']}{sep}{urlencode(params)}"

    async def _token_request(self, svc: ServiceConfig, data: dict) -> dict:
        meta = await self.metadata(svc)
        client = await self.client(svc)
        data = {**data, "client_id": client["client_id"]}
        auth = None
        if client.get("client_secret"):
            auth = (client["client_id"], client["client_secret"])
        if svc.oauth.send_resource_parameter:
            data["resource"] = svc.upstream_url
        r = await self.http.post(
            meta["token_endpoint"], data=data, auth=auth, headers={"Accept": "application/json"}
        )
        if r.status_code != 200:
            raise UpstreamAuthError(f"Tokenaanvraag {svc.display_name} mislukt ({r.status_code}): {r.text[:300]}")
        tok = r.json()
        if "access_token" not in tok:
            raise UpstreamAuthError("Geen access_token ontvangen")
        tok["expires_at"] = time.time() + int(tok.get("expires_in", 3600))
        return tok

    async def exchange_code(self, svc: ServiceConfig, code: str, verifier: str) -> dict:
        return await self._token_request(svc, {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.cfg.redirect_uri(),
            "code_verifier": verifier,
        })

    async def access_token(self, oid: str, svc: ServiceConfig, force_refresh: bool = False) -> Optional[str]:
        """Geldig access token voor deze gebruiker, ververst indien nodig. None = (opnieuw) koppelen."""
        async with self._lock(f"tok:{oid}:{svc.key}"):
            tok = self.store.get_token(oid, svc.key)
            if not tok:
                return None
            if not force_refresh and tok.get("expires_at", 0) > time.time() + 60:
                return tok["access_token"]
            if not tok.get("refresh_token"):
                self.store.delete_token(oid, svc.key)
                return None
            try:
                new = await self._token_request(svc, {
                    "grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                })
            except UpstreamAuthError:
                self.store.delete_token(oid, svc.key)
                return None
            new.setdefault("refresh_token", tok["refresh_token"])
            self.store.put_token(oid, svc.key, new)
            return new["access_token"]
