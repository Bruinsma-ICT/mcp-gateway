"""Entra ID: tokens van Copilot valideren, browser-login (OIDC) en medewerkers opzoeken via Graph."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import quote

import httpx
import jwt
from jwt import PyJWKClient

from .config import EntraConfig


class AuthError(Exception):
    pass


@dataclass
class User:
    oid: str
    upn: str
    name: str
    roles: list[str] = field(default_factory=list)


class EntraValidator:
    def __init__(self, cfg: EntraConfig, jwks_uri: Optional[str] = None):
        self.cfg = cfg
        self._jwks = PyJWKClient(jwks_uri or cfg.jwks_uri, cache_keys=True, lifespan=3600)

    def _decode(self, token: str, audiences: list[str], nonce: Optional[str] = None) -> dict:
        try:
            key = self._jwks.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token, key, algorithms=["RS256"], audience=audiences,
                options={"require": ["exp", "iss", "aud", "oid"]}, leeway=60,
            )
        except Exception as e:  # noqa: BLE001
            raise AuthError(f"Ongeldig token: {e}") from e
        if claims.get("iss") not in self.cfg.valid_issuers:
            raise AuthError("Onbekende uitgever")
        if claims.get("tid") and claims["tid"] != self.cfg.tenant_id:
            raise AuthError("Verkeerde tenant")
        if nonce is not None and claims.get("nonce") != nonce:
            raise AuthError("Nonce klopt niet")
        return claims

    @staticmethod
    def _user(claims: dict) -> User:
        upn = claims.get("preferred_username") or claims.get("upn") or claims.get("email") or ""
        return User(oid=claims["oid"], upn=upn, name=claims.get("name") or upn or claims["oid"],
                    roles=list(claims.get("roles") or []))

    async def validate_access_token(self, token: str) -> User:
        claims = await asyncio.to_thread(self._decode, token, self.cfg.audiences)
        if self.cfg.required_scope and self.cfg.required_scope not in (claims.get("scp") or "").split():
            raise AuthError(f"Scope '{self.cfg.required_scope}' ontbreekt")
        user = self._user(claims)
        if self.cfg.user_role and self.cfg.user_role not in user.roles:
            raise AuthError(f"App-rol '{self.cfg.user_role}' ontbreekt")
        return user

    async def validate_id_token(self, token: str, nonce: str) -> User:
        claims = await asyncio.to_thread(self._decode, token, [self.cfg.client_id], nonce)
        return self._user(claims)


class GraphClient:
    """Medewerker opzoeken op e-mailadres/UPN (applicatiemachtiging User.Read.All)."""

    def __init__(self, cfg: EntraConfig, http: httpx.AsyncClient):
        self.cfg = cfg
        self.http = http
        self._token: Optional[tuple[str, float]] = None

    async def _access_token(self) -> str:
        if self._token and self._token[1] > time.time() + 60:
            return self._token[0]
        r = await self.http.post(self.cfg.token_endpoint, data={
            "grant_type": "client_credentials", "client_id": self.cfg.client_id,
            "client_secret": self.cfg.client_secret, "scope": f"{self.cfg.graph_base}/.default",
        })
        if r.status_code != 200:
            raise AuthError(f"Graph-token niet gekregen ({r.status_code})")
        data = r.json()
        self._token = (data["access_token"], time.time() + int(data.get("expires_in", 3600)))
        return self._token[0]

    async def find_user(self, upn: str) -> Optional[dict]:
        token = await self._access_token()
        r = await self.http.get(
            f"{self.cfg.graph_base}/v1.0/users/{quote(upn.strip())}",
            params={"$select": "id,displayName,userPrincipalName,mail,accountEnabled"},
            headers={"Authorization": f"Bearer {token}"},
        )
        if r.status_code == 404:
            return None
        if r.status_code == 403:
            raise AuthError("Gateway mist de Graph-machtiging User.Read.All (applicatie)")
        r.raise_for_status()
        u = r.json()
        return {"oid": u["id"], "upn": u.get("userPrincipalName") or u.get("mail") or upn,
                "name": u.get("displayName") or upn, "enabled": u.get("accountEnabled", True)}
