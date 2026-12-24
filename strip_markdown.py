"""Strip markdown formatting for cleaner TTS output.

Usable as an importable module or as a stdin-to-stdout script.
The regex pipeline preserves inline code content (strips only backticks),
removes fenced code blocks, tables, and markdown formatting.

Structural cues (bullets, numbered lists, headings, blank lines) become
sentence boundaries so the TTS model pauses between points instead of
running them together.

CLI default is no truncation (hooks speak the full reply). Pass
STRIP_MARKDOWN_MAX_CHARS=N to cap length; the library default remains
1000 for callers that omit max_chars.
"""
from __future__ import annotations

import re

_SENTENCE_END = re.compile(r'[.!?…:;]$')
_BULLET = re.compile(r'^(\s*)([-*•]|\d+[.)])\s+(.*)$')
_HEADING = re.compile(r'^#{1,6}\s+(.*)$')
_BLOCKQUOTE = re.compile(r'^\s*>\s?(.*)$')
_TABLE_ROW = re.compile(r'^\|.*\|$')
_TABLE_SEP = re.compile(r'^[-|:\s]+$')
# Model/tokens/cost footers Hermes appends to replies, e.g.
# "glm-5.1 · 9% · ~" or "claude-3.5-sonnet · 42% · $0.02".
_TTS_FOOTER = re.compile(r'[a-z0-9._-]+\s*·.*$', re.I)


# --- Speech normalisation ---------------------------------------------------
# Qwen3 is an autoregressive codec model: text it has no pronunciation for
# (hashes, opaque IDs, underscores, "$2, 994") makes it stall, loop or skip
# words. These rules were each derived from a measured failure; see the
# "Speech normalisation" tests.
_CODE_EXT = (
    r'py|sh|js|ts|tsx|jsx|json|jsonl|md|html|htm|css|yml|yaml|toml|txt|csv|tsv|'
    r'mp4|mov|pdf|plist|log|lock|ini|cfg|sql|rs|go|rb|cpp|xml|zip'
)
_DROPPED = '\x00'  # placeholder for a removed token; resolved in _tidy_dropped
_HEX_HASH = re.compile(r'(?<!\w)[0-9a-f]{7,40}(?!\w)')
_UNDERSCORED = re.compile(r'(?<!\w)\w*_\w*(?!\w)')
_BARE_TOKEN = re.compile(r'(?<!\w)[A-Za-z0-9]{8,}(?!\w)')


def _digit_letter_switches(token: str) -> int:
    return sum(
        1 for a, b in zip(token, token[1:])
        if (a.isdigit() and b.isalpha()) or (a.isalpha() and b.isdigit())
    )


def _is_mixed(token: str) -> bool:
    return any(c.isdigit() for c in token) and any(c.isalpha() for c in token)


def _spell_hash(match: re.Match) -> str:
    token = match.group(0)
    if sum(c.isdigit() for c in token) < 2 or not any(c.isalpha() for c in token):
        return token  # a plain number or an ordinary word such as "defaced"
    # Seven characters identify a commit; forty are unlistenable.
    return ' '.join(token[:7].upper())


def _speak_identifier(match: re.Match) -> str:
    """snake_case → words, dropping machine-generated parts (video IDs etc.)."""
    kept: list[str] = []
    dropping = False
    for part in (p for p in match.group(0).split('_') if p):
        switches = _digit_letter_switches(part)
        opaque = _is_mixed(part) and len(part) >= 5 and (
            switches >= 3 or (switches >= 2 and part != part.lower() and part != part.upper())
        )
        # Once an ID starts, its remaining mixed fragments belong to it.
        if opaque or (dropping and _is_mixed(part)):
            dropping = True
            continue
        dropping = False
        kept.append(part)
    return ' '.join(kept) if kept else _DROPPED


def _drop_opaque_token(match: re.Match) -> str:
    token = match.group(0)
    if _is_mixed(token) and _digit_letter_switches(token) >= 3:
        return _DROPPED
    return token


def _space_list_comma(match: re.Match) -> str:
    return ', ' if match.group(1) is not None else ','


