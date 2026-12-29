"""Afterwords — local voice-cloning TTS server for Claude Code.

Zero-shot voice cloning via Qwen3-TTS on Apple Silicon (MLX).
Serves WAV audio over HTTP. Auto-discovers voices from voices/ directory.

Usage:
    source .venv/bin/activate
    python server.py [--port 7860]
"""
from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import glob
import io
import json
import logging
import os
import tempfile
import threading
import time
import warnings
from contextlib import asynccontextmanager, contextmanager

import numpy as np
import soundfile as sf
from fastapi import FastAPI, File, Form, Query, UploadFile, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Mapping

import backends
from backends.base import PreparedVoice, RefTextPolicy, _read_only
from expressive.transport import SynthesisCancelled


@dataclass(frozen=True)
class VoiceProfile:
    name: str
    backend: str
    ref_audio: str
    ref_text: str | None
    session_id: str | None
    emotion: str
    quality: str | None
    duration_s: float | None
    confidence: float | None
    sequence: int | None
    extras: Mapping[str, object]
    prepared: PreparedVoice
    family: str | None = None

    def __post_init__(self):
        if not isinstance(self.extras, MappingProxyType):
            object.__setattr__(self, "extras", _read_only(self.extras))


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("tts")


# ---------------------------------------------------------------------------
# Failure classification (evidence only)
# ---------------------------------------------------------------------------
# A synthesis exception used to leave this server as 500 {"error":"synthesis
# failed"} regardless of cause. That single string is why 1,253 failures had to
# be guessed at. The mapping names what the message actually says; anything
# unrecognised stays upstream_error rather than being invented.
_SYNTHESIS_ERROR_CLASSES: tuple[tuple[str, int, tuple[str, ...]], ...] = (
    ("resource_exhaustion", 503,
     ("insufficient memory headroom", "expressive request queue full",
      "out of memory", "cannot allocate")),
    ("invalid_reference", 400,
     ("reference transcript", "reference wav", "reference audio", "unknown voice",
      "voice not found")),
    ("worker_crash", 503,
     ("worker exited", "worker died", "sidecar exited", "worker unavailable")),
    ("audio_validation", 503,
     ("sustained silence", "nonfinite audio", "unexpected sample rate",
      "incomplete audio output", "exceeds limit", "generated no audio",
      "frame limit", "verified eos")),
    ("upstream_backend_error", 503,
     ("expressive backend unavailable", "drama 3 failed")),
    ("malformed_request", 400,
     ("literal model control token", "invalid option", "does not support",
      "unsupported")),
)


def classify_synthesis_error(message: str) -> tuple[str, int]:
    """(class, http status) for a synthesis exception message."""
    text = (message or "").lower()
    for name, status, needles in _SYNTHESIS_ERROR_CLASSES:
        if any(n in text for n in needles):
            return name, status
    return "upstream_error", 500

# Suppress known harmless warnings from mlx-audio model loading
warnings.filterwarnings("ignore", message=".*model of type.*qwen3_tts.*")
warnings.filterwarnings("ignore", message=".*incorrect regex pattern.*")
logging.getLogger("transformers.modeling_utils").setLevel(logging.ERROR)
logging.getLogger("transformers.tokenization_utils_base").setLevel(logging.ERROR)

def _cleanup_current_voices():
    """Delete cleanup_paths + owned temp audio for all currently-loaded voices.
    Called during shutdown only — never inline during reload (see Item 3 design)."""
    for profile in VOICES.values():
        for path in profile.prepared.cleanup_paths:
            try:
                os.remove(path)
            except OSError:
                pass
        if (profile.prepared.owns_temp_audio
                and profile.prepared.ref_audio_path.startswith(tempfile.gettempdir())):
            try:
                os.remove(profile.prepared.ref_audio_path)
            except OSError:
                pass


@asynccontextmanager
async def lifespan(app):
    # startup body runs after main()'s sync setup — no-op here
    yield
    # shutdown body
    _cleanup_current_voices()


_require_expressive_auth = os.environ.get("AFTERWORDS_REQUIRE_EXPRESSIVE_AUTH") == "1"

app = FastAPI(title="Afterwords TTS", lifespan=lifespan)


