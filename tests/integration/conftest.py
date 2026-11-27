"""Integration fixtures.

TestClient as a context manager runs the real lifespan, so app state (script
cache, state store) is built the same way it is in production. No manual
wiring needed.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from adapter.settings import Settings
from adapter.storage import StoredObject


@pytest.fixture
def settings(tmp_path) -> Settings:
    # Every field that can redirect the suite away from CI's shape is stated
    # explicitly. Settings reads .env, so a developer with STORAGE_BACKEND=fal
    # exported -- or a deployment-level proxy (UPSTREAM_PROXY_DEFAULT) or a
    # Logfire token living in .env -- would otherwise run the whole suite
    # against a different backend, through a proxy, or exporting real
    # telemetry (and paying its flush timeout on every teardown).
    #
    # The overlay root is per-test scratch space: source no longer travels in a
    # header, so a test that wants a particular script writes it there and
    # sends the ref. It also exercises the same overlay path a deployment uses
    # to hot-fix a script without rebuilding the image.
    overlay = tmp_path / "script_overlay"
    overlay.mkdir()
    return Settings(
        environment="dev",
        script_overlay_dirs=str(overlay),
        upstream_allow_private_network=True,
        redis_url="",
        storage_backend="minio",
        minio_endpoint="",
        fal_key="",
        upstream_proxy_default="",
        logfire_token="",
    )


@pytest.fixture
def client(settings):
    from adapter.main import app

    # lifespan honors pre-injected settings (see adapter.main.lifespan)
    app.state.settings = settings

    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client

    # Next test run must not inherit this run's settings object.
    app.state.settings = None


class FakeStorage:
    """Just enough of the object-store port for ``upload_temp_image`` to link.

    The default test settings configure no storage, which is the right
    baseline (missing storage must never break a request). Tests that need the
    *other* branch -- the one that actually produces a link -- install this
    instead, so both sides of the storage check get exercised rather than only
    the degraded one.
    """

    #: Required by the port, and read by the mixin's failure log line.
    name = "fake"

    def __init__(self) -> None:
        #: One entry per upload, in order: (key, content_type, raw bytes).
        #: The key rather than a bucket, because the port has no bucket -- a
        #: backend that has one is the backend's business.
        self.puts: list[tuple[str, str, bytes]] = []

    async def put(self, data: bytes, *, key: str, content_type: str) -> StoredObject:
        self.puts.append((key, content_type, data))
        return StoredObject(url=f"https://cdn.test/{key}", key=key, visibility="presigned")

    async def ping(self) -> bool:
        return True


@pytest.fixture
def storage(client):
    """Installs a fake object store for the duration of one test."""
    from adapter.main import app

    fake = FakeStorage()
    app.state.storage = fake
    yield fake
    app.state.storage = None


@pytest.fixture
def channel_headers(settings):
    """Builds the per-request channel config New API would send.

    The script argument is still the source itself -- that is what a test has
    in hand -- but it is written into the overlay root and the request carries
    only ``X-Script-Ref``. Deriving the filename from the digest keeps one file
    per distinct script, so a test that sends the same source twice resolves
    the same ref and the same digest, exactly as the header form used to.
    """
    root = Path(settings.script_overlay_dirs)

    def _build(script: str, upstream_url: str, **extra: str) -> dict[str, str]:
        digest = hashlib.sha256(script.encode("utf-8")).hexdigest()
        name = f"s{digest[:20]}"
        path = root / "test" / f"{name}@v1.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(script, encoding="utf-8")
        headers = {
            "X-Upstream-Url": upstream_url,
            "X-Script-Ref": f"test/{name}@v1",
            "Content-Type": "application/json",
        }
        headers.update(extra)
        return headers

    return _build
