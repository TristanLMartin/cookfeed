"""
cookfeed — a mobile-first social feed on top of Mealie.

Mealie already ships a global timeline (/g/{group}/recipes/timeline), so this
app exists for the two things that one doesn't do:
  1. a photo-forward feed instead of a Vuetify timeline rail
  2. a 4-tap "log a cook" path (camera first, no cropper)

Auth is pass-through: the user's own Mealie token is held in an httpOnly
cookie, so the feed shows exactly what that user is allowed to see and posts
are attributed to them.
"""

import os
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import Cookie, FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import UploadFile

# Where this server reaches Mealie (e.g. over a shared Docker network).
MEALIE_URL = os.environ.get("MEALIE_URL", "http://mealie:9000").rstrip("/")
# Where a phone's browser can reach Mealie, for deep links out of the feed.
# Empty disables the links (recipe names are shown as plain text).
MEALIE_PUBLIC_URL = os.environ.get("MEALIE_PUBLIC_URL", "").rstrip("/")
# Set to true when cookfeed is served over HTTPS so the session cookie is
# never sent over plain HTTP.
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "false").lower() in ("1", "true", "yes")
COOKIE = "cf_token"
# Largest photo accepted by /api/cook, enforced while the upload streams in.
MAX_PHOTO_BYTES = int(float(os.environ.get("MAX_PHOTO_MB", "15")) * 1024 * 1024)
# Room for the non-photo form fields and multipart framing on top of the photo.
FORM_OVERHEAD_BYTES = 64 * 1024
# Login attempts allowed per client IP per window (successful or not).
LOGIN_MAX_ATTEMPTS = int(os.environ.get("LOGIN_MAX_ATTEMPTS", "10"))
LOGIN_WINDOW_SECONDS = int(os.environ.get("LOGIN_WINDOW_SECONDS", "300"))
STATIC = Path(__file__).parent / "static"

app = FastAPI(title="cookfeed", docs_url=None, redoc_url=None)
client = httpx.AsyncClient(base_url=MEALIE_URL, timeout=30.0)


def auth(token: str | None) -> dict:
    if not token:
        raise HTTPException(401, "not logged in")
    return {"Authorization": f"Bearer {token}"}


# client IP -> monotonic times of recent login attempts. In-memory and
# per-process, which is enough for a single small container.
_login_attempts: dict[str, deque] = {}
_now = time.monotonic


def _login_allowed(ip: str) -> int:
    """Record an attempt; return 0 if allowed, else seconds until retry."""
    now = _now()
    cutoff = now - LOGIN_WINDOW_SECONDS
    if len(_login_attempts) > 10_000:  # bound memory under a spray of IPs
        for k in [k for k, q in _login_attempts.items() if not q or q[-1] < cutoff]:
            del _login_attempts[k]
    q = _login_attempts.setdefault(ip, deque())
    while q and q[0] < cutoff:
        q.popleft()
    if len(q) >= LOGIN_MAX_ATTEMPTS:
        return max(1, int(q[0] - cutoff) + 1)
    q.append(now)
    return 0


