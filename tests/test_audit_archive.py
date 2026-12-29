from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import numpy as np
import pytest
import soundfile


SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "audit-archive.py"
SPEC = importlib.util.spec_from_file_location("audit_archive", SCRIPT)
audit_archive = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules["audit_archive"] = audit_archive
SPEC.loader.exec_module(audit_archive)


def test_word_error_rate_counts_insertions_deletions_and_substitutions():
    assert audit_archive.word_error_rate(["hello", "world"], ["hello", "there"]) == 0.5
    assert audit_archive.word_error_rate(["hello"], ["hello", "there"]) == 1.0
    assert audit_archive.word_error_rate(["hello", "there"], ["hello"]) == 0.5


def test_buckets_input_lengths():
    assert audit_archive.length_bucket("one two three") == "short"
    assert audit_archive.length_bucket("word " * 40) == "medium"
    assert audit_archive.length_bucket("word " * 100) == "long"


def test_detects_risky_text_patterns():
    text = "CALL 123 now -- see https://example.com and ```python"
    assert audit_archive.pattern_names(text) == [
        "digits",
        "urls",
        "code_fences",
        "all_caps",
        "em_dash",
    ]


def test_discovers_mp3_txt_pairs(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "picard-20260428-101112.mp3").write_bytes(b"fake")
    (archive / "picard-20260428-101112.txt").write_text("Make it so.", encoding="utf-8")

    pairs = audit_archive.discover_pairs([archive])

    assert len(pairs) == 1
    assert pairs[0].voice == "picard"
    assert pairs[0].stamp == "20260428-101112"
    assert pairs[0].expected == "Make it so."
    assert pairs[0].issues == []


LONG_REPLY = " ".join(f"Sentence number {n} says something ordinary about the weather today." for n in range(1, 13))


def archive_reply(folder: Path, name: str, text: str | None, clips) -> None:
    folder.mkdir(exist_ok=True)
    for clip in clips:
        (folder / f"{name}-c{clip}.mp3").write_bytes(b"fake")
    if text is not None:
        (folder / f"{name}.txt").write_text(text + "\n", encoding="utf-8")


class FakeWhisper:
    def __init__(self, heard: dict[str, str]):
        self.heard = heard

    def transcribe(self, path, **_):
        return [type("Segment", (), {"text": self.heard[Path(path).name]})()], None


@pytest.mark.parametrize("size", [200, 400])
def test_numbered_clips_pair_with_their_own_part_of_the_reply(tmp_path, size):
    chunks = audit_archive.chunk_text(LONG_REPLY, size)
    archive_reply(tmp_path, "ruby-rhod-20261229-131736-61827-28682", LONG_REPLY, range(1, len(chunks) + 1))

    pairs = audit_archive.discover_pairs([tmp_path])

    assert [pair.expected for pair in pairs] == chunks
    assert [pair.clip for pair in pairs] == list(range(1, len(chunks) + 1))
    assert {(pair.voice, pair.stamp) for pair in pairs} == {("ruby-rhod", "20261229-131736")}
    assert not any(pair.issues for pair in pairs)


def test_clip_ten_follows_clip_nine(tmp_path):
    archive_reply(tmp_path, "k-20261229-131736-1-2", " ".join([LONG_REPLY] * 3), range(1, 14))
    assert [pair.clip for pair in audit_archive.discover_pairs([tmp_path])][:11] == list(range(1, 12))


def test_a_clip_that_was_never_saved_is_flagged(tmp_path):
    chunks = audit_archive.chunk_text(LONG_REPLY, 200)
    present = [n for n in range(1, len(chunks) + 1) if n != 1]
    archive_reply(tmp_path, "k-20261229-131736-1-2", LONG_REPLY, present)

    flagged = [pair for pair in audit_archive.discover_pairs([tmp_path]) if not pair.ok]

    assert [(pair.clip, pair.expected, pair.issues) for pair in flagged] == [
        (1, chunks[0], ["clip was never saved"])]


def test_clips_still_to_come_are_not_called_missing(tmp_path):
    archive_reply(tmp_path, "k-20261229-131736-1-2", LONG_REPLY, [1, 2])
    written = (tmp_path / "k-20261229-131736-1-2.txt").stat().st_mtime
    assert all(pair.ok for pair in audit_archive.discover_pairs([tmp_path], now=written + 5))
    assert not all(pair.ok for pair in audit_archive.discover_pairs([tmp_path], now=written + 3600))


def test_clips_without_text_are_flagged(tmp_path):
    archive_reply(tmp_path, "k-20261229-131736-1-2", None, [1, 2])
    assert [pair.issues for pair in audit_archive.discover_pairs([tmp_path])] == [["missing sidecar text"]] * 2


def test_one_day_or_voice_can_be_selected(tmp_path):
    archive_reply(tmp_path, "k-20261228-101010-1-2", "Yesterday.", [1])
    archive_reply(tmp_path, "k-20261229-101010-1-2", "Today.", [1])
    archive_reply(tmp_path, "holly-20261229-101010-1-2", "Also today.", [1])

    assert {pair.expected for pair in audit_archive.discover_pairs([tmp_path], "20261229")} == {"Today.", "Also today."}
    assert [pair.expected for pair in audit_archive.discover_pairs([tmp_path], "20261229", "k")] == ["Today."]
    assert len(audit_archive.discover_pairs([tmp_path])) == 3


