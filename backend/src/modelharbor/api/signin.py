"""Signing in and out in the browser, when `oidc` is configured (modelharbor/oidc.py). What a
session is good for is the access rule's to say (api/auth.py)."""

from __future__ import annotations

import html
import logging
import secrets
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from modelharbor.api.auth import session_name
from modelharbor.oidc import FLOW_S, SignIn, SignInFailed

log = logging.getLogger("modelharbor")
router = APIRouter(prefix="/api/auth", tags=["auth"])


class SessionOut(BaseModel):
    # Whether the browser signs in here. If not, it needs the admin token when there is one.
    available: bool
    name: str | None = None     # who is signed in


def _signin(request: Request) -> SignIn:
    signin = request.app.state.signin
    if signin is None:
        raise HTTPException(404, "sign-in is not set up (`oidc` in harbor.yml)")
    return signin


def _set(response: Response, signin: SignIn, name: str, value: str, seconds: int) -> None:
    response.set_cookie(name, value, max_age=seconds, path="/", secure=signin.secure,
                        httponly=True, samesite="lax")


def _clear(response: Response, signin: SignIn, name: str) -> None:
    response.delete_cookie(name, path="/", secure=signin.secure, httponly=True, samesite="lax")


def _failed(signin: SignIn, error: SignInFailed) -> HTMLResponse:
    """A page, not JSON: the browser itself came here, not the UI's code."""
    page = HTMLResponse(
        "<!doctype html><html lang=en><meta charset=utf-8><title>Sign-in failed · ModelHarbor"
        "</title><meta name=viewport content='width=device-width'>"
        "<body style='font:16px system-ui;max-width:36rem;margin:4rem auto;padding:0 1rem'>"
        f"<h1>Sign-in failed</h1><p>{html.escape(str(error))}</p>"
        "<p><a href='/api/auth/login'>Try again</a> or <a href='/'>go back to ModelHarbor</a>, "
        "where you can still look at everything.</p>",
        error.status, headers={"Cache-Control": "no-store"})
    _clear(page, signin, signin.flow_cookie)
    return page


@router.get("/session")
async def session(request: Request, response: Response) -> SessionOut:
    """Whether the browser can sign in, and who is signed in."""
    response.headers["Cache-Control"] = "no-store"
    return SessionOut(available=request.app.state.signin is not None, name=session_name(request))


@router.get("/login", response_class=RedirectResponse, status_code=302)
def login(request: Request, next: Annotated[str, Query(max_length=1000)] = "") -> Response:
    """Sends the browser to the sign-in provider. `next` is the page to come back to: the part
    of the UI's address after `#`."""
    signin = _signin(request)
    try:
        url, flow = signin.start(next)
    except SignInFailed as e:
        return _failed(signin, e)
    response = RedirectResponse(url, 302, headers={"Cache-Control": "no-store"})
    _set(response, signin, signin.flow_cookie, signin.flow_value(flow), FLOW_S)
    return response


@router.get("/callback", response_class=RedirectResponse, status_code=302)
def callback(request: Request, code: str = "", state: str = "", error: str = "") -> Response:
    """Where the sign-in provider sends the browser back to. Only the browser that started the
    sign-in can finish it."""
    signin = _signin(request)
    flow = signin.flow(request.cookies.get(signin.flow_cookie))
    try:
        if flow is None or not secrets.compare_digest(state.encode(), flow.state.encode()):
            raise SignInFailed("This sign-in was not started in this browser, or it took too "
                               "long.", 400)
        if error or not code:
            log.warning("sign-in: the provider answered with the error %r", error[:100])
            raise SignInFailed("The sign-in provider did not sign you in.", 403)
        name = signin.finish(code, flow)
    except SignInFailed as e:
        return _failed(signin, e)
    # `next` only ever follows the `#`, so it cannot lead to another site.
    response = RedirectResponse(f"/#{flow.next}", 302, headers={"Cache-Control": "no-store"})
    _set(response, signin, signin.session_cookie, signin.session_value(name), signin.session_s)
    _clear(response, signin, signin.flow_cookie)
    return response


@router.post("/logout", status_code=204)
def logout(request: Request) -> Response:
    """Ends the session in this browser. The provider's own session goes on."""
    signin = _signin(request)
    response = Response(status_code=204)
    _clear(response, signin, signin.session_cookie)
    return response
