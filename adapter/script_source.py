"""Resolves a ChannelSpec into verified Python source text.

One origin only: ``X-Script-Ref``, resolved by ``adapter.scriptstore`` against
the overlay roots and then the image-baked store.

Three origins were removed on 2026-11-27 and are not coming back behind a flag:

  inline   X-Script      literal source supplied by the HTTP caller
  base64   X-Script-64   the same, escape-free
  remote   X-Script-Ref  https://... , fetched and executed

All three execute code a caller wrote. This service answers unauthenticated
callers, so any of them is remote code execution by construction -- the
2026-11-10 incident used the inline header to start a C2 client inside the
container. A deployment switch is the wrong shape for that guard: it only
moves the decision to an environment file, where one wrong line restores the
hole silently. The store is the only source because the store is the only
place code is reviewed and shipped with the image.

This module owns *policy* -- the size cap, sha256 pinning, the digest
allowlist -- and delegates *lookup* of named refs to a pluggable
``ScriptStore`` chain. Keeping the split that way means a new storage backend
cannot accidentally bypass a guard.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from adapter.channel import ChannelSpec
from adapter.errors import ScriptPolicyError, ScriptSourceError
from adapter.scriptstore import ChainStore, build_store, parse_ref
from adapter.settings import Settings
from adapter.trace_attrs import record_script_fallback


@dataclass(frozen=True)
class ScriptSource:
    text: str
    sha256: str
    origin: str
    ref: str | None = None
    #: Set only when ``ref`` named a version this deployment no longer carries
    #: and the chain served ``@stable`` instead. The caller asked for one
    #: revision and got another, which the digest alone does not say.
    fallback_to: str | None = None


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _enforce_size(text: str, limit: int, label: str) -> None:
    size = len(text.encode("utf-8"))
    if size > limit:
        raise ScriptSourceError(
            f"{label} script is {size} bytes, over the {limit} byte limit",
            code="script_too_large",
        )


def _verify(
    source: ScriptSource, spec: ChannelSpec, settings: Settings
) -> ScriptSource:
    if spec.script_sha256 and source.sha256 != spec.script_sha256:
        raise ScriptSourceError(
            "Script does not match the X-Script-Sha256 pin",
            code="script_integrity_error",
        )
    allowlist = settings.sha256_allowlist
    if allowlist and source.sha256 not in allowlist:
        raise ScriptPolicyError("Script digest is not in SCRIPT_SHA256_ALLOWLIST")
    return source


async def resolve_source(
    spec: ChannelSpec,
    settings: Settings,
    store: ChainStore | None = None,
) -> ScriptSource:
    """Returns verified source text read from the script store.

    ``store`` is the ref-resolution chain; built from settings when omitted,
    though the app passes the process-wide instance built at startup. Building
    one per call is correct but wasteful, which is why the app does not.
    """
    ref = (spec.script_ref or "").strip()
    if not ref:
        # channel.py refuses this earlier, with the migration message. Kept
        # because this function is also called from tests and tools that
        # construct a ChannelSpec directly, and "no script" must never mean
        # "run something anyway".
        raise ScriptSourceError("No script source present on the channel")

    backend = store if store is not None else build_store(settings)
    served = await backend.load(parse_ref(ref))
    _enforce_size(served.text, settings.max_script_bytes, "Ref")
    digest = _digest(served.text)
    # Recorded here, where the degradation is known, rather than by a caller:
    # a fact that needs a second wiring point is one that goes missing.
    fallback_to = served.served if served.degraded else None
    if fallback_to:
        record_script_fallback(
            requested=served.requested, serving=fallback_to, sha256=digest
        )
    return _verify(
        ScriptSource(served.text, digest, "ref", ref, fallback_to=fallback_to),
        spec,
        settings,
    )
