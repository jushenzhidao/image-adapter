"""X-Script-Ref *policy* as it reaches an HTTP caller.

The store lookup itself is pinned in tests/unit/test_scriptstore.py. What is
covered here is everything that decides whether a resolved script may run and
what the caller sees when it may not: the size cap, the sha256 pin, the digest
allowlist, the sandbox's refusals, and the two headers that no longer exist.

Two deliberate emphases:

* **The removed forms stay removed.** X-Script and X-Script-64 are asserted to
  be refused by name -- a regression that quietly re-accepted either would be
  the 2026-11-10 incident again, and it would look like a passing test suite.
* **Sizes are the file's bytes**, not a header's. The old suite measured the
  unescaped source because the header was always larger; with the source in a
  file there is nothing to unescape, so the file length is the number.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from adapter.settings import Settings

#: The code default for Settings.max_script_bytes. Restated rather than
#: imported: if the default moves, this suite should fail loudly instead of
#: quietly testing the new number on both sides.
SCRIPT_LIMIT = 262144

UPSTREAM_IMAGE = "https://cdn.vendor.test/t.png"


class _Vendor(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def vendor():
    server = HTTPServer(("127.0.0.1", 0), _Vendor)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1/gen"
    server.shutdown()
    server.server_close()


_DEFAULTS = dict(
    environment="dev",
    upstream_allow_private_network=True,
    redis_url="",
    storage_backend="minio",
    minio_endpoint="",
    fal_key="",
    # A local .env must not inject a proxy or a real Logfire token here.
    upstream_proxy_default="",
    logfire_token="",
)


@pytest.fixture
def store_root(tmp_path) -> Path:
    """The overlay root the app under test resolves refs against."""
    root = tmp_path / "overlay"
    (root / "test").mkdir(parents=True)
    return root


@pytest.fixture
def make_client(store_root):
    """A real lifespan whose store is this test's overlay root."""

    @contextlib.contextmanager
    def _make(**overrides):
        from adapter.main import app

        settings = Settings(
            **{**_DEFAULTS, "script_overlay_dirs": str(store_root), **overrides}
        )
        app.state.settings = settings
        try:
            with TestClient(app, raise_server_exceptions=False) as test_client:
                yield test_client
        finally:
            app.state.settings = None

    return _make


def _source() -> str:
    """A transform that produces a well-formed images response."""
    return (
        "async def transform(ctx, payload, phase):\n"
        "    if phase == 'request':\n"
        "        return {'prompt': payload['prompt']}\n"
        "    return {'data': [{'url': '%s'}]}\n" % UPSTREAM_IMAGE
    )


_HEAD = "async def transform(ctx, payload, phase):\n    # "
_TAIL = (
    "\n    if phase == 'request':\n"
    "        return {'prompt': payload['prompt']}\n"
    "    return {'data': [{'url': '%s'}]}\n" % UPSTREAM_IMAGE
)


def _source_of_size(size: int) -> str:
    """The same transform padded with an ASCII comment to an exact byte count."""
    fill = size - len(_HEAD) - len(_TAIL)
    assert fill >= 0, "%d bytes cannot hold the skeleton" % size
    text = _HEAD + "x" * fill + _TAIL
    assert len(text.encode("utf-8")) == size
    return text


def _put(root: Path, name: str, text: str, version: str = "v1") -> str:
    """Writes one script into the overlay root; returns the ref that names it."""
    path = root / "test" / f"{name}@{version}.py"
    path.write_text(text, encoding="utf-8")
    return f"test/{name}@{version}"


def _post(client, vendor: str, ref: str, **extra):
    headers = {
        "X-Upstream-Url": vendor,
        "X-Script-Ref": ref,
        "Content-Type": "application/json",
    }
    headers.update(extra)
    return client.post(
        "/v1/images/generations", headers=headers, json={"prompt": "cat"}
    )


def _code(resp) -> str | None:
    return resp.json()["error"]["code"]


def test_a_resolved_ref_reaches_the_upstream(store_root, make_client, vendor):
    """Baseline: the whole path -- parse, look up, verify, compile, run."""
    ref = _put(store_root, "basic", _source())
    with make_client() as client:
        resp = _post(client, vendor, ref)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"][0]["url"] == UPSTREAM_IMAGE
    assert resp.headers["X-Script-Sha256"]


