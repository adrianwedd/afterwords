#!/usr/bin/env python3
"""Check the latest spoken replies against the text they were meant to say.

The workers archive one text file per reply and one MP3 per spoken clip:
  - {voice}-{stamp}.txt: the whole reply
  - {voice}-{stamp}-c1.mp3, -c2.mp3, ...: the clips it was split into
Older replies are a single {voice}-{stamp}.mp3.

Today's clips are checked by default, or the newest day that has any. Each clip
is transcribed with faster-whisper and compared with its own part of the reply.
The report ends with the reference recordings of the voices that had bad clips.
These are measurements, not a listening verdict: the recogniser makes mistakes,
mostly on file paths, hashes and names.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from itertools import groupby
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from chunks import CHUNK_CHARS, chunk_text  # noqa: E402

VOICES_DIR = REPO / "voices"
# The managed worker splits replies at CHUNK_CHARS; the legacy hook used 200.
CHUNK_SIZES = (CHUNK_CHARS, 200)
# A reply still being spoken has clips to come, so do not call them missing yet.
IN_PROGRESS_SECONDS = 600
# Clips transcribed at once, one core each. Leaves two for the speech server.
WORKERS = max(1, min(8, (os.cpu_count() or 3) - 2))

DEFAULT_ARCHIVES = (
    Path.home() / ".claude" / "tts-archive",
    Path.home() / ".codex" / "tts-archive",
)

PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("digits", re.compile(r"\d")),
    ("urls", re.compile(r"https?://|www\.", re.IGNORECASE)),
    ("code_fences", re.compile(r"```")),
    ("all_caps", re.compile(r"\b[A-Z]{3,}\b")),
    ("em_dash", re.compile(r"\u2014|--")),
)

NUMBER_WORDS = {word: str(n) for n, word in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve".split())}
# Too common to be evidence that a voice is repeating its reference recording.
COMMON_WORDS = frozenset(
    "a about all am an and any are as at be been but by can could did do does for from get go got had has "
    "have he her here him his how i if in into is it its just like me more my no not now of off oh ok on "
    "one or our out over she should so some than that the their them then there these they this those to "
    "too two up us was we well were what when where which who why will with would yes you your".split())


@dataclass
class Pair:
    audio: Path
    text_path: Path | None
    voice: str
    stamp: str
    expected: str = ""
    transcript: str = ""
    similarity: float | None = None
    word_error_rate: float | None = None
    length_bucket: str = ""
    patterns: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    clip: int | None = None
    # Texts this clip may hold, when more than one split fits the clip count.
    candidates: list[str] = field(default_factory=list)
    leaked: list[str] = field(default_factory=list)
    missing: bool = False
    spelled_out: bool = False

    @property
    def ok(self) -> bool:
        if self.issues:
            return False
        if self.spelled_out or self.similarity is None or self.word_error_rate is None:
            return True
        return self.similarity >= 0.78 and self.word_error_rate <= 0.35


def normalize_words(text: str) -> list[str]:
    text = text.lower().replace("\u2019", "'").replace("'", "")
    return [NUMBER_WORDS.get(word, word) for word in re.findall(r"[^\W_]+", text)]


def word_error_rate(expected: list[str], actual: list[str]) -> float:
    if not expected:
        return 0.0 if not actual else 1.0

    prev = list(range(len(actual) + 1))
    for i, expected_word in enumerate(expected, 1):
        cur = [i]
        for j, actual_word in enumerate(actual, 1):
            cost = 0 if expected_word == actual_word else 1
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost))
        prev = cur
    return prev[-1] / len(expected)


def length_bucket(text: str) -> str:
    n = len(normalize_words(text))
    if n <= 20:
        return "short"
    if n <= 80:
        return "medium"
    return "long"


def pattern_names(text: str) -> list[str]:
    return [name for name, pattern in PATTERNS if pattern.search(text)]


def split_voice_stamp(stem: str) -> tuple[str, str]:
    """Split a reply name. Workers may add a PID and a random number to the time."""
    match = re.match(r"^(.+)-(\d{8}-\d{6})(?:-\d+)*$", stem)
    if not match:
        return stem, ""
    return match.group(1), match.group(2)


def split_clip(stem: str) -> tuple[str, int | None]:
    match = re.match(r"^(.+)-c(\d+)$", stem)
    return (match.group(1), int(match.group(2))) if match else (stem, None)


def choose_day(archive_dirs: list[Path], today: str) -> str:
    """Today if anything was spoken today, otherwise the newest day with clips."""
    days = {
        split_voice_stamp(split_clip(audio.stem)[0])[1][:8]
        for archive_dir in archive_dirs if archive_dir.exists()
        for audio in archive_dir.glob("*.mp3")
    } - {""}
    return today if today in days or not days else max(days)


def fitting_splits(text: str, highest: int) -> list[list[str]]:
    """Ways of splitting the reply that could have produced this many clips."""
    splits: list[list[str]] = []
    for size in CHUNK_SIZES:
        chunks = chunk_text(text, size)
        if len(chunks) >= highest and chunks not in splits:
            splits.append(chunks)
    return sorted(splits, key=len)


def pair_reply(base: Path, voice: str, stamp: str, clips: dict[int | None, Path], now: float,
               heard: dict[int, str] | None = None) -> list[Pair]:
    """Pair one reply's clips with the part of its text each should have said."""
    text_path = base.with_name(base.name + ".txt")
    has_text = text_path.exists()
    text = text_path.read_text(encoding="utf-8").strip() if has_text else ""
    numbers = [n for n in clips if n is not None]
    splits = fitting_splits(text, max(numbers)) if numbers and text else []

    if splits and heard:
        # All clips in a reply used the same worker. Missing tails can make
        # legacy replies look complete under the newer, larger chunk size.
        def error(chunks):
            return sum(word_error_rate(normalize_words(chunks[n-1]), normalize_words(words))
                       for n, words in heard.items() if words)
        splits = [min(splits, key=error)]

    pairs: list[Pair] = []
    for number, audio in sorted(clips.items(), key=lambda item: item[0] or 0):
        pair = Pair(audio=audio, text_path=text_path if has_text else None,
                    voice=voice, stamp=stamp, clip=number)
        if not has_text:
            pair.issues.append("missing sidecar text")
        elif not text:
            pair.issues.append("empty sidecar text")
        elif number is None:
            pair.candidates = [text]
        elif splits:
            pair.candidates = list(dict.fromkeys(chunks[number - 1] for chunks in splits))
        else:
            pair.issues.append("more clips than the text splits into")
        pairs.append(pair)

    if splits:
        in_progress = now - text_path.stat().st_mtime < IN_PROGRESS_SECONDS
        # The split closest to the clips we have claims the fewest missing ones.
        chunks = min(splits, key=len)
        for number, chunk in enumerate(chunks, 1):
            if number in clips or (in_progress and number > max(numbers)):
                continue
            pairs.append(Pair(audio=base.with_name(f"{base.name}-c{number}.mp3"), text_path=text_path,
                              voice=voice, stamp=stamp, clip=number, candidates=[chunk],
                              missing=True, issues=["clip was never saved"]))

    for pair in pairs:
        pair.expected = pair.candidates[0] if pair.candidates else ""
        pair.length_bucket = length_bucket(pair.expected)
        pair.patterns = pattern_names(pair.expected)
    return sorted(pairs, key=lambda pair: pair.clip or 0)


