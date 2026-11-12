"""API-gegevens van een medewerker omzetten naar headers/queryparameters voor de leverancier.

Templates in de config:
  "{username}"                 -> waarde van veld 'username'
  "Basic {basic:user:secret}"  -> base64("user:secret")
  "{b64:token}"                -> base64(waarde)
"""
from __future__ import annotations

import base64
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .config import ServiceConfig

_PH = re.compile(r"\{([a-z0-9_]+(?::[a-z0-9_]+)*)\}")


def render(template: str, values: dict[str, str]) -> str:
    def repl(m):
        parts = m.group(1).split(":")
        if parts[0] == "basic":
            raw = ":".join(values.get(p, "") for p in parts[1:])
            return base64.b64encode(raw.encode()).decode()
        if parts[0] == "b64":
            return base64.b64encode(values.get(parts[1], "").encode()).decode()
        return values.get(parts[0], "")
    return _PH.sub(repl, template)


def upstream_request_parts(svc: ServiceConfig, values: dict[str, str]) -> tuple[str, dict[str, str]]:
    """(url, headers) met de API-gegevens erin verwerkt."""
    headers = {h: render(t, values) for h, t in svc.headers.items()}
    url = svc.upstream_url
    if svc.query:
        p = urlsplit(url)
        q = parse_qsl(p.query, keep_blank_values=True)
        q += [(k, render(t, values)) for k, t in svc.query.items()]
        url = urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), p.fragment))
    for v in headers.values():
        if "\r" in v or "\n" in v:
            raise ValueError("Ongeldig teken in API-gegevens")
    return url, headers


def is_complete(svc: ServiceConfig, values: dict[str, str]) -> bool:
    return all(values.get(f.name) for f in svc.fields)
