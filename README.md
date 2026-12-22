# MIRU-SERVER

A small, self-hosted sync server for [MIRU](https://github.com/z3lc/MIRU). It uses Python and SQLite, with a simple web dashboard. No separate database or frontend build is required.

## Configure and run

Before starting the server, create a long random first-run setup token:

```sh
openssl rand -hex 32
```

Create a `.env` file beside `docker-compose.yml`:

```dotenv
MIRU_SETUP_TOKEN=paste-the-random-token-here
MIRU_PUBLIC_URL=https://miru.example.com
```

Set `MIRU_PUBLIC_URL` to the exact base address clients should use. It is used for pairing links, QR codes and the server address returned to MIRU. Pairing is deliberately disabled until this URL is configured. Use HTTPS for internet-facing deployments. HTTP is supported only when you deliberately configure a trusted private-network endpoint, such as a LAN or Tailscale address. If your reverse proxy uses a URL prefix, configure it to strip that prefix before forwarding requests to MIRU-SERVER.

Build and start with Docker Compose:

```sh
docker compose up -d --build
```

Open your configured URL. On first visit, enter the setup token and create an administrator username and password. The setup token prevents someone else reaching the server first from claiming the administrator account. Once the account exists, first-run setup is permanently closed.

Keep the `.env` file private and do not commit it. Keep the persistent data directory backed up. The included Compose file maps storage to `/DATA/AppData/MIRU-SERVER`; change the host path if you prefer another location.

## Connect MIRU

1. Sign in to the dashboard and choose **Pair device**.
2. In MIRU, open **Settings → MIRU Server** and enter your server address.
3. Scan the QR code where supported, or enter the eight-digit pairing code.

Pairing codes expire after ten minutes and can only be used once. Devices can be unpaired from either the dashboard or MIRU. Unpairing revokes that device's credential but does not delete shared sync data or history.

## What syncs

MIRU synchronises:

- App preferences.
- Favourite membership and favourite post metadata.
- Saved post metadata.
- Followed artists.
- Recent search history.
- Open search tabs, including each tab's query, selected tags, provider, current page, and active tab.
- Deletions, which are shared with other devices.

Downloaded files, download history, provider credentials and image data are not synced.

## How sync works

The server is the shared source of truth. MIRU clients upload changes to it and retrieve changes made by other paired devices. The server assigns each change a revision, so clients can catch up from their last sync.

Separate favourite and saved-post records are combined across devices. If the same record is changed in more than one place, the latest accepted server revision wins. Preference changes, search history, and the tab workspace use the same latest-revision rule. The tab workspace is synced as one document, so the most recently accepted tab-workspace update replaces the previous workspace on other devices.

The server stores sync metadata and change history in SQLite. **Image files never leave the clients:** they stay in each MIRU client's encrypted local vault. The server does not store, proxy or back up image files.

Change history is append-only so devices that have been offline can still catch up. Sync responses are paginated and capped at 4 MiB per response. History is not automatically pruned: safely compacting it requires client cursor acknowledgements so an offline device never silently misses changes. Back up the database and monitor its disk usage.

## Security

- Initial administrator creation requires the private `MIRU_SETUP_TOKEN`; setup is closed after the first account is created.
- Administrator passwords use salted scrypt hashes. Session tokens and device tokens are stored as hashes.
- Setup, login and pairing attempts are rate-limited. HTTP request concurrency, request bodies and sync response sizes are bounded.
- The dashboard uses a nonce-based Content Security Policy and browser security headers. The application omits URL paths from its own access logs so one-time pairing codes are not recorded there. Reverse proxies may log full request URLs by default, so configure your proxy to redact query strings or omit access logging for the pairing route.
- Pairing requires an explicit canonical `MIRU_PUBLIC_URL`. Use HTTPS through a trusted reverse proxy for internet-facing deployments, or keep the service on a trusted private network such as Tailscale. Plain HTTP exposes credentials and sync tokens to anyone able to observe that network traffic, so never expose the HTTP port directly to the public internet.
- Sync metadata is stored as readable JSON and is **not end-to-end encrypted**. Anyone with database access can read it.

The server is lightweight and typically uses around **40 MB of RAM at the high end**, depending on runtime and activity.

## Development and tests

Run the integration suite with:

```sh
python -m unittest discover -s tests -v
```

The tests exercise administrator setup/login, pairing, device authentication, sync, response limits and browser security headers.

## License

MIRU-SERVER's server implementation is released under the [0BSD license](LICENSE). You may use, modify, redistribute and incorporate it into your own server projects, including commercial or proprietary projects. The MIRU client is a separate project and remains licensed under PolyForm Noncommercial 1.0.0.
