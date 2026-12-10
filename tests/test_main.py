"""Tests against an in-memory fake Mealie (httpx.MockTransport); no network."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main

R1 = "0b9d6a4e-6f1c-4c55-9a51-3f3c1f6f0a01"
E1 = "5d0f4a3b-2c1e-4b7a-8e9f-0a1b2c3d4e5f"
U1 = "9a8b7c6d-5e4f-4a3b-9c2d-1e0f9a8b7c6d"
RECIPE = {"id": R1, "name": "Tomato soup", "slug": "tomato-soup"}


class FakeMealie:
    def __init__(self):
        self.posted = []
        self.images = []
        self.last_made = []
        self.media = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path, method = req.url.path, req.method
        if path == "/api/auth/token":
            ok = b"password=secret" in req.content
            return httpx.Response(200, json={"access_token": "tok"}) if ok else httpx.Response(401)
        if req.headers.get("authorization") != "Bearer tok" and not path.startswith("/api/media/"):
            return httpx.Response(401)
        if path == "/api/users/self":
            return httpx.Response(200, json={"id": U1, "fullName": "Sam", "groupSlug": "home"})
        if path == "/api/recipes/timeline/events" and method == "GET":
            assert req.url.params["queryFilter"] == 'eventType="comment"'
            return httpx.Response(200, json={"page": 1, "total_pages": 2, "items": [
                {"id": E1, "recipeId": R1, "userId": U1, "subject": "Sam made this",
                 "eventMessage": "great", "timestamp": "2026-01-01T12:00:00Z", "image": "has image"},
                {"id": "e2", "recipeId": None, "userId": None, "subject": "",
                 "eventMessage": None, "timestamp": "2026-01-01T11:00:00Z", "image": "does not have image"},
            ]})
        if path == "/api/recipes/timeline/events" and method == "POST":
            body = json.loads(req.content)
            self.posted.append(body)
            return httpx.Response(201, json={"id": "e9", "timestamp": body["timestamp"]})
        if path.endswith("/image") and method == "PUT":
            self.images.append(path)
            return httpx.Response(200, json={})
        if path.endswith("/last-made"):
            self.last_made.append(path)
            return httpx.Response(200, json={})
        if path == "/api/recipes":
            return httpx.Response(200, json={"items": [RECIPE]})
        if path.startswith("/api/media/"):
            self.media.append(path)
            # Deliberately hostile type: the proxy must not pass it through.
            return httpx.Response(200, content=b"img", headers={"content-type": "text/html"})
        return httpx.Response(404)


@pytest.fixture(autouse=True)
def fresh_rate_limit():
    main._login_attempts.clear()
    yield
    main._login_attempts.clear()


@pytest.fixture
def fake(monkeypatch):
    f = FakeMealie()
    monkeypatch.setattr(main, "client", httpx.AsyncClient(
        base_url="http://mealie.test", transport=httpx.MockTransport(f)))
    return f


@pytest.fixture
def web(fake):
    return TestClient(main.app)


def login(web):
    r = web.post("/api/login", data={"username": "sam@example.com", "password": "secret"})
    assert r.status_code == 200
    assert "httponly" in r.headers["set-cookie"].lower()


def test_login_rejects_wrong_password(web):
    r = web.post("/api/login", data={"username": "sam@example.com", "password": "nope"})
    assert r.status_code == 401


def test_login_mealie_unreachable_is_502(web, monkeypatch):
    def down(req):
        raise httpx.ConnectError("connection refused", request=req)
    monkeypatch.setattr(main, "client", httpx.AsyncClient(
        base_url="http://mealie.test", transport=httpx.MockTransport(down)))
    r = web.post("/api/login", data={"username": "sam@example.com", "password": "secret"})
    assert r.status_code == 502
    assert r.json() == {"detail": "Can't reach Mealie right now, try again shortly"}
    assert "set-cookie" not in r.headers


def test_feed_requires_login(web):
    assert web.get("/api/feed").status_code == 401


def test_feed_joins_recipes_and_reads_author(web):
    login(web)
    d = web.get("/api/feed").json()
    first, second = d["items"]
    assert first["author"] == "Sam"
    assert first["recipeName"] == "Tomato soup"
    assert first["photo"] == f"/img/event/{R1}/{E1}/original.webp"
    assert second["author"] == "Someone" and second["photo"] is None
    assert d["hasMore"] is True


def test_cook_sends_explicit_timestamp_and_photo(web, fake):
    login(web)
    r = web.post("/api/cook", data={"recipe_id": R1, "recipe_slug": "tomato-soup", "message": "yum"},
                 files={"photo": ("p.png", b"\x89PNG", "image/png")})
    assert r.json() == {"ok": True, "id": "e9"}
    (ev,) = fake.posted
    assert ev["subject"] == "Sam made this" and ev["eventType"] == "comment"
    # Mealie fills a missing timestamp with its process start time, so one is always sent.
    assert ev["timestamp"].endswith("Z")
    assert fake.images == ["/api/recipes/timeline/events/e9/image"]
    assert fake.last_made == ["/api/recipes/tomato-soup/last-made"]


def test_image_proxy_and_spa(web):
    assert web.get(f"/img/user/{U1}").content == b"img"
    assert "Cookfeed" in web.get("/some/deep/link").text
    assert web.get("/healthz").json() == {"ok": True}


# ---- C3: /api/cook checks the session first and caps the photo size ----

def multipart(fields: dict, photo: bytes | None, boundary="xYzBoundary") -> bytes:
    out = b""
    for k, v in fields.items():
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n"
                f"{v}\r\n").encode()
    if photo is not None:
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; "
                f"filename=\"p.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n").encode()
        out += photo + b"\r\n"
    return out + f"--{boundary}--\r\n".encode()


MP = {"content-type": "multipart/form-data; boundary=xYzBoundary"}


def test_cook_rejects_anonymous_before_reading_body(web, fake):
    # Garbage body: if the form were parsed first this would be a 400/422.
    r = web.post("/api/cook", content=b"not multipart at all", headers=MP)
    assert r.status_code == 401
    web.cookies.set("cf_token", "expired")
    r = web.post("/api/cook", content=b"not multipart at all", headers=MP)
    assert r.status_code == 401
    assert fake.posted == [] and fake.images == []


def test_cook_photo_too_large_by_content_length(web, fake, monkeypatch):
    monkeypatch.setattr(main, "MAX_PHOTO_BYTES", 1000)
    login(web)
    r = web.post("/api/cook", data={"recipe_id": R1},
                 files={"photo": ("p.jpg", b"x" * 200_000, "image/jpeg")})
    assert r.status_code == 413
    assert fake.posted == [] and fake.images == []


def test_cook_photo_too_large_while_streaming(web, fake, monkeypatch):
    """No Content-Length (chunked): the cap must trip mid-stream."""
    monkeypatch.setattr(main, "MAX_PHOTO_BYTES", 1000)
    login(web)
    sent = []
    payload = multipart({"recipe_id": R1}, b"x" * 400_000)

    def chunks():
        for i in range(0, len(payload), 8192):
            sent.append(i)
            yield payload[i:i + 8192]

    r = web.post("/api/cook", content=chunks(), headers=MP)
    assert "content-length" not in {k.lower() for k in r.request.headers}
    assert r.status_code == 413
    assert fake.posted == [] and fake.images == []


def test_cook_photo_just_over_cap_is_refused(web, fake, monkeypatch):
    # Within the framing allowance but over the photo cap itself.
    monkeypatch.setattr(main, "MAX_PHOTO_BYTES", 1000)
    login(web)
    r = web.post("/api/cook", data={"recipe_id": R1},
                 files={"photo": ("p.jpg", b"x" * 1001, "image/jpeg")})
    assert r.status_code == 413
    assert fake.posted == []


def test_cook_photo_at_cap_is_accepted(web, fake, monkeypatch):
    monkeypatch.setattr(main, "MAX_PHOTO_BYTES", 1000)
    login(web)
    r = web.post("/api/cook", data={"recipe_id": R1},
                 files={"photo": ("p.jpg", b"x" * 1000, "image/jpeg")})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert len(fake.images) == 1


def test_cook_requires_recipe_id(web, fake):
    login(web)
    r = web.post("/api/cook", data={"message": "hi"})
    assert r.status_code == 422
    assert fake.posted == []


# ---- C4: image proxy validation and login rate limit ----

@pytest.mark.parametrize("url", [
    f"/img/event/{R1}/{E1}/profile.webp",           # name not in allowlist
    f"/img/event/{R1}/{E1}/..%2F..%2Fsecret",       # traversal in name
    f"/img/event/..%2F..%2Fusers/{E1}/original.webp",
    f"/img/event/not-a-uuid/{E1}/original.webp",
    f"/img/event/{R1}/x/original.webp",
    "/img/user/..%2F..%2Fapp%2Fconfig",
    "/img/user/u1",
])
def test_image_proxy_rejects_bad_ids_and_names(web, fake, url):
    r = web.get(url)
    # Either a 404 from the proxy or (for encoded slashes that no longer match
    # the route) the SPA shell; never a request to Mealie.
    assert r.status_code == 404 or "Cookfeed" in r.text
    assert not r.headers["content-type"].startswith("image/")
    assert fake.media == []


def test_image_proxy_sets_type_from_allowlist(web, fake):
    for url in (f"/img/event/{R1}/{E1}/original.webp",
                f"/img/event/{R1}/{E1}/min-original.webp",
                f"/img/user/{U1}"):
        r = web.get(url)
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/webp"  # not Mealie's text/html
        assert r.headers["x-content-type-options"] == "nosniff"
    assert fake.media == [
        f"/api/media/recipes/{R1}/images/timeline/{E1}/original.webp",
        f"/api/media/recipes/{R1}/images/timeline/{E1}/min-original.webp",
        f"/api/media/users/{U1}/profile.webp",
    ]


def test_login_rate_limited_per_ip(web, monkeypatch):
    monkeypatch.setattr(main, "LOGIN_MAX_ATTEMPTS", 3)
    for _ in range(3):
        r = web.post("/api/login", data={"username": "a@example.com", "password": "nope"})
        assert r.status_code == 401
    r = web.post("/api/login", data={"username": "a@example.com", "password": "secret"})
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) >= 1
    # A different client IP is unaffected.
    other = TestClient(main.app, client=("10.0.0.9", 5000))
    r = other.post("/api/login", data={"username": "a@example.com", "password": "secret"})
    assert r.status_code == 200


def test_login_rate_limit_window_expires(web, monkeypatch):
    monkeypatch.setattr(main, "LOGIN_MAX_ATTEMPTS", 1)
    clock = [1000.0]
    monkeypatch.setattr(main, "_now", lambda: clock[0])
    assert web.post("/api/login", data={"username": "a", "password": "nope"}).status_code == 401
    assert web.post("/api/login", data={"username": "a", "password": "nope"}).status_code == 429
    clock[0] += main.LOGIN_WINDOW_SECONDS + 1
    assert web.post("/api/login", data={"username": "a", "password": "nope"}).status_code == 401