def discover_pairs(archive_dirs: list[Path], day: str | None = None, voice: str | None = None,
                   now: float | None = None) -> list[Pair]:
    """Pair archived clips with their text, optionally for one YYYYMMDD day or voice."""
    replies: dict[Path, dict[int | None, Path]] = defaultdict(dict)
    for archive_dir in archive_dirs:
        if not archive_dir.exists():
            continue
        for audio in archive_dir.glob("*.mp3"):
            reply, clip = split_clip(audio.stem)
            reply_voice, stamp = split_voice_stamp(reply)
            if (day and stamp[:8] != day) or (voice and reply_voice != voice):
                continue
            audio = audio.resolve()
            replies[audio.with_name(reply)][clip] = audio

    now = time.time() if now is None else now
    pairs: list[Pair] = []
    for base in sorted(replies, key=lambda path: (split_voice_stamp(path.name)[1], path.name)):
        pairs.extend(pair_reply(base, *split_voice_stamp(base.name), replies[base], now))
    return pairs


def transcribe(audio: Path, model, lang: str | None) -> str:
    kwargs = {"language": lang} if lang else {}
    segments, _ = model.transcribe(str(audio), **kwargs)
    return " ".join(segment.text.strip() for segment in segments).strip()


def leaked_words(expected: list[str], heard: list[str], reference: list[str]) -> list[str]:
    """Extra words in the clip that the voice's reference recording also says."""
    extra = Counter(heard) - Counter(expected)
    return [word for word in dict.fromkeys(heard)
            if word in extra and word in reference and word not in COMMON_WORDS
            and not word.isdigit() for _ in range(extra[word])]


