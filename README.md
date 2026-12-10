# cookfeed

A small mobile-first web app (PWA) that turns a [Mealie](https://github.com/mealie-recipes/mealie)
recipe server into a social cooking feed: scroll a photo-forward timeline of
what everyone in your Mealie group cooked, and log your own cook in four taps
from a phone in the kitchen (camera → shutter → recipe → post).

## Why

Mealie already has a cross-recipe timeline, but its "I Made This" flow takes
around eight interactions including an image cropper, which is a lot with messy
hands. cookfeed keeps Mealie as the single source of truth and adds only:

1. a photo-first feed instead of a timeline rail, and
2. a camera-first "log a cook" path with no cropper.

It does not fork or modify Mealie and keeps no database of its own.

## How it works

- **Backend:** [FastAPI](https://fastapi.tiangolo.com/) (`app/main.py`) talking
  to Mealie's REST API with [httpx](https://www.python-httpx.org/).
- **Frontend:** plain HTML/CSS/JavaScript in `app/static/`, installable as a PWA
  with a service worker that caches the app shell (the feed itself is always
  fetched live).
- **Auth is pass-through.** Users sign in with their own Mealie account; the
  Mealie token is stored in an httpOnly cookie, so the feed shows exactly what
  that user may see and posts are attributed to them. cookfeed holds no secrets.
- **Feed:** `GET /api/recipes/timeline/events` filtered to `eventType="comment"`
  (what Mealie's own "I Made This" writes; recipe creation and meal plans create
  `system`/`info` events that would bury the cooks), joined to recipe names with
  one batched `id IN [...]` query per page.
- **Author names** are read from the event subject (`"<name> made this"`), as
  Mealie does itself, because non-admin users cannot look up other users.
- **Posting** creates the timeline event, uploads the photo and bumps the
  recipe's last-made date, mirroring Mealie's own dialog. The timestamp is sent
  explicitly: Mealie's server-side default for it is evaluated once at start-up,
  so clients that omit it stamp every post with the server's boot time.
- **Images** are proxied through cookfeed so the phone only talks to one origin
  and Mealie itself need not be exposed.

Tested with Mealie v3.x.

## Quick start (Docker Compose)

Run cookfeed on the same Docker host as Mealie:

1. `cp .env.example .env`
2. Set `MEALIE_NETWORK` to the Docker network Mealie's container is on
   (`docker network ls`; for a Compose project named `mealie` it is usually
   `mealie_default`) and `MEALIE_URL` to Mealie's container name and internal
   port (default `http://mealie:9000`).
3. Set `MEALIE_PUBLIC_URL` to the address phones use for Mealie (for
   "open recipe" links), or leave it empty.
4. Decide how phones reach cookfeed. By default the port is published on
   `127.0.0.1` only, so it is reachable from the Docker host itself (for a
   reverse proxy running there) but not from other machines. Either set
   `COOKFEED_BIND=0.0.0.0` (every interface) or the host's LAN IP in `.env`,
   or keep the default and point a reverse proxy on the host at
   `127.0.0.1:8000`.
5. `docker compose up -d --build`
6. Open cookfeed on a phone (`http://<docker-host>:8000` if you set
   `COOKFEED_BIND`, otherwise your reverse proxy's address), sign in with a
   Mealie account and "Add to Home Screen".

Everyone who should see each other's cooks must be in the same Mealie **group**
(timeline events are group-scoped).

The phone camera input needs a secure context on some browsers, so for use
outside your own network put cookfeed behind an HTTPS reverse proxy and set
`COOKIE_SECURE=true`.

Without Docker: `pip install -r requirements.txt` and
`MEALIE_URL=http://localhost:9000 uvicorn app.main:app --port 8000`.

## Configuration

All settings are environment variables (read from `.env` by Compose).

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `MEALIE_URL` | no | `http://mealie:9000` | Where the cookfeed server reaches Mealie's API |
| `MEALIE_PUBLIC_URL` | no | empty | Mealie address used for recipe links opened in the phone's browser (e.g. `https://mealie.example.com`); empty disables links |
| `MEALIE_NETWORK` | Compose only | `mealie_default` | External Docker network shared with Mealie |
| `COOKFEED_BIND` | Compose only | `127.0.0.1` | Host address the port is published on; `0.0.0.0` for every interface, or one LAN IP |
| `COOKFEED_PORT` | Compose only | `8000` | Host port to publish cookfeed on |
| `COOKIE_SECURE` | no | `false` | Mark the session cookie `Secure`; set `true` when served over HTTPS |
| `MAX_PHOTO_MB` | no | `15` | Largest photo accepted per post; bigger uploads are cut off while streaming with `413` |
| `LOGIN_MAX_ATTEMPTS` | no | `10` | Sign-in attempts allowed per client IP per window; further attempts get `429` |
| `LOGIN_WINDOW_SECONDS` | no | `300` | Length of that sign-in window |
| `FORWARDED_ALLOW_IPS` | no | `127.0.0.1` | Reverse proxy IPs trusted for `X-Forwarded-For` (uvicorn); set to your proxy so the sign-in limit sees real client IPs |

Sessions last 48 hours, matching Mealie's default token lifetime.

## Tests

The tests run against an in-memory fake of Mealie's API (no network):

```sh
pip install -r requirements-dev.txt
python -m pytest tests
```

## Notes

- Mealie serves recipe and user media without authentication; cookfeed's image
  proxy inherits that, so anyone who can reach cookfeed can load a photo whose
  URL they know. The proxy only accepts UUID ids and a fixed list of file
  names, and serves them as `image/webp` whatever Mealie says.
- `/api/cook` checks the session with Mealie before it reads the upload.
- The sign-in limit is kept in memory, per container; it resets on restart.
- Mealie's API field names are camelCase and can change between major
  versions; the calls used are all in `app/main.py`.

## License

MIT (see [LICENSE](LICENSE)). Mealie is a separate project under its own
license.
