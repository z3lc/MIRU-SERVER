# MIRU-SERVER

A small, self-hosted sync server for [MIRU](https://github.com/z3lc/MIRU). It uses Python and SQLite, with a simple web dashboard. No separate database or frontend build is required.

## Run it

Build and start with Docker Compose:

```sh
docker compose up -d --build
```

Open `http://your-server:8787`. On first visit, create an administrator username and password. On later visits, sign in to manage your devices.

The included Compose file maps persistent storage to `/DATA/AppData/MIRU-SERVER`. Change the host path in `docker-compose.yml` if you prefer another location. Keep this data directory backed up.

## Connect MIRU

1. Sign in to the dashboard and choose **Pair device**.
2. In MIRU, open **Settings → MIRU Server** and enter your server address.
3. Scan the QR code where supported, or enter the eight-digit pairing code.

Pairing codes expire after ten minutes and can only be used once. Devices can be unpaired from either the dashboard or MIRU.

## What syncs

MIRU synchronises:

- App preferences.
- Favourite membership and favourite post metadata.
- Saved post metadata.
- Followed artists.
- Deletions, which are shared with other devices.

Downloaded files, download history, provider credentials and image data are not synced.

## How sync works

The server is the shared source of truth. MIRU clients upload changes to it and retrieve changes made by other paired devices. The server assigns each change a revision, so clients can catch up from their last sync.

Separate favourite and saved-post records are combined across devices. If the same record is changed in more than one place, the latest accepted server revision wins. Preference changes use the same latest-revision rule.

The server stores sync metadata and change history in SQLite. **Image files never leave the clients:** they stay in each MIRU client's encrypted local vault. The server does not store, proxy or back up image files.

## Footprint and security

The server is lightweight and typically uses around **40 MB of RAM at the high end**, depending on runtime and activity.

Administrator passwords are stored as salted scrypt hashes. Dashboard sessions can be ended with the logout button; this only signs the browser out and does not unpair devices or alter sync data.

Sync metadata is stored as readable JSON and is not end-to-end encrypted. Use HTTPS through a trusted reverse proxy, or keep the service on a trusted LAN or private network such as Tailscale. Do not expose its HTTP port directly to the public internet.