def _tidy_dropped(text: str) -> str:
    text = re.sub(r'\s*' + _DROPPED + r'(?=\s*[.,;:!?)\]])', '', text)
    text = text.replace(_DROPPED, ' ')
    text = re.sub(r'([(\[])\s*,\s*', r'\1', text)
    text = re.sub(r'\s*,\s*([)\]])', r'\1', text)
    text = re.sub(r'\(\s*\)|\[\s*\]', ' ', text)
    text = re.sub(r'\s+([)\]])', r'\1', text)
    return text


def _speakable(text: str) -> str:
    """Rewrite tokens the TTS model cannot pronounce into ones it can."""
    text = _HEX_HASH.sub(_spell_hash, text)
    text = _UNDERSCORED.sub(_speak_identifier, text)
    text = _BARE_TOKEN.sub(_drop_opaque_token, text)
    # CSS/DOM selectors: "#toggleArcs" was read as "number toggle arcs".
    text = re.sub(r'(?<![\w&])#(?=[A-Za-z])', '', text)
    # "2m41s" was read as "to M forty-one S".
    text = re.sub(
        r'\b(\d+)m(\d{1,2})s\b',
        lambda m: f'{int(m.group(1))} minutes {int(m.group(2))} seconds',
        text,
    )
    # "basketball.py" was read as "pod pie" / "by why"; say the dot.
    text = re.sub(r'\*\.(?=[A-Za-z])', 'dot ', text)
    text = re.sub(r'(?<=[A-Za-z0-9])\.(' + _CODE_EXT + r')\b(?![\w-])', r' dot \1', text)
    # Dotfiles (".env", ".gitignore") were silently skipped.
    text = re.sub(r'(?<![\w.)\]])\.(?=[A-Za-z_]\w)', 'dot ', text)
    # A free-standing slash was read as "divided"; a trailing one is noise.
    text = re.sub(r'(?<=[.!?:;])\s+/\s+', ' ', text)
    text = re.sub(r'\s+/\s+', ', ', text)
    text = re.sub(r'(?<=\w)/(?=[\s,.;:!?)\]' + _DROPPED + r']|$)', '', text)
    return text


def _strip_tts_footer(text: str) -> str:
    """Drop the trailing model/token/cost footer so TTS never speaks it.

    Every Hermes surface appends this footer, so the rule lives here (one
    implementation) instead of being re-implemented per entrypoint.
    """
    return _TTS_FOOTER.sub('', text)


def _ensure_sentence(text: str) -> str:
    """Make a fragment end in sentence punctuation so TTS inserts a pause."""
    text = text.strip()
    if not text:
        return ""
    if _SENTENCE_END.search(text):
        return text
    return text + "."