def test_default_day_is_today_or_else_the_newest(tmp_path):
    archive_reply(tmp_path, "k-20261227-101010-1-2", "Old.", [1])
    archive_reply(tmp_path, "k-20261228-101010-1-2", "Newer.", [1])
    assert audit_archive.choose_day([tmp_path], "20261229") == "20261228"
    assert audit_archive.choose_day([tmp_path], "20261227") == "20261227"


def score(expected: str, heard: str, reference: str = ""):
    pair = audit_archive.Pair(Path("x.mp3"), Path("x.txt"), "k", "", candidates=[expected])
    audit_archive.score_pair(pair, FakeWhisper({"x.mp3": heard}), "en", reference)
    return pair


def test_reference_words_leaking_into_a_long_clip_are_flagged():
    text = "No ticket has been closed, and the two that were waiting on review are still waiting on review this morning."
    pair = score(text, "Hot hot " + text, "He's hotter than hot heat. Hot hot hot!")
    assert pair.word_error_rate < 0.35 and pair.similarity > 0.78  # the totals alone would pass it
    assert pair.leaked == ["hot", "hot"]
    assert not pair.ok


def test_words_the_reply_asked_for_are_not_a_leak():
    assert score("The kettle is hot.", "The kettle is hot.", "Hot hot hot!").ok


def test_common_words_are_not_a_leak():
    assert score("Kettle is on the stove and rain has stopped now", "The kettle is on the stove and the rain has stopped now",
                 "The one and only").ok


def test_repeated_opening_words_are_flagged():
    text = "The research is real and its main conclusion is right, so build an instrument and learn to play it."
    assert score(text, "Pop, pop, pop, pop, " + text).issues == ["repeated words: pop pop pop pop"]
    assert score("It was very very cold", "It was very very cold").ok
    link = "The handover clean-up is finished and the checkout is clean again, see https://github.com for the rest of it."
    assert score(link, link.replace("https://github.com", "HTTPS colon slash slash github.com")).ok


def test_spelled_out_paths_are_not_flagged():
    pair = score("Fix tools/directory_radio/relay.mjs at 5b00f58d8 first", "Fix tools directory radio relay dot M J S at 5 B 0 0 F 5 8 D 8 first")
    assert pair.word_error_rate > 0.35
    assert pair.ok


def test_wrong_speech_is_still_flagged():
    assert not score("Nine of the builds passed this morning.", "Nobody calls me chicken.").ok


def test_report_ends_with_the_reference_behind_the_bad_clips(tmp_path):
    voices = tmp_path / "voices"
    voices.mkdir()
    for voice in ("ruby", "holly"):
        soundfile.write(voices / f"{voice}-ref.wav", np.full(24000, 0.1), 24000)
        (voices / f"{voice}.json").write_text(json.dumps(
            {"reference_audio": f"{voice}-ref.wav", "reference_text": "Hot hot hot!"}))
    clips = tmp_path / "clips"
    archive_reply(clips, "ruby-20261229-101010-1-2", "Fine.", [1])
    archive_reply(clips, "holly-20261229-101010-1-2", "Fine.", [1])
    os.utime(clips / "ruby-20261229-101010-1-2-c1.mp3", (1, 1))
    pairs = audit_archive.discover_pairs([clips])
    for pair in pairs:
        if pair.voice == "ruby":
            pair.issues.append("words from the reference recording: hot")

    rows = audit_archive.check_references(pairs, FakeWhisper({"ruby-ref.wav": "Something else entirely"}), "en", voices)

    assert [row["voice"] for row in rows] == ["ruby"]
    assert "reference replaced after 1 of these clips were made" in rows[0]["notes"]
    assert any("transcript does not match" in note for note in rows[0]["notes"])
    report = audit_archive.render_text(pairs, rows, "2026-12-29")
    assert report.index("flagged:") < report.index("reference recordings behind the flagged clips:")


def test_similar_letters_cannot_reverse_meaning():
    assert not score("It is incompatible.", "It was compatible.").ok


@pytest.mark.parametrize("opening", ["Nobody calls me", "Hot"])
def test_unrequested_opening_without_current_reference_match(opening):
    assert not score(LONG_REPLY, opening + " " + LONG_REPLY).ok


@pytest.mark.parametrize("size,missing", [(200, [4, 5]), (400, [])])
def test_select_split_across_surviving_clips(tmp_path, size, missing):
    archive_reply(tmp_path, "k-20261229-131736-1-2", LONG_REPLY, [1, 2, 3])
    chunks = audit_archive.chunk_text(LONG_REPLY, size)
    pairs = audit_archive.discover_pairs([tmp_path])
    for pair in pairs:
        pair.transcript = chunks[pair.clip - 1]
    assert len(audit_archive.resolve_replies(pairs, 0)) == 3
    resolved = audit_archive.resolve_replies(pairs, float("inf"))
    assert [p.clip for p in resolved if p.missing] == missing
    assert [p.expected for p in resolved] == chunks
