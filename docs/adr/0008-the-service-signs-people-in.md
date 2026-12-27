# The service signs people in itself

With the admin token set, the UI asked every browser for that shared secret, also behind a reverse proxy where the user had already signed in. We decided that ModelHarbor can sign people in with OpenID Connect (OIDC), as the provider's client itself, and that a signed-in browser may then do what the admin token allows. Decided on 2026-12-27 (issue 375).

- **Optional.** `oidc` in `harbor.yml`; the client secret is `MODELHARBOR_OIDC_CLIENT_SECRET`. Without it nothing changes.
- **Changes need a session or the admin token. Reads stay open.** Programs keep using the admin token, host agents their own tokens. With sign-in and no admin token, programs other than host agents can only read.
- **One group.** Members of `allowed_group` may do everything; nobody else can sign in. There are still no user accounts, roles or record of who changed what. The service's log names who signed in.
- **A session is a signed cookie, not a row in the database.** The key is made at start.

## Considered options

- **Trust the identity headers of the reverse proxy.** Rejected. Whatever reaches the service without passing the proxy, such as another container on its network, can send the same headers. `/api/` also has to stay outside the proxy's login for host agents, so the UI's own calls would carry no identity.
- **Sessions in the database.** Rejected for now: a table, a migration and a read for every change, in return for ending one person's session early.
- **Ask for a sign-in for reads too.** Rejected by the user: other programs on the network read the catalog without credentials.

## Consequences

- Someone taken out of the group can go on until their session ends (`session_hours`, 8 by default). Restarting the service ends every session. Signing out removes the cookie from that browser; a copy of it would stay valid until it expires.
- Several replicas would not accept each other's sessions. The service runs as one replica anyway.
- A cookie makes requests from other sites matter. The check of `Sec-Fetch-Site` and `Origin` (`api/origin.py`) already refuses their changes, and the cookie is `SameSite=Lax`.
- The provider must sign ID tokens with a key pair. HS256, which uses the client secret, is refused.
- Signing out of ModelHarbor does not sign out at the provider, so signing in again may ask for nothing.
