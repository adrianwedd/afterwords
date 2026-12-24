"""Tests for the strip-markdown text transform.

Every regex pattern in the pipeline has a dedicated test.
The golden test (test_real_claude_response) exercises all
patterns together on a realistic Claude response.
"""
from strip_markdown import strip_markdown


def test_preserves_plain_text():
    assert strip_markdown("Hello world") == "Hello world"


def test_inline_code_keeps_content():
    assert strip_markdown("`--server-only` flag") == "--server-only flag"


def test_multiple_inline_code_spans():
    assert strip_markdown("Use `foo` and `bar`") == "Use foo and bar"


def test_inline_code_special_chars():
    assert strip_markdown("`--flag=value` option") == "--flag=value option"


def test_fenced_code_block_removed():
    text = "before\n```bash\ncurl localhost:7860/health\n```\nafter"
    result = strip_markdown(text)
    assert "curl" not in result
    assert "before" in result
    assert "after" in result


def test_bold_stripped():
    assert strip_markdown("**important** thing") == "important thing"


def test_italic_stripped():
    assert strip_markdown("*emphasis* here") == "emphasis here"


def test_heading_stripped():
    assert strip_markdown("## Section Title") == "Section Title."


def test_bullet_list_stripped():
    result = strip_markdown("- item one\n- item two")
    assert "item one" in result
    assert "item two" in result
    assert result.startswith("-") is False


def test_bullet_list_pauses_between_items():
    result = strip_markdown("- First point\n- Second point\n- Third point")
    assert "First point." in result
    assert "Second point." in result
    assert "Third point." in result
    # Items must be separate spoken beats, not a run-on clause.
    assert result.index("First point.") < result.index("Second point.")
    assert ". Second point." in result or result.count(". ") >= 2


def test_numbered_list_stripped():
    result = strip_markdown("1. first\n2. second")
    assert "first" in result
    assert "second" in result
    assert "1." not in result


def test_numbered_list_pauses_between_items():
    result = strip_markdown("1. Install deps\n2. Restart the server\n3. Verify health")
    assert "Install deps." in result
    assert "Restart the server." in result
    assert "Verify health." in result


def test_heading_becomes_spoken_sentence():
    result = strip_markdown("## Voice Configuration\n\nBody text here.")
    assert "Voice Configuration." in result
    assert "##" not in result


def test_em_dash_becomes_comma_pause():
    result = strip_markdown("galadriel — ethereal, ancient")
    assert "—" not in result
    assert "galadriel, ethereal" in result


def test_urls_are_dropped():
    result = strip_markdown("See https://example.com/docs for details.")
    assert "https://" not in result
    assert "example.com" not in result
    assert "See" in result
    assert "for details." in result


def test_file_path_keeps_basename():
    result = strip_markdown("Updated /Users/chris/local/dev/afterwords/server.py today.")
    assert "/Users/" not in result
    # The extension is spoken ("server.py" was misread as "server pie").
    assert "server dot py" in result


def test_snake_case_spoken_as_words():
    result = strip_markdown("Fixed strip_markdown and chunk_text helpers.")
    assert "strip markdown" in result
    assert "chunk text" in result


def test_arrow_becomes_pause():
    result = strip_markdown("hook → worker → speaker")
    assert "→" not in result
    assert "hook, worker, speaker" in result


def test_link_keeps_text():
    assert strip_markdown("[click here](http://example.com)") == "click here"


def test_image_stripped():
    assert strip_markdown("![alt text](http://example.com/img.png)") == "alt text"


def test_blockquote_stripped():
    result = strip_markdown("> quoted text")
    assert "quoted text" in result
    assert ">" not in result


def test_strikethrough_stripped():
    assert strip_markdown("~~deleted~~ kept") == "deleted kept"


def test_bold_italic_triple_asterisk():
    assert strip_markdown("***bold italic*** text") == "bold italic text"


def test_table_removed():
    text = "before\n| Name | Value |\n|---|---|\n| a | b |\nafter"
    result = strip_markdown(text)
    assert "before" in result
    assert "after" in result
    assert "|" not in result


def test_truncates_at_1000_chars():
    text = "word " * 400  # 2000 chars
    result = strip_markdown(text)
    assert len(result) <= 1000


def test_max_chars_none_preserves_full_text():
    text = "word " * 400
    result = strip_markdown(text, max_chars=None)
    assert len(result) > 1000
    assert result.startswith("word")


