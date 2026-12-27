"""OIDC sign-in for the browser (docs/adr/0008-the-service-signs-people-in.md): what is said to
the provider, and the two signed cookies that carry a sign-in under way and a session.

Nothing is kept on this side. Both cookies are signed with a key made at start, so a restart
signs everybody out, and a session holds until it expires."""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

from modelharbor.config import OidcConfig, safe_address

log = logging.getLogger("modelharbor")

# Signatures checked with the provider's public key. HS256, which is signed with the client
# secret, is left out: accepting both kinds is how a public key gets used as a shared secret.
ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512",
              "EdDSA"]
LEEWAY_S = 60              # clocks of the two machines
FLOW_S = 600               # how long a sign-in may take at the provider
DISCOVERY_S = 3600


class SignInFailed(Exception):
    """A sign-in that did not succeed, with the reason as the user reads it."""

    def __init__(self, reason: str, status: int = 502) -> None:
        super().__init__(reason)
        self.status = status


@dataclass(frozen=True)
class Flow:
    """One sign-in under way, kept in the browser that started it."""

    state: str
    nonce: str
    verifier: str
    next: str       # the page to go back to: the part of the address after `#`


class SignIn:
    def __init__(self, cfg: OidcConfig, client_secret: str,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.cfg = cfg
        self.redirect_uri = f"{cfg.public_url}/api/auth/callback"
        self.secure = cfg.public_url.startswith("https://")
        # `__Host-`: the browser takes such a cookie only from this host itself, so another
        # service under the same domain cannot plant one. It needs https.
        prefix = "__Host-" if self.secure else ""
        self.session_cookie = f"{prefix}modelharbor-session"
        self.flow_cookie = f"{prefix}modelharbor-signin"
        self.session_s = round(cfg.session_hours * 3600)
        self.transport = transport
        self._client_secret = client_secret
        self._key = secrets.token_bytes(32)
        self._discovered: tuple[float, dict[str, Any]] | None = None

    # -------------------------------------------------------------- the cookies
    def _sign(self, use: str, seconds: int, **claims: Any) -> str:
        now = int(time.time())
        return jwt.encode({"aud": use, "iat": now, "exp": now + seconds, **claims}, self._key,
                          algorithm="HS256")

    def _read(self, use: str, value: str | None) -> dict[str, Any] | None:
        if not value:
            return None
        try:
            return jwt.decode(value, self._key, algorithms=["HS256"], audience=use,
                              options={"require": ["exp", "aud"]})
        except jwt.PyJWTError:
            return None

    def session_value(self, name: str) -> str:
        return self._sign("session", self.session_s, name=name[:100])

    def session_name(self, value: str | None) -> str | None:
        """Who a session cookie belongs to; None when it is missing, altered or expired."""
        claims = self._read("session", value)
        return claims["name"] if claims else None

    def flow_value(self, flow: Flow) -> str:
        return self._sign("signin", FLOW_S, **vars(flow))

    def flow(self, value: str | None) -> Flow | None:
        claims = self._read("signin", value)
        return Flow(*(claims[k] for k in ("state", "nonce", "verifier", "next"))) \
            if claims else None

    # -------------------------------------------------------------- the provider
    def _call(self, method: str, url: str, **kw: Any) -> dict[str, Any]:
        try:
            with httpx.Client(timeout=10, transport=self.transport) as client:
                r = client.request(method, url, **kw)
                body = r.json() if r.is_success else None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
            # The class only: an address or an answer may hold a code.
            log.warning("sign-in: no usable answer from %s (%s)", url, type(e).__name__)
            raise SignInFailed("The sign-in provider did not answer.") from e
        if not isinstance(body, dict):
            log.warning("sign-in: %s answered %s", url, r.status_code)
            raise SignInFailed("The sign-in provider refused the request. The service's log "
                               "names the address and the status.")
        return body

    def _discovery(self) -> dict[str, Any]:
        if self._discovered and time.monotonic() - self._discovered[0] < DISCOVERY_S:
            return self._discovered[1]
        issuer = self.cfg.issuer
        doc = self._call("GET", f"{issuer.rstrip('/')}/.well-known/openid-configuration")
        named = doc.get("issuer")
        if not isinstance(named, str) or named.rstrip("/") != issuer.rstrip("/"):
            log.warning("sign-in: the provider at %s names itself %r", issuer, named)
            raise SignInFailed("The sign-in provider is not the one in the settings: its issuer "
                               "differs.")
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not isinstance(doc.get(key), str) or not safe_address(doc[key]):
                log.warning("sign-in: the provider's %s is %r", key, doc.get(key))
                raise SignInFailed("The sign-in provider's settings are not usable.")
        self._discovered = (time.monotonic(), doc)
        return doc

    def start(self, next_page: str) -> tuple[str, Flow]:
        """The provider's address to send the browser to, and what to remember meanwhile."""
        endpoint = self._discovery()["authorization_endpoint"]
        flow = Flow(secrets.token_urlsafe(24), secrets.token_urlsafe(24),
                    secrets.token_urlsafe(48), next_page)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(flow.verifier.encode()).digest())
        query = urlencode({
            "response_type": "code", "client_id": self.cfg.client_id,
            "redirect_uri": self.redirect_uri, "scope": " ".join(self.cfg.scopes),
            "state": flow.state, "nonce": flow.nonce,
            "code_challenge": challenge.rstrip(b"=").decode(), "code_challenge_method": "S256"})
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}", flow

    def finish(self, code: str, flow: Flow) -> str:
        """The name of the person the code stands for, if they may change things here."""
        doc = self._discovery()
        form = {"grant_type": "authorization_code", "code": code,
                "redirect_uri": self.redirect_uri, "code_verifier": flow.verifier,
                "client_id": self.cfg.client_id}
        # A provider that does not say what it takes takes `basic` (the discovery standard).
        kw: dict[str, Any] = {}
        if "client_secret_post" in (doc.get("token_endpoint_auth_methods_supported") or []):
            form["client_secret"] = self._client_secret
        else:
            kw["auth"] = (self.cfg.client_id, self._client_secret)
        tokens = self._call("POST", doc["token_endpoint"], data=form, **kw)
        claims = self._claims(doc, tokens.get("id_token"), flow.nonce)
        name = next((str(claims[k]) for k in ("name", "preferred_username", "email", "sub")
                     if claims.get(k)), "")
        if self.cfg.allowed_group not in self._groups(doc, claims, tokens.get("access_token")):
            log.warning("sign-in: refused %r, who is not in the group %r", name,
                        self.cfg.allowed_group)
            raise SignInFailed("You are signed in at the provider, but you are not in the group "
                               "that may change things in ModelHarbor.", 403)
        log.info("sign-in: %r", name)
        return name

    def _claims(self, doc: dict[str, Any], token: Any, nonce: str) -> dict[str, Any]:
        """The ID token's claims, once everything the standard asks for has been checked."""
        try:
            if not isinstance(token, str):
                raise jwt.InvalidTokenError("no ID token in the answer")
            header = jwt.get_unverified_header(token)
            if header.get("alg") not in ALGORITHMS:
                raise jwt.InvalidAlgorithmError(
                    f"signed with {header.get('alg')!r}; give the provider a signing key, so "
                    "that it signs with a key pair")
            keys = [k for k in jwt.PyJWKSet.from_dict(self._call("GET", doc["jwks_uri"])).keys
                    if header.get("kid") in (None, k.key_id)
                    and k.public_key_use in (None, "sig")]
            if len(keys) != 1:
                raise jwt.InvalidKeyError(f"{len(keys)} published keys fit the token")
            claims = jwt.decode(token, keys[0], algorithms=[header["alg"]],
                                audience=self.cfg.client_id, issuer=doc["issuer"],
                                leeway=LEEWAY_S,
                                options={"require": ["exp", "iat", "iss", "aud", "sub"]})
            if not secrets.compare_digest(str(claims.get("nonce")).encode(), nonce.encode()):
                raise jwt.InvalidTokenError("the nonce is another sign-in's")
            if claims.get("azp", self.cfg.client_id) != self.cfg.client_id:
                raise jwt.InvalidTokenError("the token was made for another client")
        except jwt.PyJWTError as e:
            log.warning("sign-in: the provider's ID token was refused: %s", e)
            raise SignInFailed("The sign-in provider's answer did not pass the checks. The "
                               "service's log says why.") from e
        return claims

    def _groups(self, doc: dict[str, Any], claims: dict[str, Any], access: Any) -> list[str]:
        """From the ID token, else from the userinfo endpoint: providers differ in where they
        put them."""
        key, endpoint = self.cfg.groups_claim, doc.get("userinfo_endpoint")
        if key not in claims and isinstance(access, str) and isinstance(endpoint, str) \
                and safe_address(endpoint):
            info = self._call("GET", endpoint, headers={"Authorization": f"Bearer {access}"})
            if info.get("sub") == claims["sub"]:    # the standard's check against a swapped token
                claims = info
        value = claims.get(key)
        return [value] if isinstance(value, str) else value if isinstance(value, list) else []
