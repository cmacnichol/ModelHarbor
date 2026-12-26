"""Which requests the service answers at all, by the headers a browser sets and no page can
forge (docs/architecture.md, "Security"). Without an admin token the service trusts whoever
reaches it, and the browser on its machine reaches it on behalf of every page the user opens:

- `Host`: only names the service is known by. A page whose own name was made to resolve to
  the service's address (DNS rebinding) is its own page to the browser, so nothing but that
  name tells it apart.
- `Sec-Fetch-Site`, else `Origin`: only the service's own page, or an allowed origin, may ask
  for anything but a read.

Programs send neither `Sec-Fetch-Site` nor `Origin` and are not affected: the admin token and
the agent tokens (api/auth.py) are what holds for them, and for browsers as well."""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from modelharbor.api.auth import READ_METHODS
from modelharbor.config import Settings
from modelharbor.listen import is_loopback, origin_of, parse_host, parse_origin


def answers_any_host(settings: Settings, listen: str) -> bool:
    """Whether `Host` is not checked: the service is reached over the network and nobody has
    said yet by which names, as after an upgrade from a version without the check."""
    return not settings.allowed_hosts and (settings.behind_sso_proxy or not is_loopback(listen))


class OriginCheck:
    """ASGI middleware around the whole app, the built UI and the API's own pages included."""

    def __init__(self, app: ASGIApp, settings: Settings, listen: str) -> None:
        self.app = app
        self.any_host = answers_any_host(settings, listen)
        self.hosts = frozenset(settings.allowed_hosts)
        self.origins = frozenset(map(parse_origin, settings.allowed_origins))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        reason = None if scope["type"] == "lifespan" else self._refusal(scope)
        if reason is None:
            await self.app(scope, receive, send)
        else:
            await JSONResponse({"detail": reason}, 403)(scope, receive, send)

    def _refusal(self, scope: Scope) -> str | None:
        headers = Headers(scope=scope)
        host = headers.get("host")
        # No Host at all: not a browser (an HTTP/1.0 health check, for one).
        if host and not self._known(host):
            name = (parse_host(host) or (host,))[0]    # as allowed_hosts takes it: no port
            return (f"ModelHarbor does not know the host name {name!r}. If it is a name of this "
                    "service, add it to allowed_hosts in harbor.yml (or "
                    "MODELHARBOR_ALLOWED_HOSTS) and restart the service; on the service's own "
                    "machine localhost always works.")
        # A websocket opens with a GET but can carry changes.
        if scope["type"] == "http" and scope["method"] in READ_METHODS:
            return None
        secure = scope.get("scheme") in ("https", "wss")
        if self._own_page(headers, host, secure):
            return None
        origin = headers.get("origin")
        if origin is not None and parse_origin(origin) is None:
            return (f"This change comes from a page without a web address (Origin: {origin}), "
                    "not from ModelHarbor's own page. No setting allows it: allowed_origins in "
                    "harbor.yml (or MODELHARBOR_ALLOWED_ORIGINS) takes web addresses only.")
        return (f"This change comes from a page at {origin or 'another site'}, not from "
                "ModelHarbor's own page. If that is the address you open ModelHarbor at, add it "
                "to allowed_origins in harbor.yml (or MODELHARBOR_ALLOWED_ORIGINS) and restart "
                "the service.")

    def _known(self, host: str) -> bool:
        if self.any_host:
            return True
        parsed = parse_host(host)
        return parsed is not None and (is_loopback(parsed[0]) or parsed[0] in self.hosts)

    def _own_page(self, headers: Headers, host: str | None, secure: bool) -> bool:
        """Whether the request is from the service's own page, an allowed origin or no page."""
        site, origin = headers.get("sec-fetch-site"), headers.get("origin")
        # The browser compared the two addresses it knows, which a proxy cannot blur. It sends
        # this header only over https and to loopback addresses.
        if site == "same-origin":
            return True
        elsewhere = site not in (None, "none")
        if origin is None:
            return not elsewhere
        page = parse_origin(origin)     # None: `null`, a browser extension
        if page is None or page in self.origins:
            return page is not None
        address = parse_host(host or "")
        if elsewhere or address is None:
            return False
        # A proxy that ends TLS leaves http here while the page is https. The other way round
        # is another page.
        schemes = ("https",) if secure else ("http", "https")
        return page in {origin_of(scheme, address) for scheme in schemes}