def test_cli_default_does_not_truncate():
    """Hook CLI must not silently cut speech at 1000 chars."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    script = Path(__file__).resolve().parent.parent / "strip_markdown.py"
    long = ("Hello world. " * 200).strip()
    env = os.environ.copy()
    env.pop("STRIP_MARKDOWN_MAX_CHARS", None)
    out = subprocess.check_output(
        [sys.executable, str(script)],
        input=long.encode(),
        env=env,
    ).decode()
    assert len(out.strip()) > 1000
    assert out.strip().startswith("Hello world")


def test_collapses_whitespace():
    assert strip_markdown("too   many    spaces") == "too many spaces"


def test_real_claude_response():
    """Golden test — a realistic Claude response with every markdown feature."""
    text = """## Voice Configuration

You can set a **per-project voice** using the `.afterwords` file:

```bash
echo "snape" > .afterwords
```

The `--server-only` flag skips Claude Code integration. Available voices:

1. `galadriel` — ethereal, ancient
2. `snape` — velvet menace

| Voice | Source |
|---|---|
| galadriel | Cate Blanchett |
| snape | Alan Rickman |

Features:

- Zero-shot cloning
- Real-time synthesis

> Note: this is ***experimental*** and ~~may change~~ at any time.

For more details, see the [README](https://github.com/adrianwedd/afterwords)."""

    result = strip_markdown(text)
    # Headings stripped
    assert "##" not in result
    # Fenced code block removed
    assert "echo" not in result
    # Inline code content preserved
    assert "--server-only" in result
    assert "galadriel" in result
    assert "snape" in result
    # Bold stripped
    assert "**" not in result
    # Table removed
    assert "|" not in result
    # Bullet list markers stripped, content preserved as separate sentences
    assert "Zero-shot cloning." in result
    assert "Real-time synthesis." in result
    assert result.count("- ") == 0  # no bullet markers remain
    # Numbered list items also get spoken pauses (em dash → comma)
    assert "galadriel, ethereal, ancient." in result
    assert "snape, velvet menace." in result
    # Blockquote stripped
    assert ">" not in result
    assert "experimental" in result
    # Bold-italic (triple asterisk) stripped
    assert "***" not in result
    # Strikethrough stripped
    assert "~~" not in result
    assert "may change" in result
    # Link text preserved, URL removed
    assert "README" in result
    assert "github.com" not in result
    # No backticks remain
    assert "`" not in result


def test_url_strip_keeps_sentence_punctuation():
    """Regression: `https?://\\S+` consumed the period that ended the sentence,
    fusing the text on either side of a link into one run-on clause."""
    assert strip_markdown("See https://example.com/docs. It works.") == "See . It works."
    assert "It works." in strip_markdown("See https://example.com/docs. It works.")
    # the URL itself is still removed
    assert "example.com" not in strip_markdown("See https://example.com/docs. It works.")
    # a bare URL with no trailing punctuation is still fully stripped
    assert strip_markdown("Visit https://x.com/path and come back.") == "Visit and come back."
    # sentence-final punctuation survives so downstream chunking still splits
    # the orphaned comma is tidied by the whitespace collapse, not left dangling
    assert strip_markdown("Check https://a.io/x, then go.") == "Check, then go."


# --- Speech normalisation -------------------------------------------------
# Regressions from the 2026-12-24 glitch investigation: Qwen3 stalls, loops or
# drops words on text it cannot pronounce. Each case below is a string that
# measurably broke synthesis (controlled A/B, fixed seeds) and its repaired form.

def test_thousands_separator_is_not_split():
    # The comma-spacing rule used to emit "$2, 994 million", which sent the
    # model into a repeat loop and 14 s of dead air.
    result = strip_markdown("Borrowing was $2,994 million, then $2,895 million.")
    assert "$2,994 million" in result
    assert "$2,895 million" in result
    assert "2, 994" not in result


def test_list_commas_still_get_a_space():
    assert strip_markdown("one,two , three") == "one, two, three"
    assert strip_markdown("pages 5,6 and 7") == "pages 5, 6 and 7"


def test_numeric_range_dash_reads_as_to():
    assert strip_markdown("for 10–15 attempts") == "for 10 to 15 attempts"
    assert strip_markdown("the 2029–30 budget") == "the 2029 to 30 budget"
    # A dash between words is still a pause.
    assert "galadriel, ethereal" in strip_markdown("galadriel — ethereal")


def test_full_commit_hash_is_shortened_and_spelled():
    result = strip_markdown("HEAD at start: 6ff110d7d9a80d6db2c10f33890f8dc45648a888 on main.")
    assert "6ff110d7d9a8" not in result
    assert "HEAD at start: 6 F F 1 1 0 D on main." == result


def test_short_commit_hash_is_spelled():
    assert strip_markdown("Commit bc1ec0b on main") == "Commit B C 1 E C 0 B on main"


def test_plain_numbers_and_words_are_not_treated_as_hashes():
    text = "Pexels smoke test 4742296 was defaced in the decade after 2026."
    assert strip_markdown(text) == text


def test_opaque_id_dropped_from_identifier():
    result = strip_markdown("Downloaded 100_shot_challenge_M9jNYx_a0rA.mp4 today.")
    assert "M9jNYx" not in result and "a0rA" not in result
    assert result == "Downloaded 100 shot challenge dot mp4 today."


def test_standalone_opaque_id_dropped():
    result = strip_markdown("using item tucuyb7go2ghfibpt55rlkzjgi (basketball key) now")
    assert "tucuyb7" not in result
    assert result == "using item (basketball key) now"
    assert "yumzneio2vh3" not in strip_markdown("remote file files/yumzneio2vh3 deleted")


def test_opaque_id_leaves_no_empty_brackets():
    result = strip_markdown("100 Shot Challenge (M9jNYx_a0rA, 1:44): downloaded.")
    assert result == "100 Shot Challenge (1:44): downloaded."


def test_ordinary_alphanumerics_survive():
    for word in ("v2", "720p", "k8s", "i18n", "e2e", "mp4", "S359", "3PT",
                 "gemini-helium", "Qwen3", "utf8", "sha256", "python3", "x86"):
        assert strip_markdown(f"about {word} here") == f"about {word} here"


def test_upper_and_digit_snake_case_spoken_as_words():
    assert strip_markdown("export GEMINI_API_KEY first") == "export GEMINI API KEY first"
    assert strip_markdown("the __pycache__ dir") == "the pycache dir"


def test_code_file_extension_is_spoken():
    assert strip_markdown("run analyze_basketball.py now") == "run analyze basketball dot py now"
    assert strip_markdown("see history.html and shots.json.") == "see history dot html and shots dot json."
    # Not a file extension: decimals, versions, abbreviations, sentence ends.
    assert strip_markdown("version 2.0 costs $1.5, e.g. this. Go on.") == "version 2.0 costs $1.5, e.g. this. Go on."


def test_dotfile_is_spoken():
    assert strip_markdown("Added .gitignore and .env files") == "Added dot gitignore and dot env files"


def test_hash_prefix_selector_drops_the_hash_sign():
    assert strip_markdown("#toggleArcs is unchecked") == "toggleArcs is unchecked"


def test_compound_duration_is_spoken():
    assert strip_markdown("waiting (2m41s in)") == "waiting (2 minutes 41 seconds in)"
    assert strip_markdown("Runtime: ~5m03s total") == "Runtime: ~5 minutes 3 seconds total"


def test_bare_slash_and_trailing_slash():
    assert strip_markdown("0:08 / 0:20 elapsed") == "0:08, 0:20 elapsed"
    assert strip_markdown("into test_clips/ now") == "into test clips now"


def test_real_glitch_chunk_is_fully_speakable():
    src = ("Added `.gitignore` (ignores `test_clips/`, `*.mp4`/media, `.env`, "
           "`__pycache__/`, `.venv/`, `eval_outputs/`). Commit `bc1ec0b` on `main`. "
           "Net borrowing was $2,994 million across 2026–27.")
    result = strip_markdown(src)
    assert "_" not in result
    assert "2, 994" not in result
    assert "bc1ec0b" not in result
    assert "dot gitignore" in result and "dot env" in result and "pycache" in result


def test_slash_after_sentence_end_leaves_no_stray_comma():
    assert strip_markdown("squares with the promise. / Does not establish it.") == (
        "squares with the promise. Does not establish it.")


def test_dropped_id_after_slash_leaves_clean_text():
    assert strip_markdown("remote file files/yumzneio2vh3 deleted") == "remote file files deleted"
    assert strip_markdown("verified (live browser on http://127.0.0.1:8791/x) fine") == (
        "verified (live browser on) fine")
