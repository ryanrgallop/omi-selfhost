# Reverse Proxy & HTTPS Guide

`omi-backend` binds `127.0.0.1:8000` by default and serves HTTP, WebSockets (`/v4/listen`, `/v2/listen`), SSE streams, and authenticated local blob storage (`/_local/storage`). Terminate TLS in front of it with Caddy, Nginx, or Tailscale Serve so mobile clients connect over HTTPS/WSS.

## How Storage Auth and Link Rewriting Work

1. **Fail-closed `/_local/storage` authentication:** When native auth (`OMI_AUTH_MODE=native` or `OMI_AUTH_JWT_SECRET`) is active, `/_local/storage` rejects unsigned requests with `401 Unauthorized` (and rejects hidden/internal metadata paths such as `.metadata/` or `.sessions/` with `403 Forbidden`).
2. **Signed playback URLs:** `LocalBlob.generate_signed_url()` appends an HMAC-SHA256 signature and expiration timestamp (`?exp=<unix>&sig=<hmac>`) derived from `OMI_AUTH_JWT_SECRET` (or `OMI_LOCAL_STORAGE_SIGNING_SECRET` if explicitly overridden). Mobile audio players fetch signed URLs directly—including HTTP `Range` requests—without needing custom headers.
3. **Bearer JWT owner access:** Requests carrying `Authorization: Bearer <access_token>` are also accepted when the blob path belongs to the authenticated user's UID; cross-user requests return `403 Forbidden`.
4. **HTTPS link rewriting:** Internal Docker services (`speech`, `omi-finalizer`, `scheduler`) continue using `http://omi-backend:8080/_local/storage/...`. When a request arrives via a reverse proxy with `X-Forwarded-Proto: https` (or matching `OMI_PUBLIC_URL` / `OMI_LOCAL_STORAGE_PHONE_HOSTS`), `omi-backend` rewrites those links in JSON responses to your configured `https://` origin while preserving `?exp=...&sig=...`.

## 1. Configure `.env`

Before starting your reverse proxy, update `.env` and restart `omi-backend`:

```env
OMI_PUBLIC_URL=https://omi.example.com
# Optional: add extra LAN or alternate host[:port] names phones use directly.
# The host from OMI_PUBLIC_URL is included automatically.
OMI_LOCAL_STORAGE_PHONE_HOSTS=localhost:8000,127.0.0.1:8000
```

Keep `OMI_BACKEND_BIND_HOST=127.0.0.1` (the default) so the unencrypted backend port is not exposed directly on the public network.

Restart the backend services to pick up the new URL:

```bash
docker compose up -d omi-backend omi-finalizer omi-pusher scheduler
```

### Proxy Header Trust (`OMI_FORWARDED_ALLOW_IPS`)

`omi-backend` runs uvicorn with `--proxy-headers` and `--forwarded-allow-ips "${OMI_FORWARDED_ALLOW_IPS:-*}"`. Because `omi-backend` binds `127.0.0.1:8000`, only local host proxies or containers on the Docker Compose network can reach it. If you expose `omi-backend` on a wider interface, restrict `OMI_FORWARDED_ALLOW_IPS` in `.env` to your reverse proxy's IP or CIDR (for example `127.0.0.1,172.18.0.1`).

---

## Option A: Caddy (Automatic HTTPS)

Caddy provisions and renews Let's Encrypt certificates automatically and proxies WebSockets and `X-Forwarded-*` headers with minimal configuration.

1. Copy [`deploy/Caddyfile.example`](../deploy/Caddyfile.example) to `/etc/caddy/Caddyfile`.
2. Replace `omi.example.com` with your domain (DNS A/AAAA pointing to this host, ports `80` and `443` open).
3. Validate and reload Caddy:

```bash
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

Key settings included in `deploy/Caddyfile.example`:
- `flush_interval -1` so SSE chat and TTS streams flush without proxy buffering.
- `request_body { max_size 256MB }` for large offline audio sync uploads.
- `read_timeout 600s` / `write_timeout 600s` for long-running sync and LLM requests.

---

## Option B: Nginx + Certbot

1. Copy [`deploy/nginx.conf.example`](../deploy/nginx.conf.example) to `/etc/nginx/sites-available/omi-selfhost`.
2. Replace `omi.example.com` and obtain a TLS certificate with Certbot (or point `ssl_certificate` / `ssl_certificate_key` at your existing certificate).
3. Enable the site and reload Nginx:

```bash
sudo ln -sf /etc/nginx/sites-available/omi-selfhost /etc/nginx/sites-enabled/omi-selfhost
sudo nginx -t
sudo systemctl reload nginx
```

Key settings included in `deploy/nginx.conf.example`:
- `proxy_http_version 1.1` + `Upgrade` / `Connection` headers for `/v4/listen` WebSockets.
- `proxy_set_header Host $host`, `X-Forwarded-Proto $scheme`, and `X-Forwarded-Host $host` so rewritten storage URLs emit `https://`.
- `proxy_buffering off` and `proxy_request_buffering off` for SSE streaming and large uploads.
- `client_max_body_size 256m` and `proxy_read_timeout 3600s` for long live sessions and offline syncs.

---

## Option C: Tailscale Serve (Private HTTPS, Zero Public Ports)

If you only want private access from your own phone and laptop without opening ports `80`/`443` to the internet:

1. Enable HTTPS certificates in your Tailscale admin console (DNS -> Enable HTTPS).
2. Find your host's MagicDNS hostname (`<machine>.<your-tailnet-domain>`) via `tailscale status`.
3. Set `OMI_PUBLIC_URL` in `.env` to that HTTPS origin and restart the stack:

```env
OMI_PUBLIC_URL=https://<machine>.<your-tailnet-domain>
```

```bash
docker compose up -d omi-backend omi-finalizer omi-pusher scheduler
```

4. Publish `http://127.0.0.1:8000` over HTTPS on your tailnet:

```bash
tailscale serve --bg http://127.0.0.1:8000
tailscale serve status
```

Tailscale Serve terminates TLS, forwards WebSockets, and sends `X-Forwarded-Proto: https` automatically while keeping `omi-backend` unreachable from the public internet.

To remove the mapping later:

```bash
tailscale serve reset
```

---

## Verify Your Proxy Setup

Replace `https://omi.example.com` with your `OMI_PUBLIC_URL`:

1. **Health check over HTTPS:**

```bash
curl -fsS https://omi.example.com/v1/health
```

2. **Unsigned storage access fails closed (`401`):**

```bash
curl -sS -o /dev/null -w "%{http_code}\n" \
  https://omi.example.com/_local/storage/speech-profiles/probe/speech_profile.wav
# Expected: 401
```

3. **Auth mode endpoint reachable:**

```bash
curl -fsS https://omi.example.com/v1/auth/mode
```

4. **Point the Android build at your HTTPS URL:**

```bash
./scripts/build-android.sh --api-url https://omi.example.com
```