def test_source_exactly_at_the_limit_is_accepted(store_root, make_client, vendor):
    ref = _put(store_root, "atlimit", _source_of_size(SCRIPT_LIMIT))
    with make_client() as client:
        resp = _post(client, vendor, ref)
    assert resp.status_code == 200, resp.text


def test_source_one_byte_over_the_limit_is_refused(store_root, make_client, vendor):
    ref = _put(store_root, "overlimit", _source_of_size(SCRIPT_LIMIT + 1))
    with make_client() as client:
        resp = _post(client, vendor, ref)
    assert resp.status_code == 400
    assert _code(resp) == "script_too_large"


def test_a_missing_ref_is_refused(make_client, vendor):
    with make_client() as client:
        resp = _post(client, vendor, "test/nobody@v1")
    assert resp.status_code == 400
    assert _code(resp) == "script_not_found"


def test_a_traversing_ref_is_refused_before_the_filesystem(make_client, vendor):
    with make_client() as client:
        resp = _post(client, vendor, "test/../../etc/passwd@v1")
    assert resp.status_code == 400
    assert _code(resp) == "script_source_error"


def test_an_https_ref_is_no_longer_fetched(make_client, vendor):
    """Remote refs are gone. The value now fails the ref grammar rather than
    reaching the network, which is the behaviour that matters: no URL a caller
    supplies can become executable code."""
    with make_client() as client:
        resp = _post(client, vendor, "https://evil.test/payload.py")
    assert resp.status_code == 400
    assert _code(resp) == "script_source_error"


@pytest.mark.parametrize("header", ["X-Script", "X-Script-64"])
def test_the_removed_inline_headers_are_refused_by_name(make_client, vendor, header):
    """Not "ignored", not "no script present": named, with the replacement."""
    headers = {
        "X-Upstream-Url": vendor,
        "Content-Type": "application/json",
    }
    headers[header] = "async def transform(ctx, payload, phase):\\n    return payload"
    with make_client() as client:
        resp = client.post(
            "/v1/images/generations", headers=headers, json={"prompt": "cat"}
        )
    assert resp.status_code == 400
    assert _code(resp) == "channel_config_error"
    assert "X-Script-Ref" in resp.json()["error"]["message"]


def test_inline_source_is_refused_even_when_a_valid_ref_is_present(
    store_root, make_client, vendor
):
    """A channel that sends both is migrating, not asking for a fallback."""
    ref = _put(store_root, "both", _source())
    with make_client() as client:
        resp = _post(
            client,
            vendor,
            ref,
            **{"X-Script": "async def transform(ctx, payload, phase):\\n    pass"},
        )
    assert resp.status_code == 400
    assert _code(resp) == "channel_config_error"


def test_sha256_pin_admits_the_matching_digest(store_root, make_client, vendor):
    source = _source()
    ref = _put(store_root, "pinned", source)
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    with make_client() as client:
        resp = _post(client, vendor, ref, **{"X-Script-Sha256": digest})
    assert resp.status_code == 200, resp.text


def test_sha256_pin_refuses_a_mismatch(store_root, make_client, vendor):
    ref = _put(store_root, "pinned2", _source())
    with make_client() as client:
        resp = _post(client, vendor, ref, **{"X-Script-Sha256": "0" * 64})
    assert resp.status_code == 400
    assert _code(resp) == "script_integrity_error"


def test_allowlist_admits_the_listed_digest(store_root, make_client, vendor):
    source = _source()
    ref = _put(store_root, "listed", source)
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    with make_client(script_sha256_allowlist=digest) as client:
        resp = _post(client, vendor, ref)
    assert resp.status_code == 200, resp.text