def stuttered_words(expected: list[str], heard: list[str]) -> list[str]:
    """Words the clip repeats back to back when its text does not: 'pop pop pop'."""
    def runs(words: list[str]) -> list[tuple[str, int]]:
        counted = ((word, len(list(run))) for word, run in groupby(words))
        # Hashes and links repeat characters and "slash" when read out correctly.
        return [(word, n) for word, n in counted
                if word.isalpha() and word != "slash" and n >= (2 if len(word) > 1 else 3)]

    intended = {word for word, _ in runs(expected)}
    return [word for word, n in runs(heard) if word not in intended for _ in range(n)]


def resolve_replies(pairs: list[Pair], now: float) -> list[Pair]:
    groups = defaultdict(list)
    for pair in pairs:
        groups[pair.text_path].append(pair)
    resolved = []
    for path, group in groups.items():
        if not path or not all(p.clip for p in group):
            resolved.extend(group)
            continue
        saved = {p.clip: p for p in group if not p.missing}
        first = group[0]
        reply = pair_reply(path.with_suffix(""), first.voice, first.stamp,
                           {n: p.audio for n, p in saved.items()}, now,
                           {n: p.transcript for n, p in saved.items()})
        for pair in reply:
            if not pair.missing:
                original = saved[pair.clip]
                pair.transcript = original.transcript
                pair.issues.extend(i for i in original.issues if i not in pair.issues)
        resolved.extend(reply)
    return resolved


def spelling_matches(text: str, heard: list[str]) -> bool:
    # Only ignore boundaries and spoken punctuation present in the source.
    for symbol, word in ((".", "dot"), ("/", "slash"), ("_", "underscore"),
                         ("-", "dash"), (":", "colon")):
        if word in heard:
            text = text.replace(symbol, f" {word} ")
    return "".join(normalize_words(text)) == "".join(heard)


def score_pair(pair: Pair, model, lang: str | None, reference_text: str = "") -> None:
    if not pair.candidates or pair.missing:
        return
    if model is not None:
        pair.transcript = transcribe(pair.audio, model, lang)
    if not pair.transcript:
        pair.issues.append("empty whisper output")
        return

    actual_words = normalize_words(pair.transcript)
    pair.expected = min(pair.candidates,
                        key=lambda text: word_error_rate(normalize_words(text), actual_words))
    pair.length_bucket = length_bucket(pair.expected)
    pair.patterns = pattern_names(pair.expected)
    expected_words = normalize_words(pair.expected)
    pair.similarity = SequenceMatcher(None, expected_words, actual_words).ratio()
    pair.word_error_rate = word_error_rate(expected_words, actual_words)
    pair.leaked = leaked_words(expected_words, actual_words, normalize_words(reference_text))

    if pair.leaked:
        pair.issues.append(f"words from the reference recording: {' '.join(pair.leaked)}")
    stutter = [word for word in stuttered_words(expected_words, actual_words) if word not in pair.leaked]
    if stutter:
        pair.issues.append(f"repeated words: {' '.join(stutter)}")
    if not pair.issues and len(expected_words) >= 5:
        for offset in range(1, min(6, len(actual_words) - 3)):
            if (actual_words[offset:offset+5] == expected_words[:5]
                    and any(w not in COMMON_WORDS for w in actual_words[:offset])):
                pair.issues.append("unexpected opening: " + " ".join(actual_words[:offset]))
                break
    if pair.similarity >= 0.78 and pair.word_error_rate <= 0.35:
        return
    # Paths and hashes are heard as many short words. The letters still line up.
    pair.spelled_out = spelling_matches(pair.expected, actual_words)
    if pair.spelled_out:
        return
    if pair.similarity < 0.78:
        pair.issues.append(f"low similarity: {pair.similarity:.2f}")
    if pair.word_error_rate > 0.35:
        pair.issues.append(f"high WER: {pair.word_error_rate:.2f}")


