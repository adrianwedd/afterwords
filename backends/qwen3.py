"""Qwen3-TTS backend via mlx-audio. Handles 0.6B and 1.7B variants."""
from __future__ import annotations

import glob
import logging
import os
import tempfile
from typing import Mapping

import numpy as np
import soundfile as sf

from .base import BackendBase, PreparedVoice, RefTextPolicy, _read_only

log = logging.getLogger("backends.qwen3")

_MODEL_IDS = {
    "0.6B": "mlx-community/Qwen3-TTS-12Hz-0.6B-Base-8bit",
    "1.7B": "mlx-community/Qwen3-TTS-12Hz-1.7B-Base-8bit",
}


# Immutable Hub revisions checked with `hf models info` on 2026-10-05.
_MODEL_REVISIONS = {
    "0.6B": "50f45ef0047cde7e84c2ef04326acb8ada2436a7",
    "1.7B": "e7dd0585652209fa0d7783659aad4e8a324de11c",
}


# --- Runaway-generation guard ------------------------------------------------
# Qwen3 occasionally never samples its end-of-speech token. mlx-audio's ICL path
# (qwen3_tts._generate_icl) then runs to its cap of max(75, 6 x text tokens)
# codec frames, bounded by generate_audio's max_tokens, and the clip is a word
# loop or dead air. A clip that is exactly cap-length is therefore a failed
# sample, not speech: re-sample it. The constants mirror the pinned mlx-audio;
# if the library's formula changes the guard simply stops firing.
_CODEC_FRAMES_PER_SECOND = 12.5
_MAX_CODEC_FRAMES = 1200
_MIN_CODEC_FRAMES = 75
_CODEC_FRAMES_PER_TEXT_TOKEN = 6
_RUNAWAY_TOLERANCE_S = 0.1
_SYNTH_ATTEMPTS = 3


def _runaway_cap_seconds(model: object, text: str) -> float | None:
    """Length of a clip that ran to mlx-audio's cap, or None if unknowable."""
    tokenizer = getattr(model, "tokenizer", None)
    if tokenizer is None:
        return None
    try:
        text_tokens = len(tokenizer.encode(text))
    except Exception:  # an unknown tokenizer must never break synthesis
        return None
    frames = min(_MAX_CODEC_FRAMES, max(_MIN_CODEC_FRAMES, text_tokens * _CODEC_FRAMES_PER_TEXT_TOKEN))
    return frames / _CODEC_FRAMES_PER_SECOND