@app.post("/api/login")
async def login(request: Request, username: str = Form(...), password: str = Form(...)):
    retry = _login_allowed(request.client.host if request.client else "unknown")
    if retry:
        raise HTTPException(
            429, "Too many sign-in attempts, try again later",
            headers={"Retry-After": str(retry)},
        )
    try:
        r = await client.post(
            "/api/auth/token",
            data={"username": username, "password": password},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    except httpx.RequestError:
        # DNS failure, refused connection, timeout: Mealie is down or
        # MEALIE_URL is wrong. That is not the user's password, so say so.
        return JSONResponse(
            {"detail": "Can't reach Mealie right now, try again shortly"},
            status_code=502,
        )
    if r.status_code != 200:
        raise HTTPException(401, "Wrong email or password")
    token = r.json()["access_token"]
    resp = JSONResponse({"ok": True})
    # Mealie's own tokens default to 48h; match that rather than inventing a
    # separate session lifetime we'd have to keep in sync.
    resp.set_cookie(
        COOKIE,
        token,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=48 * 3600,
        path="/",
    )
    return resp


@app.post("/api/logout")
async def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


@app.get("/api/me")
async def me(cf_token: str | None = Cookie(None)):
    r = await client.get("/api/users/self", headers=auth(cf_token))
    if r.status_code != 200:
        raise HTTPException(401, "session expired")
    u = r.json()
    return {
        "id": u["id"],
        "name": u.get("fullName") or u.get("username"),
        "groupSlug": u.get("groupSlug"),
        "mealieUrl": MEALIE_PUBLIC_URL,
    }


@app.get("/api/feed")
async def feed(page: int = 1, per_page: int = 20, cf_token: str | None = Cookie(None)):
    """Timeline events across every recipe, newest first, joined to recipes.

    Only `comment` events are shown: recipe creation and mealplan scheduling
    also land on the timeline as `system`/`info` events and would otherwise
    bury the actual cooks.
    """
    h = auth(cf_token)
    r = await client.get(
        "/api/recipes/timeline/events",
        headers=h,
        params={
            "page": page,
            "perPage": per_page,
            "orderBy": "timestamp",
            "orderDirection": "desc",
            "queryFilter": 'eventType="comment"',
        },
    )
    if r.status_code == 401:
        raise HTTPException(401, "session expired")
    r.raise_for_status()
    data = r.json()
    events = data.get("items", [])

    # One batched lookup for every recipe on the page rather than N requests.
    recipes: dict[str, dict] = {}
    ids = sorted({e["recipeId"] for e in events if e.get("recipeId")})
    if ids:
        quoted = ",".join(f'"{i}"' for i in ids)
        rr = await client.get(
            "/api/recipes",
            headers=h,
            params={"queryFilter": f"id IN [{quoted}]", "perPage": len(ids)},
        )
        if rr.status_code == 200:
            for rec in rr.json().get("items", []):
                recipes[rec["id"]] = rec

    items = []
    for e in events:
        rec = recipes.get(e.get("recipeId")) or {}
        items.append(
            {
                "id": e["id"],
                "author": _author(e),
                "userId": e.get("userId"),
                "message": e.get("eventMessage") or "",
                "timestamp": e.get("timestamp"),
                "hasImage": e.get("image") == "has image",
                "photo": (
                    f"/img/event/{e['recipeId']}/{e['id']}/original.webp"
                    if e.get("image") == "has image"
                    else None
                ),
                "avatar": f"/img/user/{e['userId']}" if e.get("userId") else None,
                "recipeName": rec.get("name"),
                "recipeSlug": rec.get("slug"),
            }
        )

    return {
        "items": items,
        "page": data.get("page", page),
        "hasMore": page < (data.get("total_pages") or 0),
        "mealieUrl": MEALIE_PUBLIC_URL,
    }


def _author(event: dict) -> str:
    """Author name, taken from the event subject.

    Non-admin users get 404 from /api/users/{id} and only see their own
    household via /api/households/members, so the author cannot be looked up.
    Mealie sidesteps this by baking the name into the subject at write time
    ("Sam made this"), which is what we read back here.
    """
    subject = (event.get("subject") or "").strip()
    if subject.lower().endswith(" made this"):
        return subject[: -len(" made this")]
    return subject or "Someone"


@app.get("/api/recipes")
async def recipes(q: str = "", cf_token: str | None = Cookie(None)):
    """Recipe picker. With no query, most-recently-cooked first — for the
    common case of cooking something the group already makes."""
    h = auth(cf_token)
    params: dict = {"perPage": 30}
    if q:
        params["search"] = q
    else:
        params["orderBy"] = "last_made"
        params["orderDirection"] = "desc"
    r = await client.get("/api/recipes", headers=h, params=params)
    r.raise_for_status()
    return {
        "items": [
            {"id": x["id"], "name": x["name"], "slug": x["slug"]}
            for x in r.json().get("items", [])
        ]
    }


class _BodyTooLarge(Exception):
    pass


async def _read_cook_form(request: Request):
    """Parse the multipart body, refusing it once it grows past the cap.

    The byte count is enforced on the raw stream as it arrives, so an
    oversized (or chunked, length-less) upload is cut off without being
    buffered in full first.
    """
    limit = MAX_PHOTO_BYTES + FORM_OVERHEAD_BYTES
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, "photo too large")

    seen = 0

    async def receive():
        nonlocal seen
        message = await request.receive()
        if message["type"] == "http.request":
            seen += len(message.get("body", b""))
            if seen > limit:
                raise _BodyTooLarge
        return message

    try:
        form = await Request(request.scope, receive).form(max_files=1, max_fields=10)
    except _BodyTooLarge:
        raise HTTPException(413, "photo too large") from None
    photo = form.get("photo")
    if isinstance(photo, UploadFile) and (photo.size or 0) > MAX_PHOTO_BYTES:
        await form.close()
        raise HTTPException(413, "photo too large")
    return form


