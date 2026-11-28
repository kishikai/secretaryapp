"""Request bodies are size-limited before routing, so signed-out callers can't make the server
buffer large bodies before the auth check answers (SECURITY-AUDIT.md, finding 1)."""
import asyncio

import pytest

from app import auth
from app.main import MAX_UPLOAD_BYTES, create_app

from conftest import signed_in_client

MIB = 1024 * 1024
CHUNK = 64 * 1024


def drive(app, method, path, headers=(), body_size=0, content_length=True, prefix=b""):
    """Send a request straight to the ASGI app, streaming the body in 64 KiB chunks.

    The body is `prefix` followed by filler bytes, `body_size` bytes in total.

    Returns (status, response headers, body bytes the app pulled before it started answering).
    """
    state = {"sent": 0, "consumed": None, "status": None, "headers": {}}

    async def run():
        done = asyncio.Event()

        async def receive():
            if state["sent"] < body_size:
                start = state["sent"]
                n = min(CHUNK, body_size - start)
                state["sent"] += n
                data = (prefix[start:start + n] + b"x" * n)[:n]
                return {"type": "http.request", "body": data, "more_body": state["sent"] < body_size}
            if body_size == 0 and state["sent"] == 0:
                state["sent"] = -1
                return {"type": "http.request", "body": b"", "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                state["status"] = message["status"]
                state["consumed"] = max(state["sent"], 0)
                state["headers"] = {k.decode().lower(): v.decode() for k, v in message["headers"]}
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                done.set()

        raw = [(k.lower().encode(), v.encode()) for k, v in headers]
        if content_length and body_size:
            raw.append((b"content-length", str(body_size).encode()))
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
            "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
            "headers": raw, "client": ("198.51.100.7", 5000), "server": ("testserver", 80), "app": app,
        }
        await app(scope, receive, send)

    asyncio.run(run())
    return state["status"], state["headers"], state["consumed"]


JSON = ("content-type", "application/json")
MULTIPART = ("content-type", "multipart/form-data; boundary=b0undary")
FILE_PART = (b'--b0undary\r\nContent-Disposition: form-data; name="file"; filename="a.png"\r\n'
             b"Content-Type: image/png\r\n\r\n")
CSRF = (auth.CSRF_HEADER, auth.CSRF_VALUE)


@pytest.fixture
def app(tmp_path):
    return create_app(str(tmp_path / "test.db"))


def session_headers(tmp_path):
    """A secretary session cookie for the same database `app` uses."""
    client = signed_in_client(str(tmp_path / "test.db"))
    return [("cookie", f"{auth.SESSION_COOKIE}={client.cookies[auth.SESSION_COOKIE]}"), CSRF]


def test_signed_out_oversized_content_length_is_refused_before_reading(app):
    status, headers, consumed = drive(app, "POST", "/members", [JSON, CSRF], 2 * MIB)
    assert status == 413
    assert consumed == 0
    assert headers["x-content-type-options"] == "nosniff"  # 413s still get the security headers


@pytest.mark.parametrize("path", ["/members", "/events"])
def test_signed_out_chunked_json_stops_at_the_small_limit(app, path):
    status, _, consumed = drive(app, "POST", path, [JSON, CSRF], 20 * MIB, content_length=False)
    assert status == 413
    assert consumed <= 64 * 1024 + CHUNK


@pytest.mark.parametrize("path", ["/ocr/screenshots", "/members/import/preview"])
def test_signed_out_chunked_upload_stops_at_the_small_limit(app, path):
    status, _, consumed = drive(app, "POST", path, [MULTIPART, CSRF], 20 * MIB, content_length=False,
                                prefix=FILE_PART)
    assert status == 413
    assert consumed <= 64 * 1024 + CHUNK


def test_sign_in_body_is_capped(app):
    status, _, consumed = drive(app, "POST", "/auth/login", [JSON, CSRF], 1 * MIB, content_length=False)
    assert status == 413
    assert consumed <= 64 * 1024 + CHUNK


def test_small_signed_out_request_still_gets_401(app):
    body = b'{"full_name": "A"}'
    status, _, _ = drive(app, "POST", "/members", [JSON, CSRF], len(body), prefix=body)
    assert status == 401


def test_get_requests_are_untouched(app):
    status, _, _ = drive(app, "GET", "/members")
    assert status == 401


def test_signed_in_json_is_capped_at_one_mib(app, tmp_path):
    headers = session_headers(tmp_path)
    status, _, consumed = drive(app, "POST", "/members", [JSON, *headers], 2 * MIB, content_length=False)
    assert status == 413
    assert consumed <= MIB + CHUNK


def test_signed_in_keyed_post_over_limit_is_413_not_500(app, tmp_path):
    headers = [JSON, ("idempotency-key", "abc123"), *session_headers(tmp_path)]
    status, _, _ = drive(app, "POST", "/members", headers, 2 * MIB, content_length=False)
    assert status == 413


def test_signed_in_upload_routes_keep_the_10_mb_allowance(app, tmp_path):
    headers = [MULTIPART, *session_headers(tmp_path)]
    # A 5 MiB file part with no closing boundary: the route reads all of it, then refuses the form.
    status, _, consumed = drive(app, "POST", "/ocr/screenshots", headers, 5 * MIB, content_length=False,
                                prefix=FILE_PART)
    assert status != 413
    assert consumed == 5 * MIB
    status, _, _ = drive(app, "POST", "/ocr/screenshots", headers, MAX_UPLOAD_BYTES + 128 * 1024)
    assert status == 413


def test_large_import_still_works(tmp_path):
    client = signed_in_client(str(tmp_path / "test.db"))
    rows = "".join(f"Member {i},m{i}@example.org,{'n' * 900}\n" for i in range(5000))
    csv_text = "full_name,email,notes\n" + rows
    assert len(csv_text) > 4 * MIB
    preview = client.post("/members/import/preview", files={"file": ("m.csv", csv_text.encode(), "text/csv")})
    assert preview.status_code == 200, preview.text
    confirm_rows = [{"action": "create", "data": row["data"]} for row in preview.json()["rows"]]
    confirm = client.post("/members/import/confirm", json={"rows": confirm_rows})
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["created"] == 5000
