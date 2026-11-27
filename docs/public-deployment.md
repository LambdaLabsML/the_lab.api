# Public deployment

The normal server controls experiments, agents and cluster jobs. Require a
strong, unique `THE_LAB_USER` / `THE_LAB_PASSWORD` login before exposing it.
`--demo` selects an isolated public snapshot reader with a small, fixed response
schema and no private routes, execution, file access or WebSockets. Use a
separate demo repository containing only material intended for publication.

## What the demo publishes

The overview at `/` and `/overview` reads `/api/v1/public/summary`. It shows
idea and experiment counts and fixed experiment status totals. To include a
numeric result distribution, choose the source metric explicitly at launch.
For example, `THE_LAB_PUBLIC_METRICS=accuracy,latency the-lab serve --demo`
publishes two distributions labeled **Metric 1** and **Metric 2**. An empty
setting publishes counts alone. Up to eight metrics are supported. Each
distribution exposes the number of eligible values, its extrema and at most
200 sampled values in sorted order. Review the values themselves for
sensitivity, especially in small datasets. The page indicates when the reader
reaches its scan limit. The liveness endpoint is `/health`.

## Trusted TLS at a reverse proxy

Bind the backend to loopback. A TLS reverse proxy must be the only public entry
point; block the backend port in the host/cloud firewall. Configure a public
DNS hostname and a valid certificate for that hostname. For example, with
Caddy installed and DNS pointing at the host:

```caddyfile
lab.example.org {
    reverse_proxy 127.0.0.1:8000
}
```

Caddy manages the public certificate and redirects public HTTP to HTTPS. Start
the authenticated operator backend with:

```bash
export THE_LAB_USER=operator
export THE_LAB_PASSWORD='<unique strong password>'
THE_LAB_HTTPS_ONLY=1 THE_LAB_HSTS=1 \
  the-lab serve --host 127.0.0.1 --port 8000
```

For a public read-only snapshot, append `--demo`. Basic auth also applies to a
demo if both login variables are set; unset both only when intentionally
publishing that snapshot. The proxy must preserve `Host` and WebSocket upgrades
and replace, rather than append untrusted client forwarding headers. Uvicorn
trusts forwarding information from loopback proxies by default. If the proxy
is elsewhere, set `FORWARDED_ALLOW_IPS` to its exact address and restrict network
access accordingly; never use `*` for an internet-reachable backend.

`THE_LAB_HTTPS_ONLY=1` redirects requests whose trusted ASGI scheme is HTTP.
`THE_LAB_HSTS=1` emits `Strict-Transport-Security: max-age=15552000` only on
HTTPS responses. Enable HSTS after verifying the hostname has valid TLS. It
does not cover subdomains. A redirect cannot protect credentials already sent
to HTTP; configure every browser, agent and integration with the HTTPS URL.

## Direct TLS

The CLI refuses non-loopback binds without an explicitly supplied certificate
chain and private key. Supply a CA-issued chain valid for the public hostname;
the operator is responsible for certificate issuance, renewal and hostname
matching. Store the key outside the served repository with owner-only access.

```bash
the-lab serve --host 0.0.0.0 --port 443 \
  --tls-cert /etc/the-lab/fullchain.pem --tls-key /etc/the-lab/privkey.pem \
  --http-redirect-port 80
```

This example serves HTTPS on port 443 and redirects HTTP on port 80. Omit
`--http-redirect-port` to serve HTTPS and redirect plain HTTP on a single port,
or set it to `0` to accept TLS only. The supplied certificate enables HSTS. Binding privileged ports needs appropriate system service configuration.
`--https` alone generates a local self-signed certificate for development; it
is refused on a public bind. Do not disable certificate verification or fall
back to HTTP for public clients. Reversing this policy requires changing the
code; `--insecure-public` does not bypass the transport or login requirements.
Direct `uvicorn` deployments must enforce the same TLS and network boundaries.

## Browser behavior

CORS denies cross-origin reads by default. Set `THE_LAB_CORS_ORIGINS` to a
comma-separated list of exact HTTP(S) origins only when another trusted viewer
needs read access. Wildcards are rejected. Cross-origin access permits only
GET/HEAD/OPTIONS and never ambient credentials; cross-origin browser mutations
and WebSocket upgrades are rejected.

The dashboard uses a one-hour HttpOnly, SameSite=Strict cookie for same-origin
WebSockets, refreshed through authenticated HTTP. The cookie is Secure on
HTTPS, does not authorize HTTP API calls, and becomes invalid on restart.
Native clients send Basic authentication in handshake headers. Reusable Basic
credentials are never embedded in dashboard HTML, local storage or new
WebSocket URLs. Rebuild or fetch the updated dashboard and reload existing
tabs to remove credentials saved by older builds.

Responses include a Content Security Policy, MIME sniffing protection,
same-origin framing, referrer protection and disabled camera/microphone/location
permissions. Same-origin output previews retain styling, navigation and theme
integration; embedded output scripts are disabled. Direct HTML/SVG file
previews use an opaque sandbox with scripts, network requests and forms disabled.
External CDN scripts and inline scripts are blocked by the default dashboard CSP; custom
HTML outputs that relied on them need static exports.

## Updating a previously public instance

Restrict access to the old listener while replacing it. Restart the server from
the updated package and refresh the dashboard assets on private instances.
Invalidate shared proxy or CDN caches of the old API and file responses.
Confirm the public hostname presents the expected trusted certificate and
redirects HTTP to HTTPS. Check that the demo shows only the counts and numeric
results selected for publication.

Review service and proxy access logs for earlier reads. Rotate any still-valid
model credentials and revoke active job tokens that appeared in previously
served files, even when the issuer is a local service. Review archived logs and
old snapshots before publishing them again. If a sandbox password verifier
was exposed, change the password using the current password and a new unique
one. A successful protected policy save upgrades a legacy verifier. The
upgrade alone cannot invalidate a password an observer already knows.

## Building distributions

Release packages exclude the package checkout's local `the_lab/artifacts`
directory, including Python files in nested namespace packages. Build from a
clean checkout or a fresh temporary source tree. A reused `build/` or egg-info
directory can retain files collected by older packaging settings; clean that
generated state before producing a new release. The distribution regression
check builds a fresh source archive, a wheel directly from source, and a wheel
from that source archive, while checking that dashboard assets, agent skills
and the public page remain included.
