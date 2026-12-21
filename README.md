# MIRU-SERVER

A tiny self-hosted sync service for MIRU. It is deliberately separate from the MIRU client and uses Python's standard library, SQLite and a small QR-code encoder. The dashboard is plain HTML/CSS/JavaScript with no frontend framework or build step.

## Docker deployment

The included Compose file is preconfigured for the Raspberry Pi and stores all persistent data in:

`/DATA/AppData/MIRU-SERVER`

Build and start:

```sh
docker compose up -d --build
docker compose logs -f miru-server
```

Open `http://PI_ADDRESS:8787`. On first startup, the console prints **FIRST RUN ADMIN TOKEN**. Copy it into the dashboard's Administrator access field. The token is also stored in the SQLite database and survives restarts. Keep it private.

To change the port, edit the host side of the Compose mapping, for example `"8788:8787"`. The service listens on 8787 inside the container.

## Pairing

1. Open the dashboard and enter the admin token.
2. Select **Add device**.
3. Enter the displayed eight-digit code in the MIRU client. The dashboard also displays a QR code containing a pairing URL.
4. Pairing codes expire after ten minutes and can only be used once.
5. Each paired client receives a unique bearer token. Revoke devices individually from the dashboard.

The QR URL is useful for a future client-side pairing screen; the initial server API supports code-based pairing directly.

## API v1

- `GET /api/v1/health` — health, version, port, current revision and connected device count.
- `POST /api/v1/admin/pairings` — create a one-time pairing code. Admin bearer token required.
- `GET /api/v1/admin/pairings/{code}` — retrieve pairing URL and QR SVG. Admin bearer token required.
- `GET /api/v1/admin/devices` — list devices. Admin bearer token required.
- `DELETE /api/v1/admin/devices/{deviceId}` — revoke a device. Admin bearer token required.
- `POST /api/v1/pair` — claim a pairing code with `{"code":"12345678","deviceName":"My phone"}`; returns a device token.
- `GET /api/v1/sync?since={revision}` — fetch changes after a cursor. Device bearer token required.
- `POST /api/v1/sync` — submit up to 500 changes. Device bearer token required.

A sync change has this shape:

```json
{"namespace":"miru","key":"miru-followed-artists","value":["artist_one"],"deleted":false}
```

Each accepted change receives a monotonically increasing server revision. A deletion is represented by `"deleted":true`. Values are JSON and individual values are limited to 1 MiB. The sync API is intentionally generic so the MIRU client can map its existing localStorage keys without coupling the server to a particular client release.

## Networking and security

Prefer exposing the service only on your LAN or Tailscale network. Do not forward port 8787 directly to the public internet. For remote access, use Tailscale or put it behind a trusted HTTPS reverse proxy. The service itself currently speaks HTTP; bearer tokens must not cross an untrusted network in plaintext.

The admin token grants full device-management access. Back up the SQLite database and keep the volume private. Revoking a device invalidates its token immediately.

## Resource footprint

No Node.js runtime, frontend framework, Redis, PostgreSQL or separate database container. The application is a single Python process with SQLite on disk. Actual RAM use depends on Python/runtime and request load; measure it on the Pi after deployment.

## Current scope

This is the first server foundation: dashboard, persistent database, pairing, per-device credentials, device revocation and generic revisioned sync storage. Client-side MIRU integration, conflict policy, state migration and encrypted end-to-end sync are intentionally separate follow-up work. The server does not yet synchronise an existing MIRU installation by itself.
