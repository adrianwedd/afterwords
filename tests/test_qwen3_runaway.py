"""Qwen3 runaway-generation guard.

Qwen3 sometimes never emits its end-of-speech token. mlx-audio then generates
until its per-request cap of max(75, 6 x text tokens) codec frames, and the
clip is a word loop or dead air (2026-12-24 investigation: 3 of 111 controlled
syntheses, each exactly cap-length; the archived 47.0 s glitch had a 47.04 s
cap). The backend must recognise a cap-length clip and re-sample it.
"""
from __future__ import annotations

import os
import sys
import types

import numpy as np
import pytest
import soundfile as sf

from backends.base import PreparedVoice
from backends.qwen3 import Qwen3Backend, _runaway_cap_seconds

SR = 24000


class _Tokenizer:
    def __init__(self, n_tokens: int):
        self.n_tokens = n_tokens

    def encode(self, text: str) -> list[int]:
        return [0] * self.n_tokens


class _Model:
    def __init__(self, n_tokens: int):
        self.tokenizer = _Tokenizer(n_tokens)


@pytest.fixture
def run(monkeypatch):
    """Return run(durations, model) -> (audio_seconds, calls)."""
    def _run(durations: list[float], model: object):
        calls: list[dict] = []
        remaining = list(durations)

        def fake_generate_audio(**kwargs):
            calls.append(kwargs)
            seconds = remaining.pop(0) if len(remaining) > 1 else remaining[0]
            out = os.path.join(kwargs["output_path"], "out_000.wav")
            sf.write(out, np.zeros(int(round(seconds * SR)), dtype=np.float32), SR)

        pkg = types.ModuleType("mlx_audio")
        tts_pkg = types.ModuleType("mlx_audio.tts")
        gen_mod = types.ModuleType("mlx_audio.tts.generate")
        gen_mod.generate_audio = fake_generate_audio
        pkg.tts = tts_pkg
        tts_pkg.generate = gen_mod
        monkeypatch.setitem(sys.modules, "mlx_audio", pkg)
        monkeypatch.setitem(sys.modules, "mlx_audio.tts", tts_pkg)
        monkeypatch.setitem(sys.modules, "mlx_audio.tts.generate", gen_mod)

        backend = Qwen3Backend("0.6B")
        backend._model = model
        prepared = PreparedVoice(ref_audio_path="unused.wav", ref_text="ref", extras={}, data=b"RIFF")
        audio, sr = backend.synthesize("some text", prepared, "en")
        return len(audio) / sr, calls
    return _run


def test_cap_matches_the_library_formula():
    # 98 text tokens -> 588 codec frames -> 47.04 s: the archived glitch clip.
    assert _runaway_cap_seconds(_Model(98), "x") == pytest.approx(47.04)
    # Short text floors at 75 frames; long text stops at the 1200-frame limit.
    assert _runaway_cap_seconds(_Model(3), "x") == pytest.approx(6.0)
    assert _runaway_cap_seconds(_Model(500), "x") == pytest.approx(96.0)


def test_normal_clip_is_synthesised_once(run):
    seconds, calls = run([27.9], _Model(98))
    assert len(calls) == 1
    assert seconds == pytest.approx(27.9)


def test_cap_length_clip_is_resampled(run):
    seconds, calls = run([47.04, 29.9], _Model(98))
    assert len(calls) == 2
    assert seconds == pytest.approx(29.9)


def test_gives_up_after_bounded_attempts_and_still_returns_audio(run):
    seconds, calls = run([47.04], _Model(98))
    assert len(calls) == 3
    assert seconds == pytest.approx(47.04)


def test_model_without_tokenizer_is_never_retried(run):
    # Fail safe: if the cap cannot be computed, behave exactly as before.
    _, calls = run([47.04], object())
    assert len(calls) == 1