class _RequestGuards:
    """Header guards that preserve the raw ASGI disconnect receive channel."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http':
            from starlette.datastructures import Headers
            headers = Headers(scope=scope)
            if _require_expressive_auth and scope['path'] != '/health':
                from expressive.auth import authenticate_request
                from fastapi import HTTPException
                try:
                    authenticate_request(Request(scope, receive=receive), ports=(7862, 17862))
                except HTTPException as exc:
                    await JSONResponse({'error': exc.detail}, status_code=exc.status_code)(scope, receive, send)
                    return
            # Reject oversized uploads before multipart parsing spools to disk.
            # Missing/lying lengths still hit the existing in-handler read cap.
            if scope['path'] == '/clone' and scope['method'] == 'POST':
                length = headers.get('content-length', '')
                if length.isdigit() and int(length) > MAX_CLONE_UPLOAD_BYTES:
                    response = JSONResponse(
                        {"error": f"audio exceeds {MAX_CLONE_UPLOAD_BYTES // (1024*1024)}MB limit"},
                        status_code=413)
                    await response(scope, receive, send)
                    return
            if _enforce_host_check and not _host_allowed(headers.get('host', '')):
                await JSONResponse({"error": "invalid host header"}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


# BaseHTTPMiddleware's receive wrapper checkpoints before reading. That defeats
# Request.is_disconnected's nonblocking poll and lets abandoned synthesis run.
app.add_middleware(_RequestGuards)


_VOICES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voices")

# Voice registry: name → (ref_audio_path, ref_text)
# Adding voices costs zero extra memory — the model is loaded once,
# each voice is just a ~700KB WAV + transcript string.
# All voices are auto-discovered from JSON profiles in voices/.
VOICES: dict[str, VoiceProfile] = {}


def _build_voice_profile(profile_path: str) -> VoiceProfile | None:
    """Build a single VoiceProfile from a JSON path. Returns None if the profile
    should be skipped (missing ref, invalid extras, etc.) — logs the reason.
    Raises if `prepare_voice()` itself fails — callers decide recovery policy."""
    try:
        with open(profile_path) as f:
            p = json.load(f)
    except Exception as exc:
        log.warning("voice profile unreadable: %s: %s", profile_path, exc)
        return None

    stem = os.path.splitext(os.path.basename(profile_path))[0]
    if stem.endswith("-profile"):
        stem = stem[:-8]
    name = p.get("name") or stem
    backend_name = p.get("backend", "qwen3-0.6b")

    try:
        backend = backends.get(backend_name)
    except KeyError:
        log.warning(
            "voice %r references unregistered backend %r — skipping",
            name, backend_name,
        )
        return None

    if _backend_states and not _backend_states.get(backend_name, {}).get("loaded", False):
        log.info("voice %r: backend %s is not loaded — skipping", name, backend_name)
        return None

    ref_rel = p.get("reference_audio", f"{stem}-ref.wav")
    ref_audio = os.path.join(_VOICES_DIR, ref_rel)
    _voices_real = os.path.realpath(_VOICES_DIR)
    if not os.path.realpath(ref_audio).startswith(_voices_real + os.sep):
        log.warning("voice %r: reference_audio %r escapes voices/ — skipping", name, ref_rel)
        return None
    if not os.path.exists(ref_audio):
        log.warning("voice %r missing ref audio %s — skipping", name, ref_audio)
        return None

    ref_text = p.get("reference_text") or None
    if backend.ref_text_policy == RefTextPolicy.REQUIRED and not ref_text:
        log.warning(
            "voice %r: backend %r REQUIRES ref_text but profile has none — skipping",
            name, backend_name,
        )
        return None

    extras = p.get("synthesis_extras", {}) or {}
    try:
        backend.validate_extras(extras)
    except ValueError as exc:
        log.warning("voice %r: invalid extras: %s — skipping", name, exc)
        return None

    prepared = backend.prepare_voice(ref_audio, ref_text, extras)

    family = p.get("family") or None  # normalize "" / missing to None

    return VoiceProfile(
        name=name,
        backend=backend_name,
        ref_audio=ref_audio,
        ref_text=ref_text,
        session_id=p.get("session_id"),
        emotion=p.get("emotion", "neutral"),
        quality=p.get("quality"),
        duration_s=p.get("duration_s"),
        confidence=p.get("transcript_confidence"),
        sequence=p.get("sequence"),
        extras=_read_only(extras),
        prepared=prepared,
        family=family,
    )


def _load_voice_profiles() -> None:
    """Walk voices/*.json and populate VOICES. Called after backends are loaded."""
    for profile_path in glob.glob(os.path.join(_VOICES_DIR, "*.json")):
        try:
            profile = _build_voice_profile(profile_path)
        except Exception as exc:
            log.warning("voice profile %s: prepare_voice failed: %s", profile_path, exc)
            continue
        if profile is not None:
            VOICES[profile.name] = profile

DEFAULT_VOICE = "galadriel"

# Locks for thread-safe VOICES access and serialised synthesis.
_model_lock = threading.Lock()
_synth_lock = threading.Lock()  # serialise synthesis — MLX/Metal is not thread-safe
_expressive_slots = threading.BoundedSemaphore(4)
_expressive_http_slots = threading.BoundedSemaphore(4)


@contextmanager
def _synthesis_admission(backend_name, cancel_event=None):
    if backend_name != "fish-drama3":
        # A client can time out while another request owns Metal. Skip
        # abandoned work, but never interrupt a running MLX operation.
        while not _synth_lock.acquire(timeout=.1):
            if cancel_event is not None and cancel_event.is_set():
                raise SynthesisCancelled()
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise SynthesisCancelled()
            yield
        finally:
            _synth_lock.release()
        return
    if not _expressive_slots.acquire(blocking=False):
        raise TimeoutError("expressive request queue full")
    acquired = False
    try:
        deadline = time.monotonic() + 180
        while not acquired and time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise SynthesisCancelled()
            acquired = _synth_lock.acquire(timeout=.1)
        if not acquired:
            raise TimeoutError("expressive request queue deadline exceeded")
        yield
    finally:
        if acquired:
            _synth_lock.release()
        _expressive_slots.release()
_ready = threading.Event()
_backend_states: dict[str, dict] = {}
# Dedicated single thread for all MLX/Metal operations.
# MLX stream IDs are globally incrementing and thread-local: the thread that loads the
# model creates streams 0, 1, 2, … and subsequent calls from OTHER threads fail with
# "There is no Stream(gpu, N) in current thread". Pinning all GPU work to one thread
# ensures stream IDs are always valid without any per-call stream seeding.
_ml_executor: concurrent.futures.ThreadPoolExecutor | None = None


def _run_in_ml_thread(fn, *args, **kwargs):
    """Execute fn(*args, **kwargs) in the dedicated MLX thread, blocking until done.
    Falls back to direct call when executor is not initialised (tests / dev mode)."""
    if _ml_executor is None:
        return fn(*args, **kwargs)
    return _ml_executor.submit(fn, *args, **kwargs).result()
_clone_enabled = False
_reload_enabled = False

# /clone uploads are buffered in RAM for denoising; cap them. 25 MB is ~4 min
# of 16-bit 48 kHz mono — far beyond the 60 s the cloning path needs.
MAX_CLONE_UPLOAD_BYTES = 25 * 1024 * 1024

# Host-header allowlist (audit M3): blocks DNS-rebinding and cross-origin
# abuse of the GPU. Enabled in main() for loopback binds; stays False under
# TestClient (which sends Host: testserver) and for --bind-public deployments.
_enforce_host_check = False
_ALLOWED_HOSTNAMES = {"localhost", "127.0.0.1", "[::1]"}


def _host_allowed(host_header: str) -> bool:
    host = host_header.strip().lower()
    if host.startswith("["):                      # [::1] or [::1]:7860
        hostname = host.split("]")[0] + "]"
    else:
        hostname = host.rsplit(":", 1)[0] if ":" in host else host
    return hostname in _ALLOWED_HOSTNAMES

def _register_voice(
    name: str,
    backend_name: str,
    ref_audio: str,
    ref_text: str | None,
    prepared: PreparedVoice,
    emotion: str = "neutral",
    metadata: dict | None = None,
):
    """Thread-safe runtime voice registration. Builds a VoiceProfile.
    Session-cloned voices have family=None (no cross-backend routing target)."""
    meta = metadata or {}
    profile = VoiceProfile(
        name=name,
        backend=backend_name,
        ref_audio=ref_audio,
        ref_text=ref_text,
        session_id=meta.get("session_id") or (name.rsplit("-", 1)[0] if "-" in name else name),
        emotion=emotion,
        quality=meta.get("quality"),
        duration_s=meta.get("duration_s"),
        confidence=meta.get("confidence"),
        sequence=meta.get("sequence"),
        extras=_read_only(meta.get("extras", {})),
        prepared=prepared,
        family=meta.get("family") or None,
    )
    with _model_lock:
        VOICES[name] = profile


def _unregister_session(session_id: str):
    """Remove all voice profiles for a session + their files + any backend cleanup artifacts."""
    with _model_lock:
        to_remove = [
            name for name, profile in VOICES.items()
            if profile.session_id == session_id
        ]
        for name in to_remove:
            profile = VOICES.pop(name)
            # Delete backend-created temp artifacts (resampled refs, cached embeddings).
            for path in profile.prepared.cleanup_paths:
                try:
                    os.remove(path)
                except OSError:
                    pass
            if profile.prepared.owns_temp_audio:
                try:
                    os.remove(profile.prepared.ref_audio_path)
                except OSError:
                    pass
            # Delete the checked-in voice assets (unchanged behaviour).
            for ext in ("-ref.wav", ".json"):
                path = os.path.join(_VOICES_DIR, f"{name}{ext}")
                if os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass



def _resolve_voice(voice: str, emotion: str | None = None) -> VoiceProfile | None:
    """Return VoiceProfile for a voice name, honouring session palettes + emotion fallback."""
    with _model_lock:
        # Exact match first
        if voice in VOICES:
            profile = VOICES[voice]
            if emotion is None or profile.emotion == emotion:
                return profile

        # Session palette lookup — match by VoiceProfile.session_id field
        if emotion:
            candidates = [
                p for p in VOICES.values()
                if p.session_id == voice and p.emotion == emotion
            ]
            if candidates:
                return max(
                    candidates,
                    key=lambda p: (p.duration_s or 0, p.confidence or 0),
                )
            session_entries = [p for p in VOICES.values() if p.session_id == voice]
            if session_entries:
                return max(
                    session_entries,
                    key=lambda p: (p.duration_s or 0, p.confidence or 0),
                )

        return VOICES.get(voice)


def _route_for_lang(profile: VoiceProfile, lang: str) -> VoiceProfile:
    """If `profile`'s backend supports `lang`, return profile unchanged.
    Otherwise, find the best voice in the same family on a backend that supports
    `lang`. Voices with family=None are never re-routed and never selected as a
    routing target. Raises ValueError if no candidate exists.

    Tiebreaker: (duration_s or 0, confidence or 0, name) — name is the stable
    final sort so that initial-load (unsorted glob) and reload (sorted glob)
    select the same candidate when other metadata is None."""
    backend = backends.get(profile.backend)
    if lang in backend.supported_langs:
        return profile
    if profile.family is None:
        raise ValueError(
            f"{profile.backend} does not support lang={lang!r}; "
            f"supported: {backend.supported_langs}"
        )
    with _model_lock:
        candidates = [
            p for p in VOICES.values()
            if p.family == profile.family
            and lang in backends.get(p.backend).supported_langs
        ]
    if not candidates:
        raise ValueError(
            f"no voice in family {profile.family!r} supports lang={lang!r}; "
            f"original backend {profile.backend} supports {backend.supported_langs}"
        )
    best = max(
        candidates,
        key=lambda p: (p.duration_s or 0, p.confidence or 0, p.name),
    )
    log.info(
        "/synthesize: routed family=%s lang=%s: %s -> %s (backend %s)",
        profile.family, lang, profile.name, best.name, best.backend,
    )
    return best


def _warmup():
    """Prime MLX caches by generating a tiny synth against the default voice."""
    profile = VOICES.get(DEFAULT_VOICE)
    if profile is None:
        raise RuntimeError(f"default voice {DEFAULT_VOICE!r} is not loaded")
    backend = backends.get(profile.backend)
    log.info("warming up with %s (backend=%s)...", DEFAULT_VOICE, profile.backend)
    t0 = time.time()
    with _synth_lock:
        audio, sr = _run_in_ml_thread(
            backend.synthesize, "Hello.", profile.prepared, lang="en"
        )
    if sr <= 0 or np.asarray(audio).size == 0 or not np.isfinite(audio).all():
        raise RuntimeError("warmup produced invalid audio")
    log.info("warmup done in %.1fs", time.time() - t0)


@app.get("/health")
def health():
    with _model_lock:
        voice_names = sorted(VOICES.keys())
        backend_counts: dict[str, int] = {}
        for profile in VOICES.values():
            backend_counts[profile.backend] = backend_counts.get(profile.backend, 0) + 1
        default_profile = VOICES.get(DEFAULT_VOICE)

    loaded_backends = {}
    for bname in backends.names():
        b = backends.get(bname)
        loaded_backends[bname] = {
            "registered": True,
            "model_revision": getattr(b, "model_revision", None),
            "available": _backend_states.get(bname, {}).get("available"),
            "loaded": _backend_states.get(bname, {}).get("loaded", False),
            "state": _backend_states.get(bname, {}).get("state", "registered"),
            "error": _backend_states.get(bname, {}).get("error"),
            "voice_count": backend_counts.get(bname, 0),
            "sample_rate": b.sample_rate,
            "display_name": b.display_name,
            "supported_langs": list(b.supported_langs),
        }
        if bname == "fish-drama3":
            # Adapter load cannot prove a model is resident in another process.
            adapter_ready = loaded_backends[bname]["loaded"]
            loaded_backends[bname].update(
                loaded=None, adapter_ready=adapter_ready,
                state="adapter-ready" if adapter_ready else "registered",
                model_residency="query-sidecar-health")

    default_backend_name = default_profile.backend if default_profile else "qwen3-0.6b"
    try:
        default_model_id = getattr(
            backends.get(default_backend_name), "model_id", default_backend_name
        )
    except KeyError:
        default_model_id = default_backend_name

    return {
        "status": "ok",
        "service": "afterwords",
        "model": default_model_id,
        "backend": "mlx",
        "model_loaded": _ready.is_set(),
        "ready": _ready.is_set(),
        "voices": voice_names,
        "default_voice": DEFAULT_VOICE,
        "loaded_backends": loaded_backends,
    }


def _synthesize_audio(text: str, profile: VoiceProfile, lang: str, performance: dict | None = None, cancel_event=None) -> Response:
    """Core synthesis — dispatches to the voice's pinned backend.
    If the voice's backend doesn't support `lang`, attempts cross-backend
    family routing (see `_route_for_lang`)."""
    log.info("synthesize: %d chars, voice=%s, backend=%s, lang=%s",
             len(text), profile.name, profile.backend, lang)

    # Route across backends within the voice family if needed.
    try:
        profile = _route_for_lang(profile, lang)
    except ValueError as exc:
        # No backend in this family supports the requested lang.
        try:
            backend_for_err = backends.get(profile.backend)
            supported = list(backend_for_err.supported_langs)
        except KeyError:
            supported = []
        return JSONResponse(
            {"error": str(exc),
             "voice_backend": profile.backend,
             "supported_langs": supported},
            status_code=400,
        )

    # Re-fetch backend after potential routing — X-Backend header and any
    # subsequent error metadata must reflect the routed backend.
    try:
        backend = backends.get(profile.backend)
    except KeyError:
        log.error("voice %r references unknown backend %r at dispatch time",
                  profile.name, profile.backend)
        return JSONResponse(
            {"error": f"backend not loaded: {profile.backend}"},
            status_code=500,
        )

    t0 = time.time()
    try:
        prepared = profile.prepared
        if performance is not None:
            if profile.backend != "fish-drama3":
                raise ValueError("performance controls require a fish-drama3 voice")
            extras = {**prepared.extras, **performance}
            backend.validate_extras(extras)
            prepared = replace(prepared, extras=extras)
        if cancel_event is not None and profile.backend == "fish-drama3":
            prepared = replace(prepared, cancel_event=cancel_event)
        with _synthesis_admission(profile.backend, cancel_event):
            data, sr = _run_in_ml_thread(backend.synthesize, text, prepared, lang)
            delivered_backend = getattr(backend, "last_delivery_backend", profile.backend)
    except ValueError as exc:
        return JSONResponse(
            {"error": str(exc),
             "voice_backend": profile.backend,
             "supported_langs": list(backend.supported_langs)},
            status_code=400,
        )
    except SynthesisCancelled:
        return Response(status_code=499)
    except TimeoutError as exc:
        log.warning("synthesis unavailable: %s", exc)
        return JSONResponse({"error": "synthesis temporarily unavailable"}, status_code=503)
    except Exception as exc:
        # Keep the evidence. A generic "synthesis failed" body made 1,253
        # failures indistinguishable: the reason existed at the sidecar and was
        # thrown away here. Callers get the class; the reason itself can carry
        # local paths and internals, so it stays in the server log.
        category, status = classify_synthesis_error(str(exc)[:200])
        log.error("synthesis failed [%s]: %s", category, exc, exc_info=True)
        return JSONResponse(
            {"error": "synthesis failed", "error_class": category,
             "voice_backend": profile.backend},
            status_code=status,
        )

    elapsed = time.time() - t0
    duration = len(data) / sr if sr else 0

    buf = io.BytesIO()
    sf.write(buf, data, sr, format="WAV", subtype="PCM_16")
    buf.seek(0)
    log.info(
        "done: %.1fs audio in %.1fs (RTF=%.2fx)",
        duration, elapsed, elapsed / duration if duration > 0 else 0,
    )
    return Response(
        content=buf.read(),
        media_type="audio/wav",
        headers={
            "X-Synthesis-Time": f"{elapsed:.3f}",
            "X-Duration": f"{duration:.3f}",
            "X-Sample-Rate": str(sr),
            "X-Backend": delivered_backend,
            "X-Requested-Backend": profile.backend,
        },
    )


async def _synthesize_for_request(request, text, profile, lang, performance):
    expressive = profile.backend == "fish-drama3"
    if expressive and not _expressive_http_slots.acquire(blocking=False):
        return JSONResponse({"error": "expressive request queue full"}, status_code=503)
    cancelled = threading.Event()
    run = asyncio.to_thread if expressive else run_in_threadpool
    task = asyncio.create_task(run(
        _synthesize_audio, text, profile, lang, performance, cancelled))
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=.1)
            if not task.done() and await request.is_disconnected():
                cancelled.set()
                await asyncio.shield(task)
                return Response(status_code=499)
        return await task
    finally:
        try:
            if not task.done():
                cancelled.set()
                # Retain ownership until the socket closes and the MLX lock is freed.
                await asyncio.shield(task)
        finally:
            if expressive:
                _expressive_http_slots.release()


@app.get("/synthesize")
async def synthesize(
    request: Request,
    text: str = Query(..., description="Text to speak"),
    voice: str = Query(DEFAULT_VOICE, description="Voice name"),
    lang: str = Query("en", description="BCP-47 language code; must be supported by the voice's backend"),
    performance: str | None = Query(None, description="Optional JSON controls for expressive voices"),
):
    """Generate speech from text using cloned voice, return WAV audio."""
    if not text.strip():
        return JSONResponse({"error": "text is empty"}, status_code=400)
    if len(text) > 5000:
        return JSONResponse({"error": "text too long (max 5000 chars)"}, status_code=400)

    if not _ready.is_set():
        return JSONResponse({"error": "server warming up, try again shortly"}, status_code=503)

    profile = _resolve_voice(voice)
    if profile is None:
        return JSONResponse(
            {"error": f"unknown voice: {voice}", "available": sorted(VOICES.keys())},
            status_code=400)

    try:
        controls = json.loads(performance) if performance is not None else None
        if controls is not None and not isinstance(controls, dict):
            return JSONResponse({"error": "performance must be a JSON object"}, status_code=400)
    except ValueError:
        return JSONResponse({"error": "invalid performance JSON"}, status_code=400)
    return await _synthesize_for_request(request, text, profile, lang, controls)


class SynthesizeRequest(BaseModel):
    text: str
    voice: str
    emotion: str | None = None
    lang: str = "en"
    performance: dict | None = None


@app.post("/synthesize")
async def synthesize_post(body: SynthesizeRequest, request: Request):
    """POST version of /synthesize — accepts JSON body for sensitive text."""
    if not _clone_enabled:
        return JSONResponse({"error": "clone not enabled (start with --allow-clone)"}, status_code=404)
    if not body.text.strip():
        return JSONResponse({"error": "text is empty"}, status_code=400)
    if len(body.text) > 5000:
        return JSONResponse({"error": "text too long (max 5000 chars)"}, status_code=400)
    if not _ready.is_set():
        return JSONResponse({"error": "server warming up, try again shortly"}, status_code=503)

    profile = _resolve_voice(body.voice, emotion=body.emotion)
    if profile is None:
        return JSONResponse(
            {"error": f"unknown voice: {body.voice}", "available": sorted(VOICES.keys())},
            status_code=400)

    return await _synthesize_for_request(request, body.text, profile, body.lang, body.performance)


@app.post("/clone")
async def clone_voice_endpoint(
    audio: UploadFile = File(...),
    session_id: str = Form(...),
    emotion: str = Form("neutral"),
    transcript: str | None = Form(None),
    backend: str = Form("qwen3-0.6b"),
):
    """Create a voice profile from raw audio. Denoises, optionally transcribes, registers."""
    if not _clone_enabled:
        return JSONResponse({"error": "clone not enabled (start with --allow-clone)"}, status_code=404)

    import re as _re
    if not _re.match(r'^[a-zA-Z0-9_-]{1,64}$', session_id):
        return JSONResponse(
            {"error": "session_id must be 1–64 alphanumeric/hyphen/underscore characters"},
            status_code=400,
        )

    audio_bytes = await audio.read(MAX_CLONE_UPLOAD_BYTES + 1)
    if len(audio_bytes) > MAX_CLONE_UPLOAD_BYTES:
        return JSONResponse(
            {"error": f"audio exceeds {MAX_CLONE_UPLOAD_BYTES // (1024*1024)}MB limit"},
            status_code=413,
        )
    if len(audio_bytes) < 1000:
        return JSONResponse({"error": "audio too short"}, status_code=400)

    try:
        backend_obj = backends.get(backend)
    except KeyError:
        return JSONResponse(
            {"error": f"unknown backend: {backend}", "available": backends.names()},
            status_code=400,
        )

    try:
        import noisereduce as nr

        # Save uploaded audio to temp file.
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp_in:
            tmp_in.write(audio_bytes)
            tmp_in_path = tmp_in.name

        # --- Phase 1: denoise under _synth_lock (noisereduce may touch Metal) ---
        with _synth_lock:
            data, sr_in = sf.read(tmp_in_path)
            if data.ndim > 1:
                data = data.mean(axis=1)
            reduced = nr.reduce_noise(y=data, sr=sr_in, stationary=True, prop_decrease=0.7)
            peak = np.max(np.abs(reduced))
            if peak > 0:
                reduced = reduced * (0.9 / peak)
        # --- lock released ---

        duration_s = len(reduced) / sr_in
        if duration_s < 1.0:
            os.unlink(tmp_in_path)
            return JSONResponse(
                {"error": "audio too short after processing (< 1s)"},
                status_code=400,
            )

        quality = "rough" if duration_s < 5 else "developing" if duration_s < 15 else "good"

        # --- Phase 2: CPU-only work (no lock for heavy work) — write WAV + transcribe ---
        # Compute seq + reserve ref_path under _model_lock so concurrent clones for the same
        # session_id don't collide. We reserve by touching an empty file before releasing the lock.
        with _model_lock:
            seq = len([k for k in VOICES if k.startswith(f'{session_id}-')]) + 1
            ref_path = os.path.join(_VOICES_DIR, f"{session_id}-{seq:03d}-ref.wav")
            # Bump seq while the chosen ref_path already exists on disk (e.g. from a failed
            # clone that didn't clean up). Rare but cheap.
            while os.path.exists(ref_path):
                seq += 1
                ref_path = os.path.join(_VOICES_DIR, f"{session_id}-{seq:03d}-ref.wav")
            voice_name = os.path.basename(ref_path)[:-len("-ref.wav")]
            # Reserve the path so a concurrent clone won't pick the same seq.
            open(ref_path, "wb").close()
        # Lock released — heavy CPU work (sf.write, whisper) runs unlocked.

        tmp_ref = ref_path + ".tmp"
        try:
            sf.write(tmp_ref, reduced, sr_in, format="WAV", subtype="PCM_16")
            os.rename(tmp_ref, ref_path)
        except Exception:
            # Leave ref_path stub for the outer cleanup path; ensure tmp_ref doesn't leak.
            try:
                os.unlink(tmp_ref)
            except OSError:
                pass
            raise

        transcript_confidence = 0.0
        if not transcript:
            try:
                from faster_whisper import WhisperModel
                whisper = WhisperModel("base.en", compute_type="int8")
                segments, _ = whisper.transcribe(tmp_in_path)
                words = []
                for seg in segments:
                    for w in seg.words or []:
                        words.append(w.word.strip())
                transcript = " ".join(words)
                transcript_confidence = 0.8
            except Exception as exc:
                log.warning("transcription failed, using empty transcript: %s", exc)
                transcript = ""
        else:
            transcript_confidence = 0.9

        # REQUIRED-policy backends need a transcript.
        if backend_obj.ref_text_policy == RefTextPolicy.REQUIRED and not transcript:
            os.unlink(tmp_in_path)
            try:
                os.unlink(ref_path)
            except OSError:
                pass
            return JSONResponse(
                {"error": f"backend {backend} requires ref_text; transcription failed"},
                status_code=400,
            )

        # --- Phase 3: validate_extras + prepare_voice in the MLX thread (both may touch Metal) ---
        extras: dict = {}
        try:
            backend_obj.validate_extras(extras)
        except ValueError as exc:
            os.unlink(tmp_in_path)
            try:
                os.unlink(ref_path)
            except OSError:
                pass
            return JSONResponse(
                {"error": f"invalid extras for backend {backend}: {exc}"},
                status_code=400,
            )
        try:
            prepared = _run_in_ml_thread(backend_obj.prepare_voice, ref_path, transcript or None, extras)
        except Exception as exc:
                log.error("prepare_voice failed: %s", exc, exc_info=True)
                os.unlink(tmp_in_path)
                try:
                    os.unlink(ref_path)
                except OSError:
                    pass
                return JSONResponse(
                    {"error": f"prepare_voice failed: {exc}"},
                    status_code=500,
                )
        # --- lock released ---

        # Save profile JSON with backend field.
        profile_path = os.path.join(_VOICES_DIR, f"{voice_name}.json")
        tmp_profile = profile_path + ".tmp"
        with open(tmp_profile, "w") as f:
            json.dump({
                "name": voice_name,
                "backend": backend,
                "session_id": session_id,
                "emotion": emotion,
                "reference_audio": os.path.basename(ref_path),
                "reference_text": transcript,
                "quality": quality,
                "duration_s": round(duration_s, 1),
                "transcript_confidence": round(transcript_confidence, 2),
                "sequence": seq,
            }, f, indent=2)
        os.rename(tmp_profile, profile_path)

        # Register in runtime registry.
        _register_voice(
            voice_name,
            backend_name=backend,
            ref_audio=ref_path,
            ref_text=transcript or None,
            prepared=prepared,
            emotion=emotion,
            metadata={
                "session_id": session_id,
                "quality": quality,
                "duration_s": duration_s,
                "confidence": transcript_confidence,
                "sequence": seq,
            },
        )

        os.unlink(tmp_in_path)
        log.info(
            "cloned: %s (backend=%s, session=%s, emotion=%s, quality=%s, %.1fs)",
            voice_name, backend, session_id, emotion, quality, duration_s,
        )

        return {
            "voice": voice_name,
            "backend": backend,
            "emotion": emotion,
            "quality": quality,
            "transcript_confidence": round(transcript_confidence, 2),
            "duration_s": round(duration_s, 1),
            "sequence": seq,
        }
    except Exception as exc:
        log.error("clone failed: %s", exc, exc_info=True)
        # Best-effort cleanup of any artifacts created before the failure.
        try:
            if 'tmp_in_path' in locals():
                os.unlink(tmp_in_path)
        except OSError:
            pass
        try:
            if 'ref_path' in locals():
                os.unlink(ref_path)
        except OSError:
            pass
        return JSONResponse({"error": f"clone failed: {exc}"}, status_code=500)


@app.delete("/session/{session_id}")
def delete_session(session_id: str):
    """Remove all voice palette entries and files for a session."""
    if not _clone_enabled:
        return JSONResponse({"error": "clone not enabled (start with --allow-clone)"}, status_code=404)
    import re as _re
    if not _re.match(r'^[a-zA-Z0-9_-]{1,64}$', session_id):
        return JSONResponse({"error": "invalid session_id format"}, status_code=400)
    _unregister_session(session_id)
    log.info("session cleaned up: %s", session_id)
    return {"status": "ok", "session_id": session_id}


def _voice_name_for_json(profile_path: str) -> str:
    """Resolve the VOICES key a JSON file maps to, WITHOUT building the profile.
    Mirrors the name logic in _build_voice_profile. Falls back to the filename
    stem if the JSON is unreadable, so a corrupt-but-present file still counts as
    on-disk (and its voice is therefore kept, never pruned)."""
    stem = os.path.splitext(os.path.basename(profile_path))[0]
    if stem.endswith("-profile"):
        stem = stem[:-8]
    try:
        with open(profile_path) as f:
            p = json.load(f)
        return p.get("name") or stem
    except Exception:
        return stem


@app.post("/reload")
def reload_voices(prune: bool = False):
    """Re-walk voices/*.json and merge additions/updates into VOICES.
    Add-only: voices whose JSON is absent from disk are NOT removed.
    Atomic on error: if any profile's prepare_voice() raises, abort + rollback temps."""
    if not (_clone_enabled or _reload_enabled):
        return JSONResponse({"error": "gallery reload not enabled (start with --allow-reload)"}, status_code=404)

    t0 = time.time()
    new_profiles: list[VoiceProfile] = []
    tracked_cleanup_paths: list[str] = []
    tracked_owned_refs: list[str] = []
    errors: list[dict] = []
    on_disk_names: set[str] = set()

    # Phase 1: walk + build in the MLX thread (prepare_voice may touch Metal)
    def _build_all_profiles():
        for profile_path in sorted(glob.glob(os.path.join(_VOICES_DIR, "*.json"))):
            on_disk_names.add(_voice_name_for_json(profile_path))
            try:
                profile = _build_voice_profile(profile_path)
            except Exception as exc:
                errors.append({"file": profile_path, "error": str(exc)})
                continue
            if profile is None:
                # _build_voice_profile already logged + skipped (unreadable, missing ref, etc.)
                continue
            new_profiles.append(profile)
            tracked_cleanup_paths.extend(profile.prepared.cleanup_paths)
            if profile.prepared.owns_temp_audio:
                tracked_owned_refs.append(profile.prepared.ref_audio_path)

    _run_in_ml_thread(_build_all_profiles)

    # Phase 2: abort-on-error — rollback temp files built during this walk
    if errors:
        for p in tracked_cleanup_paths:
            try:
                os.remove(p)
            except OSError:
                pass
        for p in tracked_owned_refs:
            if p.startswith(tempfile.gettempdir()):
                try:
                    os.remove(p)
                except OSError:
                    pass
        log.warning("/reload aborted: %d errors, %.1fs", len(errors), time.time() - t0)
        return JSONResponse({"status": "failed", "errors": errors}, status_code=500)

    # Phase 3: commit under _model_lock — add/update always; prune only on request.
    removed: list[str] = []
    with _model_lock:
        for profile in new_profiles:
            VOICES[profile.name] = profile
        if prune:
            # Evict gallery voices (session_id is None) whose JSON is gone from disk.
            # Session-cloned voices (session_id set) are exempt — managed via DELETE /session.
            prunable = [
                name for name, prof in VOICES.items()
                if prof.session_id is None and name not in on_disk_names
            ]
            for name in prunable:
                profile = VOICES.pop(name)
                for path in profile.prepared.cleanup_paths:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                if profile.prepared.owns_temp_audio:
                    try:
                        os.remove(profile.prepared.ref_audio_path)
                    except OSError:
                        pass
                removed.append(name)
        reloaded = sorted(VOICES.keys())

    log.info(
        "/reload: %d voices loaded, %d removed, 0 errors, %.1fs",
        len(reloaded), len(removed), time.time() - t0,
    )
    return {"status": "ok", "reloaded": reloaded, "removed": sorted(removed), "errors": []}


_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _resolve_bind_host(host: str, *, allow_clone: bool, bind_public: bool) -> str:
    """Decide the actual bind address (audit L2).

    --allow-clone always forces loopback (clone endpoints must never be
    LAN-reachable). Otherwise a non-loopback host requires the explicit
    --bind-public opt-in.
    """
    if allow_clone and host not in _LOOPBACK_HOSTS:
        log.info("local mutation permission: binding to 127.0.0.1 for security")
        return "127.0.0.1"
    if host not in _LOOPBACK_HOSTS and not bind_public:
        raise SystemExit(
            f"refusing to bind {host}: non-loopback binds expose the GPU to the "
            "network. Re-run with --bind-public if this is intentional."
        )
    return host


def _selected_backends(with_17b: bool) -> set[str]:
    raw = os.environ.get("AFTERWORDS_BACKENDS", "").strip()
    selected = {name.strip() for name in raw.split(",") if name.strip()} if raw else {"qwen3-0.6b"}
    if with_17b:
        selected.add("qwen3-1.7b")
    unknown = selected - set(backends.names())
    if unknown or not selected:
        raise ValueError(f"invalid AFTERWORDS_BACKENDS selection: {sorted(unknown)}")
    return selected


def main():
    parser = argparse.ArgumentParser(description="Afterwords TTS server (MLX)")
    parser.add_argument("--port", type=int, default=7860)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--voices-dir", help="Use an existing isolated voice directory instead of the bundled gallery")
    parser.add_argument("--allow-reload", action="store_true",
                        help="Enable local gallery reload without upload cloning (loopback only)")
    parser.add_argument("--no-warmup", action="store_true", help="Skip warmup synthesis")
    parser.add_argument(
        "--allow-clone",
        action="store_true",
        help="Enable /clone, POST /synthesize, DELETE /session (binds to 127.0.0.1)",
    )
    parser.add_argument(
        "--with-1.7b",
        dest="with_17b",
        action="store_true",
        help="Also register qwen3-1.7b (default: 0.6b only)",
    )
    parser.add_argument(
        "--bind-public",
        action="store_true",
        help="Allow binding a non-loopback address (exposes synthesis to the network)",
    )
    args = parser.parse_args()

    global DEFAULT_VOICE, _clone_enabled, _reload_enabled, _ml_executor, _enforce_host_check, _VOICES_DIR
    if args.voices_dir is not None:
        voice_dir = os.path.realpath(os.path.expanduser(args.voices_dir))
        if not os.path.isdir(voice_dir):
            parser.error('--voices-dir must name an existing directory')
        _VOICES_DIR = voice_dir
    _clone_enabled = args.allow_clone
    _reload_enabled = args.allow_reload
    args.host = _resolve_bind_host(
        args.host, allow_clone=(args.allow_clone or args.allow_reload), bind_public=args.bind_public
    )
    _enforce_host_check = args.host in ("127.0.0.1", "localhost", "::1")

    # Spin up the dedicated MLX thread BEFORE any backend loading so that all Metal
    # stream IDs (0, 1, 2, …) are created in the same thread that will later run synthesis.
    _ml_executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="mlx"
    )

    # 1. Register backends (0.6b always; 1.7b only with --with-1.7b).
    backends.register_all(with_17b=args.with_17b)
    log.info("registered backends: %s", backends.names())

    # Only the baseline is selected by default; experiments require explicit opt-in.
    selected = _selected_backends(args.with_17b)
    _backend_states.clear()
    for bname in backends.names():
        _backend_states[bname] = {
            "state": "registered", "available": None, "loaded": False, "error": None,
        }
    for bname in sorted(selected):
        b = backends.get(bname)
        state = _backend_states[bname]
        t0 = time.time()
        log.info("loading backend %s (%s)...", bname, b.display_name)
        try:
            _run_in_ml_thread(b.load)
            reason = getattr(b, "_unavailable_reason", None)
            if reason:
                raise RuntimeError(reason)
        except Exception as exc:
            state.update(state="failed", available=False, error=str(exc))
            log.error("backend %s failed to load: %s", bname, exc, exc_info=True)
            raise SystemExit(1)
        state.update(state="loaded", available=True, loaded=True)
        log.info("backend %s loaded in %.1fs", bname, time.time() - t0)

    # 3. Walk voices/*.json — prepare_voice() calls may touch Metal, so run in the MLX thread.
    _run_in_ml_thread(_load_voice_profiles)

    # 4. Prune voices whose ref audio vanished between load attempts (defensive).
    missing = [v for v, p in VOICES.items() if not os.path.exists(p.ref_audio)]
    for vname in missing:
        log.warning("Reference audio not found for '%s' — skipping", vname)
        del VOICES[vname]
    if not VOICES:
        log.error("No voices available — add ref WAVs to voices/")
        raise SystemExit(1)
    if DEFAULT_VOICE not in VOICES:
        DEFAULT_VOICE = next(iter(VOICES))
        log.warning("Default voice pruned — using '%s'", DEFAULT_VOICE)

    log.info("afterwords starting on %s:%d", args.host, args.port)
    log.info("voices: %d loaded (default: %s)", len(VOICES), DEFAULT_VOICE)

    # Readiness requires successful synthesis unless explicitly disabled for diagnostics.
    if not args.no_warmup:
        try:
            _warmup()
        except Exception as exc:
            log.error("warmup failed; server is not ready: %s", exc)
            raise SystemExit(1)
    _ready.set()
    log.info("ready — %d voices, accepting requests", len(VOICES))

    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