def load_profile(voice: str, voices_dir: Path = VOICES_DIR) -> dict:
    try:
        return json.loads((voices_dir / f"{voice}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def check_references(pairs: list[Pair], model=None, lang: str | None = None,
                     voices_dir: Path = VOICES_DIR) -> list[dict[str, object]]:
    """Measure the reference recording of every voice that had a bad clip."""
    by_voice: dict[str, list[Pair]] = defaultdict(list)
    for pair in pairs:
        by_voice[pair.voice].append(pair)

    rows: list[dict[str, object]] = []
    for voice, clips in by_voice.items():
        flagged = [pair for pair in clips if not pair.ok]
        if not flagged:
            continue
        row: dict[str, object] = {"voice": voice, "clips": len(clips), "flagged": len(flagged),
                                  "leaked_clips": sum(1 for pair in clips if pair.leaked), "notes": []}
        rows.append(row)
        notes: list[str] = row["notes"]
        profile = load_profile(voice, voices_dir)
        wav = voices_dir / str(profile.get("reference_audio") or f"{voice}-ref.wav")
        row["reference"] = safe_path(wav)
        if not wav.is_file():
            notes.append("reference recording not found")
            continue
        older = sum(1 for pair in clips if not pair.missing and pair.audio.stat().st_mtime < wav.stat().st_mtime)
        if older:
            notes.append(f"reference replaced after {older} of these clips were made")
        try:
            import soundfile
            from expressive.audio_audit import waveform
            audio, rate = soundfile.read(str(wav))
            measured = waveform(audio.mean(axis=1) if audio.ndim > 1 else audio, rate)
        except Exception as exc:
            notes.append(f"could not measure the recording: {exc}")
        else:
            row["seconds"] = round(measured["duration_seconds"], 1)
            row["longest_silence"] = round(measured["longest_silence_seconds"], 1)
            if measured["longest_silence_seconds"] >= 1.5:
                notes.append(f"{row['longest_silence']}s of silence inside the recording")
        row["reference_text"] = str(profile.get("reference_text") or "")
        if not row["reference_text"]:
            notes.append("profile has no transcript")
        if model is not None:
            row["heard"] = transcribe(wav, model, lang)
            wer = word_error_rate(normalize_words(row["reference_text"]), normalize_words(row["heard"]))
            row["transcript_error"] = round(wer, 2)
            if wer > 0.2:
                notes.append(f"transcript does not match the recording (WER {wer:.2f})")
    return sorted(rows, key=lambda row: row["flagged"] / row["clips"], reverse=True)


def summarize(pairs: list[Pair]) -> dict[str, object]:
    buckets: dict[str, dict[str, int]] = {}
    patterns: dict[str, dict[str, int]] = {}
    voices: dict[str, dict[str, int]] = {}

    def add(target: dict[str, dict[str, int]], key: str, pair: Pair) -> None:
        row = target.setdefault(key, {"total": 0, "ok": 0, "flagged": 0})
        row["total"] += 1
        if pair.ok:
            row["ok"] += 1
        else:
            row["flagged"] += 1

    for pair in pairs:
        add(voices, pair.voice, pair)
        add(buckets, pair.length_bucket or "unknown", pair)
        if pair.patterns:
            for pattern in pair.patterns:
                add(patterns, pattern, pair)
        else:
            add(patterns, "plain", pair)

    return {
        "total": len(pairs),
        "ok": sum(1 for pair in pairs if pair.ok),
        "flagged": sum(1 for pair in pairs if not pair.ok),
        "by_voice": voices,
        "by_length": buckets,
        "by_pattern": patterns,
    }


def safe_path(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def pair_to_json(pair: Pair) -> dict[str, object]:
    return {
        "audio": safe_path(pair.audio),
        "text": safe_path(pair.text_path) if pair.text_path else None,
        "voice": pair.voice,
        "stamp": pair.stamp,
        "clip": pair.clip,
        "leaked": pair.leaked,
        "length_bucket": pair.length_bucket,
        "patterns": pair.patterns,
        "similarity": round(pair.similarity, 3) if pair.similarity is not None else None,
        "word_error_rate": round(pair.word_error_rate, 3) if pair.word_error_rate is not None else None,
        "issues": pair.issues,
        "expected": pair.expected,
        "transcript": pair.transcript,
    }


def render_text(pairs: list[Pair], references: list[dict[str, object]] | None = None,
                scope: str = "all days") -> str:
    summary = summarize(pairs)
    lines = [
        f"clips from {scope}: {summary['total']} total, {summary['ok']} ok, {summary['flagged']} flagged",
        "",
        "by voice:",
    ]
    for name, row in sorted(summary["by_voice"].items()):
        lines.append(f"  {name}: {row['ok']} ok, {row['flagged']} flagged ({row['total']} total)")
    lines.append("")
    lines.append("by length:")
    for name, row in sorted(summary["by_length"].items()):
        lines.append(f"  {name}: {row['ok']} ok, {row['flagged']} flagged ({row['total']} total)")
    lines.append("")
    lines.append("by pattern:")
    for name, row in sorted(summary["by_pattern"].items()):
        lines.append(f"  {name}: {row['ok']} ok, {row['flagged']} flagged ({row['total']} total)")

    flagged = [pair for pair in pairs if not pair.ok]
    if flagged:
        lines.append("")
        lines.append("flagged:")
        for pair in flagged:
            score = "not scored"
            if pair.similarity is not None and pair.word_error_rate is not None:
                score = f"sim={pair.similarity:.2f}, wer={pair.word_error_rate:.2f}"
            lines.append(f"  {safe_path(pair.audio)} ({score})")
            for issue in pair.issues:
                lines.append(f"    - {issue}")
            if pair.expected and pair.transcript:
                lines.append(f"    expected:   {pair.expected[:120]}")
                lines.append(f"    transcript: {pair.transcript[:120]}")

    if references:
        lines.append("")
        lines.append("reference recordings behind the flagged clips:")
        for row in references:
            lines.append(f"  {row['reference']}: {row['flagged']} of {row['clips']} clips flagged, "
                         f"{row['leaked_clips']} repeating the reference")
            if "seconds" in row:
                lines.append(f"    {row['seconds']}s long, longest silence {row['longest_silence']}s")
            for note in row["notes"]:
                lines.append(f"    - {note}")
            if row.get("reference_text"):
                lines.append(f"    transcript: {str(row['reference_text'])[:120]}")
            if row.get("heard"):
                lines.append(f"    heard:      {str(row['heard'])[:120]}")

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    when = parser.add_mutually_exclusive_group()
    when.add_argument("--date", metavar="YYYY-MM-DD", type=date.fromisoformat, help="Check one day instead of the latest")
    when.add_argument("--all", action="store_true", help="Check the whole archive (slow)")
    parser.add_argument("--voice", help="Check one voice only")
    parser.add_argument(
        "--archive-dir",
        action="append",
        type=Path,
        help="Archive directory to scan. Repeatable. Defaults to Claude and Codex archives.",
    )
    parser.add_argument("--model", default="base.en", help="Whisper model name (default: base.en)")
    parser.add_argument("--lang", default="en", help="Whisper language hint; empty disables hint")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of text")
    parser.add_argument(
        "--no-transcribe",
        action="store_true",
        help="Only check that clips and text pair up; do not run Whisper.",
    )
    args = parser.parse_args(argv)

    archive_dirs = args.archive_dir or list(DEFAULT_ARCHIVES)
    archive_dirs = [path.expanduser().resolve() for path in archive_dirs]
    if args.all:
        day, scope = None, "all days"
    else:
        day = f"{args.date or date.today():%Y%m%d}"
        if not args.date:
            day = choose_day(archive_dirs, day)
        scope = f"{day[:4]}-{day[4:6]}-{day[6:]}"
    pairs = discover_pairs(archive_dirs, day, args.voice)
    if not pairs:
        print(f"no archived MP3 files found for {scope}", file=sys.stderr)
        return 2

    model = None
    lang = args.lang or None
    if not args.no_transcribe:
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            print("faster-whisper not installed. pip install faster-whisper", file=sys.stderr)
            return 2

        print(f"loading whisper {args.model}...", file=sys.stderr)
        model = WhisperModel(args.model, compute_type="int8", cpu_threads=1, num_workers=WORKERS)
        spoken = {pair.voice: str(load_profile(pair.voice).get("reference_text") or "") for pair in pairs}

        def score(pair: Pair) -> None:
            try:
                if pair.candidates and not pair.missing:
                    pair.transcript = transcribe(pair.audio, model, lang)
            except Exception as exc:
                pair.issues.append(f"transcription error: {exc}")

        with ThreadPoolExecutor(WORKERS) as pool:
            list(pool.map(score, pairs))
        pairs = resolve_replies(pairs, time.time())
        for pair in pairs:
            if not pair.issues:
                score_pair(pair, None, lang, spoken[pair.voice])

    references = check_references(pairs, model, lang)
    if args.json:
        print(json.dumps({"scope": scope, "summary": summarize(pairs), "references": references,
                          "pairs": [pair_to_json(p) for p in pairs]}, indent=2))
    else:
        print(render_text(pairs, references, scope))

    return 1 if any(not pair.ok for pair in pairs) else 0


if __name__ == "__main__":
    raise SystemExit(main())