def test_allowlist_refuses_an_unlisted_script(store_root, make_client, vendor):
    ref = _put(store_root, "unlisted", _source())
    with make_client(script_sha256_allowlist="a" * 64) as client:
        resp = _post(client, vendor, ref)
    assert resp.status_code == 403
    assert _code(resp) == "script_forbidden"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("    import os\n    return payload\n", id="import"),
        pytest.param("    return {'x': open('/etc/passwd').read()}\n", id="open"),
        pytest.param("    return {'x': ().__class__}\n", id="dunder"),
        pytest.param("    exec('pass')\n    return payload\n", id="exec"),
        pytest.param("    return {'x': globals()}\n", id="globals"),
    ],
)
def test_the_sandbox_refuses_forbidden_constructs(store_root, make_client, vendor, body):
    source = "async def transform(ctx, payload, phase):\n" + body
    name = "sandboxed" + hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
    ref = _put(store_root, name, source)
    with make_client() as client:
        resp = _post(client, vendor, ref)
    assert resp.status_code == 400, resp.text
    assert _code(resp) == "script_security_error"


def test_a_script_without_transform_is_refused(store_root, make_client, vendor):
    ref = _put(
        store_root,
        "notransform",
        "async def other(ctx, payload, phase):\n    return payload\n",
    )
    with make_client() as client:
        resp = _post(client, vendor, ref)
    assert resp.status_code == 400
    assert _code(resp) == "script_security_error"
    assert "transform" in resp.json()["error"]["message"]


def test_the_response_carries_the_digest_of_what_actually_ran(store_root, make_client, vendor):
    """Two different sources must not share a fingerprint -- the header is the
    audit handle a control plane compares against."""
    first_ref = _put(store_root, "fp1", _source())
    second_ref = _put(store_root, "fp2", _source() + "\n# tweaked\n")
    with make_client() as client:
        first = _post(client, vendor, first_ref)
        second = _post(client, vendor, second_ref)
    assert first.status_code == 200 and second.status_code == 200
    assert first.headers["X-Script-Sha256"] != second.headers["X-Script-Sha256"]


README_VISION_SCRIPT = """async def transform(ctx, payload, phase):
    if phase == 'request':
        return {
            'desc': payload['prompt'],
            'image_b64': await ctx.image_b64(payload['image_url']),
        }

    url = await ctx.upload_temp_image(payload)
    return {'data': [{'url': url}]}
"""

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAE"
    "hQGAhKmMIQAAAABJRU5ErkJggg=="
)


class _Binary(BaseHTTPRequestHandler):
    """A vendor that answers with image bytes, as a real generator would."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(PNG_1PX)))
        self.end_headers()
        self.wfile.write(PNG_1PX)

    def log_message(self, *args):
        pass


class _ImageSource(BaseHTTPRequestHandler):
    """Somewhere the reference image can actually be fetched from."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(PNG_1PX)))
        self.end_headers()
        self.wfile.write(PNG_1PX)

    def log_message(self, *args):
        pass


def _serve(handler):
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def binary_vendor():
    server = _serve(_Binary)
    yield f"http://127.0.0.1:{server.server_port}/v1/gen"
    server.shutdown()
    server.server_close()


@pytest.fixture
def image_source():
    server = _serve(_ImageSource)
    yield f"http://127.0.0.1:{server.server_port}/ref.png"
    server.shutdown()
    server.server_close()


def test_readme_vision_sample_degrades_to_a_data_uri_without_storage(
    store_root, make_client, binary_vendor, image_source
):
    """The default settings configure no object store. The documented sample
    must still answer -- with the image inlined instead of linked."""
    ref = _put(store_root, "vision", README_VISION_SCRIPT)
    with make_client() as client:
        resp = client.post(
            "/v1/images/generations",
            headers={
                "X-Upstream-Url": binary_vendor,
                "X-Script-Ref": ref,
                "Content-Type": "application/json",
            },
            json={"prompt": "cat", "image_url": image_source},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"][0]["url"].startswith("data:image/")


def test_a_script_that_lost_its_indentation_is_reported_as_a_syntax_error(
    store_root, make_client, vendor
):
    """The copy-paste failure mode: the sample flattened to one level, which
    is what happens when it travels through a chat message. The caller gets a
    named syntax error rather than a silently different script."""
    flattened = (
        "async def transform(ctx, payload, phase):\n"
        "if phase == 'request':\n"
        "return {'desc': payload['prompt']}\n"
    )
    ref = _put(store_root, "flattened", flattened)
    with make_client() as client:
        resp = _post(client, vendor, ref)
    assert resp.status_code == 400
    assert _code(resp) == "script_security_error"
    assert "syntax error" in resp.json()["error"]["message"].lower()