@app.post("/api/cook")
async def cook(request: Request, cf_token: str | None = Cookie(None)):
    """Log a cook: timeline event, then photo, then bump last-made.

    Mirrors what Mealie's own "I Made This" dialog does, minus the cropper.
    Form fields: recipe_id (required), recipe_slug, message, photo (file).
    """
    # Check the session with Mealie before touching the (possibly large)
    # request body, so anonymous clients can't make us parse uploads.
    h = auth(cf_token)
    who = (await me(cf_token))["name"]

    form = await _read_cook_form(request)
    try:
        return await _post_cook(form, h, who)
    finally:
        await form.close()


async def _post_cook(form, h: dict, who: str) -> dict:
    recipe_id = form.get("recipe_id")
    if not isinstance(recipe_id, str) or not recipe_id:
        raise HTTPException(422, "recipe_id is required")
    recipe_slug = form.get("recipe_slug") or ""
    message = form.get("message") or ""
    photo = form.get("photo")
    if not isinstance(recipe_slug, str) or not isinstance(message, str):
        raise HTTPException(422, "bad form field")
    if not isinstance(photo, UploadFile):
        photo = None

    # Always send an explicit timestamp. Mealie fills a missing one with its
    # process start time (the field default is computed once, at import), so
    # posts without it all share one date and the feed stops advancing. Its
    # own UI always sends a date.
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    r = await client.post(
        "/api/recipes/timeline/events",
        headers=h,
        json={
            "recipeId": recipe_id,
            "subject": f"{who} made this",
            "eventType": "comment",
            "eventMessage": message,
            "timestamp": now,
        },
    )
    if r.status_code not in (200, 201):
        raise HTTPException(r.status_code, f"could not post: {r.text[:200]}")
    event = r.json()

    if photo is not None:
        blob = await photo.read()
        if blob:
            ext = (photo.filename or "photo.jpg").rsplit(".", 1)[-1].lower()
            if ext not in ("jpg", "jpeg", "png", "webp"):
                ext = "jpg"
            ir = await client.put(
                f"/api/recipes/timeline/events/{event['id']}/image",
                headers=h,
                files={
                    "image": (
                        f"photo.{ext}",
                        blob,
                        photo.content_type or "image/jpeg",
                    )
                },
                data={"extension": ext},
            )
            if ir.status_code not in (200, 201):
                # The post itself succeeded; surface it rather than 500ing.
                return {"ok": True, "id": event["id"], "warning": "photo failed"}

    if recipe_slug:
        await client.patch(
            f"/api/recipes/{recipe_slug}/last-made",
            headers=h,
            json={"timestamp": event["timestamp"]},
        )

    return {"ok": True, "id": event["id"]}


# The only media files cookfeed proxies, with the Content-Type it serves them
# as. Mealie's own response type is never passed through.
EVENT_IMAGES = {
    "original.webp": "image/webp",
    "min-original.webp": "image/webp",
    "tiny-original.webp": "image/webp",
}


def _uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise HTTPException(404, "not found") from None


async def _proxy(path: str, media_type: str):
    """Mealie serves media unauthenticated, but proxying keeps the phone
    talking to a single origin (and means Mealie needn't be exposed)."""
    r = await client.get(path)
    if r.status_code != 200:
        raise HTTPException(404, "not found")
    return StreamingResponse(
        iter([r.content]),
        media_type=media_type,
        headers={
            "Cache-Control": "public, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/img/event/{recipe_id}/{event_id}/{name}")
async def img_event(recipe_id: str, event_id: str, name: str):
    if name not in EVENT_IMAGES:
        raise HTTPException(404, "not found")
    rid, eid = _uuid(recipe_id), _uuid(event_id)
    return await _proxy(
        f"/api/media/recipes/{rid}/images/timeline/{eid}/{name}", EVENT_IMAGES[name]
    )


@app.get("/img/user/{user_id}")
async def img_user(user_id: str):
    return await _proxy(f"/api/media/users/{_uuid(user_id)}/profile.webp", "image/webp")


@app.get("/healthz")
async def healthz():
    return {"ok": True}


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/{full_path:path}")
async def spa(full_path: str, response: Response):
    return FileResponse(STATIC / "index.html")