class Qwen3Backend(BackendBase):
    display_name_template = "Qwen3-TTS {size}"
    sample_rate = 24000
    ref_text_policy = RefTextPolicy.REQUIRED  # our cloning path always uses ref_text
    supported_langs = ("en", "zh", "ja", "ko", "es", "fr", "de", "it", "pt", "ru")

    def __init__(self, size: str):
        super().__init__()
        if size not in _MODEL_IDS:
            raise ValueError(f"Qwen3 size must be one of {list(_MODEL_IDS)}")
        self.size = size
        self.name = f"qwen3-{size.lower()}"
        self.display_name = self.display_name_template.format(size=size)
        self.model_id = _MODEL_IDS[size]
        self.model_revision = _MODEL_REVISIONS[size]
        self._model = None
        self._unavailable_reason: str | None = None

    def load(self) -> None:
        def _do():
            try:
                from mlx_audio.tts import load_model
            except ImportError as exc:
                # Primary cloning path — log at ERROR (not WARNING) so operators
                # see this clearly in `afterwords logs`. The most common cause is a
                # broken venv after a brew Python minor-version bump; see CLAUDE.md.
                self._unavailable_reason = (
                    f"mlx-audio not importable ({exc}); "
                    "if Python was upgraded recently, run `bash setup.sh --server-only` "
                    "to rebuild the venv"
                )
                log.error("Qwen3 %s unavailable: %s", self.size, self._unavailable_reason)
                raise RuntimeError(self._unavailable_reason) from exc
            self._unavailable_reason = None
            log.info("loading %s ...", self.model_id)
            self._model = load_model(self.model_id, revision=self.model_revision)
        self._ensure_loaded(_do)

    def validate_extras(self, extras: Mapping[str, object]) -> None:
        # Qwen3 has no per-voice extras we consume today.
        unknown = set(extras) - set()
        if unknown:
            raise ValueError(f"Qwen3 does not accept extras: {sorted(unknown)}")

    def prepare_voice(
        self,
        ref_audio_path: str,
        ref_text: str | None,
        extras: Mapping[str, object],
    ) -> PreparedVoice:
        if not ref_text:
            raise ValueError("Qwen3 REQUIRES ref_text for cloning")
        # Read ref bytes now so synthesize() never re-reads from disk. Closes the
        # DELETE /session ↔ in-flight synth TOCTOU race (same pattern as Chatterbox).
        with open(ref_audio_path, "rb") as fh:
            ref_bytes = fh.read()
        return PreparedVoice(
            ref_audio_path=ref_audio_path,
            ref_text=ref_text,
            extras=_read_only({}),
            data=ref_bytes,
        )

    def synthesize(
        self,
        text: str,
        prepared: PreparedVoice,
        lang: str,
    ) -> tuple[np.ndarray, int]:
        if self._model is None:
            if self._unavailable_reason:
                raise RuntimeError(f"Qwen3 {self.size} is unavailable: {self._unavailable_reason}")
            raise RuntimeError("Qwen3Backend.synthesize called before load()")
        if lang not in self.supported_langs:
            raise ValueError(
                f"qwen3 does not support lang={lang!r}; supported: {self.supported_langs}"
            )
        with tempfile.TemporaryDirectory() as tmpdir:
            # Use buffered bytes from prepare_voice() to avoid reading the original
            # file at synthesis time (guards against DELETE /session TOCTOU race).
            if prepared.data is not None:
                ref_path = os.path.join(tmpdir, "ref.wav")
                with open(ref_path, "wb") as fh:
                    fh.write(prepared.data)
            else:
                ref_path = prepared.ref_audio_path
            cap_s = _runaway_cap_seconds(self._model, text)
            for attempt in range(1, _SYNTH_ATTEMPTS + 1):
                out_dir = os.path.join(tmpdir, f"attempt-{attempt}")
                os.makedirs(out_dir)
                data, sr, segments = self._generate_once(text, ref_path, prepared.ref_text, lang, out_dir)
                seconds = len(data) / sr
                # Only a single-segment clip can be compared with the per-request cap.
                runaway = (
                    cap_s is not None and segments == 1
                    and seconds >= cap_s - _RUNAWAY_TOLERANCE_S
                )
                if not runaway:
                    break
                log.warning(
                    "qwen3: runaway generation (%.2fs clip hit the %.2fs cap, no end-of-speech) "
                    "on attempt %d/%d for %d chars",
                    seconds, cap_s, attempt, _SYNTH_ATTEMPTS, len(text),
                )
            return np.asarray(data, dtype=np.float32), sr

    def _generate_once(
        self, text: str, ref_path: str, ref_text: str | None, lang: str, out_dir: str,
    ) -> tuple[np.ndarray, int, int]:
        """One sampling pass. Returns (audio, sample_rate, segment_count)."""
        from mlx_audio.tts.generate import generate_audio
        generate_audio(
            text=text,
            model=self._model,
            ref_audio=ref_path,
            ref_text=ref_text,
            lang_code=lang,
            output_path=out_dir,
            file_prefix="out",
            verbose=False,
            max_tokens=_MAX_CODEC_FRAMES,
        )
        wavs = sorted(glob.glob(os.path.join(out_dir, "out_*.wav")))
        if not wavs:
            raise RuntimeError("Qwen3 produced no output")
        # Long inputs are split by generate_audio into out_0000.wav,
        # out_0001.wav, …; concatenate so the caller gets full audio.
        arrays = []
        sr = None
        for w in wavs:
            d, s = sf.read(w)
            if sr is None:
                sr = s
            elif s != sr:
                raise RuntimeError(
                    f"Qwen3 produced mismatched sample rates: {sr} vs {s}"
                )
            arrays.append(d)
        if len(arrays) > 1:
            log.info("qwen3: concatenated %d segments", len(arrays))
        data = arrays[0] if len(arrays) == 1 else np.concatenate(arrays)
        return data, sr, len(arrays)
