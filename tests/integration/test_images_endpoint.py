"""Integration tests for /v1/images/generations under the channel contract.

Model resolution no longer happens here (the control plane owns it), so the
old model_not_found cases are gone. What remains: payload shape validation
and channel header validation.
"""

from __future__ import annotations

IMAGES_SCRIPT = """
async def transform(ctx, payload, phase):
    if phase == 'request':
        return {'desc': payload.get('prompt', '')}
    return {'data': [{'url': 'https://cdn.vendor.test/img.png'}]}
"""

FAKE_UPSTREAM = "https://vendor.test/v2/text2img"


def test_images_bad_n_is_normalised_rather_than_refused(client, channel_headers):
    """`n` no longer fails the request; it falls back to a single image.

    The upstream here does not resolve, so any non-400 is the proof that
    validation let the call through. The value `n` became is pinned exactly by
    tests/unit/test_images_validation.py.
    """
    resp = client.post(
        "/v1/images/generations",
        headers=channel_headers(IMAGES_SCRIPT, FAKE_UPSTREAM),
        json={"prompt": "cat", "n": 0},
    )
    assert resp.status_code != 400, resp.text


def test_images_bad_response_format_is_normalised_rather_than_refused(
    client, channel_headers
):
    """A junk `response_format` no longer fails the request.

    Same shape of proof as the `n` case above: the upstream here does not
    resolve, so any non-400 shows validation let the call through. What the key
    becomes is pinned in tests/unit/test_images_validation.py.
    """
    resp = client.post(
        "/v1/images/generations",
        headers=channel_headers(IMAGES_SCRIPT, FAKE_UPSTREAM),
        json={"prompt": "cat", "response_format": "hologram"},
    )
    assert resp.status_code != 400, resp.text


def test_images_requires_script_header(client, channel_headers):
    headers = channel_headers(IMAGES_SCRIPT, FAKE_UPSTREAM)
    headers.pop("X-Script-Ref")
    resp = client.post(
        "/v1/images/generations", headers=headers, json={"prompt": "cat"}
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "channel_config_error"


def test_images_refuses_the_removed_inline_header(client, channel_headers):
    """X-Script was removed, not deprecated: a channel still sending it is told
    so by name instead of being run."""
    headers = channel_headers(IMAGES_SCRIPT, FAKE_UPSTREAM)
    headers["X-Script"] = "async def transform(ctx, payload, phase):\\n    pass"
    resp = client.post(
        "/v1/images/generations", headers=headers, json={"prompt": "cat"}
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "channel_config_error"
    assert "X-Script-Ref" in resp.json()["error"]["message"]
