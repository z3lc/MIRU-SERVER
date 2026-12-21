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

Open `http://PI_ADDRESS:8787`. On first startup, the dashboard prompts you to create your own administrator username and password. This account is stored in the persistent SQLite database. The old generated admin token is retired automatically during upgrade; your paired devices and sync data are preserved.

To change the port, edit the host side of the Compose mapping, for example `"8788:8787"`. The service listens on 8787 inside the container.

## Administrator account

1. On first startup, open the dashboard and create your administrator username and password.
2. On later visits, sign in with those credentials. The dashboard keeps a 30-day session in that browser.
3. The old generated admin token is deleted during upgrade; your paired devices and sync data are preserved.

## Pairing

1. Sign in to the dashboard.
2. Select **Add device**.
3. Enter the displayed eight-digit code in the MIRU client. The dashboard also displays a QR code containing a pairing URL.
4. Pairing codes expire after ten minutes and can only be used once.
5. Each paired client receives a unique bearer token. Unpair devices individually from the dashboard or from MIRU's Settings → MIRU Server page.

In MIRU, open **Settings → MIRU Server**, enter this server address, then scan the QR code where the platform WebView supports QR detection or type the eight-digit code manually.

## API v1

- `GET /api/v1/health` — health, version, port, current revision and connected device count.
- `GET /api/v1/auth/status` — whether the administrator account has been configured.
- `POST /api/v1/admin/setup` — create the first administrator account; available only before setup.
- `POST /api/v1/admin/login` — exchange administrator credentials for a 30-day dashboard session.
- `POST /api/v1/admin/logout` — revoke the current dashboard session.
- `POST /api/v1/admin/pairings` — create a one-time pairing code. Administrator login required.
- `GET /api/v1/admin/pairings/{code}` — retrieve pairing URL and QR PNG data. Administrator login required.
- `GET /api/v1/admin/devices` — list devices. Administrator login required.
- `DELETE /api/v1/admin/devices/{deviceId}` — unpair/revoke a device. Administrator login required.
- `DELETE /api/v1/device` — unpair the currently authenticated device using its device bearer token.

Client-initiated unpairing contacts the server before removing the local credential. If the server cannot be reached, MIRU reports the failure and keeps the credential so the server-side pairing is not silently left active.
- `POST /api/v1/pair` — claim a pairing code with `{"code":"12345678","deviceName":"My phone"}`; returns a device token.
- `GET /api/v1/sync?since={revision}` — fetch up to 1,000 changes after a cursor. Device bearer token required. The response cursor is the last delivered revision; continue requesting while `hasMore` is true.
- `POST /api/v1/sync` — submit up to 500 changes. Device bearer token required.

A sync change has this shape:

```json
{"namespace":"miru","key":"miru-followed-artists","value":["artist_one"],"deleted":false}
```

Each accepted change receives a monotonically increasing server revision. A deletion is represented by `"deleted":true`. Values are JSON and individual values are limited to 1 MiB. The sync API is intentionally generic so the MIRU client can map its local data without coupling the server to a particular client release.

## Networking and security

Prefer exposing the service only on your LAN or Tailscale network. Do not forward port 8787 directly to the public internet. For remote access, use Tailscale or put it behind a trusted HTTPS reverse proxy. The service itself currently speaks HTTP; bearer tokens must not cross an untrusted network in plaintext.

The administrator account grants full device-management access. Passwords are stored as salted scrypt hashes, not plaintext. Dashboard sessions use random bearer tokens whose hashes are stored in SQLite and expire after 30 days. Back up the SQLite database and keep the volume private. Unpairing a device from MIRU or the dashboard immediately invalidates its token. Unpaired device records are hidden from the active device list, while shared sync state, change history, tombstones and activity history are retained. A newly paired device can still sync the existing shared data.

## Resource footprint

No Node.js runtime, frontend framework, Redis, PostgreSQL or separate database container. The application is a single Python process with SQLite on disk. Actual RAM use depends on Python/runtime and request load; measure it on the Pi after deployment.

## Current scope

MIRU's **Settings → MIRU Server** page pairs a device by QR code (where supported) or eight-digit code. MIRU stores the device token in the operating system keychain, probes server health every 30 seconds and syncs automatically while open and when resumed.

The client currently synchronises:
- Preferences (miru-settings).
- Favourite membership and favourite post metadata.
- Saved post metadata.
- Followed artists.
- Per-item deletions using server tombstones.

Collections are synchronised as individual records, so adding different favourites on separate offline devices does not overwrite the other device's additions. If two devices edit the same record, the latest accepted server revision wins. Preferences are one document, so concurrent preference edits use last-write-wins for that document.

Downloaded files, download history, offline image bytes and provider credentials are not synchronised. Favourite metadata is synced; each device can recreate its own offline image copy.

The server stores sync values as readable JSON in SQLite. It does not provide end-to-end encryption. Use Tailscale or a trusted HTTPS reverse proxy for transport security, and keep the database volume private.