def _inline_markdown(text: str) -> str:
    text = re.sub(r'`([^`]+)`', r'\1', text)
    text = re.sub(r'!\[([^\]]*)\]\([^)]+\)', r'\1', text)
    text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)
    text = re.sub(r'~~([^~]+)~~', r'\1', text)
    text = re.sub(r'\*{1,3}([^*]+)\*{1,3}', r'\1', text)
    # Drop raw URLs — speaking them aloud is noise.
    # Strip the URL but keep any punctuation that ends the sentence.
    text = re.sub(r'https?://\S*[^\s.,!?:;)\]\'"]', '', text)
    text = re.sub(r'\bwww\.\S+', '', text)
    # Prefer the file basename over a long path (/a/b/foo.py → foo.py).
    text = re.sub(r'(?:[A-Za-z]:)?(?:/[\w.-]+)+/([\w.-]+\.\w+)\b', r'\1', text)
    # A dash between numbers is a range ("10–15"), not a pause.
    text = re.sub(r'(?<=\d)\s*[—–]\s*(?=\d)', ' to ', text)
    # Em/en dashes and arrows → short comma pauses.
    text = re.sub(r'\s*[—–]\s*', ', ', text)
    text = re.sub(r'\s*→\s*', ', ', text)
    text = re.sub(r'\s*<->\s*', ', ', text)
    text = re.sub(r'\s*->\s*', ', ', text)
    # Identifiers, hashes, IDs and code punctuation → pronounceable words.
    text = _speakable(text)
    # Normalize ellipses to a single pause character.
    text = re.sub(r'\.{3,}', '…', text)
    # Space list commas, but never split a thousands separator: "$2, 994"
    # made the model loop and fall silent.
    text = re.sub(r'(?<=\d),(?=\d{3}(?!\d))|(\s*,\s*)', _space_list_comma, text)
    text = re.sub(r'(,\s*){2,}', ', ', text)
    text = _tidy_dropped(text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def _structural_lines(text: str) -> list[str]:
    """Turn markdown structure into spoken sentence fragments."""
    # Drop fenced code entirely (not speakable).
    text = re.sub(r'```[\s\S]*?```', '\n\n', text)

    # Delivery/attachment plumbing is never speakable: gateway MEDIA: tags,
    # platform [[audio as voice]] wrappers, orphaned MEDI* residue (the
    # marker survives partial upstream stripping), and bare media filenames.
    text = re.sub(r'\[\[[^\]]*\]\]', ' ', text)
    # Platform delivery annotations, e.g. "[Sent audio attachment]".
    text = re.sub(r'\[(?:Sent [^\]]*|Edited[^\]]*)\]', ' ', text, flags=re.I)
    text = re.sub(r'\bMEDIA:\S*', ' ', text, flags=re.I)
    text = re.sub(
        r'\b[\w./:-]*\.(?:jpg|jpeg|png|webp|gif|mp3|ogg|oga|wav|opus|m4a|flac)\b',
        ' ', text, flags=re.I)
    text = re.sub(
        r'\bMEDI(?=[\w.-]*\.(?:jpg|jpeg|png|webp|gif|mp3|ogg|oga|wav|opus|m4a|flac)\b)\S*',
        ' ', text, flags=re.I)
    text = re.sub(r'[ \t]{2,}', ' ', text)
    # Orphaned colon left by removed markers → sentence punctuation.
    text = re.sub(r'\s*[:;]\s*\.', '.', text)
    text = re.sub(r'\s*:\s*,', ', ', text)

    spoken: list[str] = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            # Paragraph break → explicit pause boundary.
            if spoken and spoken[-1] != '':
                spoken.append('')
            continue

        if _TABLE_ROW.match(line.strip()) or _TABLE_SEP.match(line.strip()):
            continue

        m = _HEADING.match(line)
        if m:
            spoken.append(_ensure_sentence(_inline_markdown(m.group(1))))
            spoken.append('')  # pause after a heading
            continue

        m = _BLOCKQUOTE.match(line)
        if m:
            spoken.append(_ensure_sentence(_inline_markdown(m.group(1))))
            continue

        m = _BULLET.match(line)
        if m:
            # Each bullet/number is its own spoken beat.
            spoken.append(_ensure_sentence(_inline_markdown(m.group(3))))
            continue

        spoken.append(_inline_markdown(line))

    return spoken


def _join_spoken(parts: list[str]) -> str:
    """Join fragments with sentence-aware spacing."""
    out: list[str] = []
    for part in parts:
        if part == '':
            if out and not out[-1].endswith(('.', '!', '?', '…', ':')):
                out[-1] = out[-1] + '.'
            continue
        if not out:
            out.append(part)
            continue
        prev = out[-1]
        # Soft-wrap continuation (no blank line): keep a space unless we
        # already ended a sentence / list item.
        if _SENTENCE_END.search(prev):
            out.append(part)
        else:
            out[-1] = prev + ' ' + part
    text = ' '.join(out)
    text = re.sub(r'\s+', ' ', text).strip()
    # Collapse accidental double punctuation from ensure_sentence + original.
    text = re.sub(r'([.!?…])\1+', r'\1', text)
    text = re.sub(r'\.\s*\.', '. ', text)
    return text.strip()


def strip_markdown(text: str, max_chars: int | None = 1000) -> str:
    """Strip markdown formatting from text for TTS."""
    text = _join_spoken(_structural_lines(text))
    text = _strip_tts_footer(text)
    if max_chars is not None:
        text = text[:max_chars]
    return text.strip()


if __name__ == "__main__":
    import os
    import sys

    # Default 0 = no cap. A hard 1000-char cut made long agent replies
    # stop mid-sentence during TTS.
    raw_limit = os.environ.get("STRIP_MARKDOWN_MAX_CHARS", "0")
    limit: int | None
    if raw_limit in {"", "0", "none", "None"}:
        limit = None
    else:
        limit = int(raw_limit)
    print(strip_markdown(sys.stdin.read(), max_chars=limit))
