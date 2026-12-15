"""Script-general deterministic segmenter (uaea.seg.v3.3) for UAEA v3 Goal Sidecar.

Design invariants (Rev 3-v2 §4):
- Single pass over unmodified raw UTF-8 bytes; zero language wordlists or regex semantic arbiters.
- All segment offsets fall strictly on UTF-8 codepoint boundaries.
- CommonMark fenced code blocks (0..3 leading spaces, >=3 backticks or tildes).
- Backslash escapes for ASCII punctuation outside code spans/fences.
- Exact length-k inline multi-backtick spans.
- Balanced quotes/brackets across scripts with contraction/possessive-guarded single quotes.
- Blockquotes (`>`) and outer-quoted spans -> segment_kind="quoted_span".
- Structured JSON/XML/stacktrace/timestamp logs -> segment_kind="structured_or_log".
- Sticky ambiguity across blank-line recovery: unclosed opener and subsequent recovered
  segments preserve contains_unresolved_structure=True, boundary_confidence="ambiguous",
  and structural_parent_id pointing to the unclosed opener.
- URL-protected depth-0 splitting: http(s):// URIs never consume CJK punctuation and strip
  trailing sentence-final ASCII punctuation + unbalanced trailing )/]/} before splitting.
- Window partitioning (FULL / HEAD / TAIL) and deterministic segment_catalog_sha256.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Any

SEGMENTER_VERSION = "uaea.seg.v3.3"

# Exact Unicode White_Space property (PropList.txt, 25 codepoints).
_UNICODE_WHITE_SPACE: frozenset[str] = frozenset(
    {
        "\u0009",
        "\u000a",
        "\u000b",
        "\u000c",
        "\u000d",
        "\u0020",
        "\u0085",
        "\u00a0",
        "\u1680",
        "\u2000",
        "\u2001",
        "\u2002",
        "\u2003",
        "\u2004",
        "\u2005",
        "\u2006",
        "\u2007",
        "\u2008",
        "\u2009",
        "\u200a",
        "\u2028",
        "\u2029",
        "\u202f",
        "\u205f",
        "\u3000",
    }
)

_ASCII_PUNCTUATION: frozenset[str] = frozenset(r"""!"#$%&'()*+,-./:;<=>?@[\]^_`{|}~""")

# Depth-0 unconditional sentence terminators (never commas or colons).
_DEPTH0_TERMINATORS: frozenset[str] = frozenset(
    {"!", "?", "。", "！", "？", "；", ";", "؟", "؛", "۔", "।", "॥"}
)

# Characters that an http(s):// URL token must NEVER consume.
_URL_CJK_AND_DELIM_STOP: frozenset[str] = frozenset(
    "。！？；，、」）】》‘’“”『』【】（）：<>\""
)

_URL_TRAILING_ASCII_STRIP: frozenset[str] = frozenset(".!?;,:")

# Balanced asymmetric delimiter pairs: opener -> valid closer set.
_ASYMMETRIC_PAIRS: dict[str, frozenset[str]] = {
    "(": frozenset({")"}),
    "（": frozenset({"）"}),
    "[": frozenset({"]"}),
    "{": frozenset({"}"}),
    "【": frozenset({"】"}),
    "“": frozenset({"”"}),
    "「": frozenset({"」"}),
    "『": frozenset({"』"}),
    "《": frozenset({"》"}),
    "«": frozenset({"»"}),
    "„": frozenset({"“", "”"}),
    "‘": frozenset({"’"}),
}

_ASYMMETRIC_CLOSERS: frozenset[str] = frozenset(
    c for closers in _ASYMMETRIC_PAIRS.values() for c in closers
)

_QUOTE_OPENERS: frozenset[str] = frozenset(
    {'"', "“", "「", "『", "《", "«", "„", "'", "‘", "’"}
)

_OUTER_QUOTE_MATCH: dict[str, frozenset[str]] = {
    '"': frozenset({'"'}),
    "“": frozenset({"”"}),
    "「": frozenset({"」"}),
    "『": frozenset({"』"}),
    "《": frozenset({"》"}),
    "«": frozenset({"»"}),
    "„": frozenset({"“", "”"}),
    "'": frozenset({"'"}),
    "‘": frozenset({"’"}),
    "’": frozenset({"’"}),
}

_UNICODE_WORD_RE = re.compile(r"\w", re.UNICODE)

# Structural (non-semantic) detectors for logs, stacktraces, XML/HTML envelopes.
_TIMESTAMP_LOG_RE = re.compile(
    r"^(?:\[)?\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?(?:\])?"
    r"\s+(?:\[?(?:TRACE|DEBUG|INFO|WARN|WARNING|ERROR|ERR|FATAL|CRITICAL|NOTICE)\]?[:\s-]|[\w.-]+=\S)"
)
_SYSLOG_OR_KV_LOG_RE = re.compile(
    r"^(?:(?:TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL|CRITICAL)\s*[:|\[]|"
    r"(?:ts|time|timestamp|level|severity)=\S+(?:\s+[\w.-]+=\S+){1,})"
)
_STACKTRACE_HEAD_RE = re.compile(
    r"^(?:Traceback \(most recent call last\):|"
    r"goroutine \d+ \[[^\]]+\]:|"
    r"Caused by:\s+\S+|"
    r"[\w.$]+(?:Error|Exception|Panic)(?::\s*.*)?$)"
)
_STACKTRACE_FRAME_RE = re.compile(
    r"^(?:\s+File \"[^\"]+\", line \d+(?:, in .*)?|"
    r"\s+at\s+[\w.$<>:/-]+\([^)]*:\d+(?::\d+)?\)|"
    r"\s+at\s+[\w.$<>]+(?:\s+\([^)]+\))?|"
    r"\s*#\d+\s+0x[0-9a-fA-F]+)"
)
_XML_TAG_BLOCK_RE = re.compile(
    r"^<(?:([A-Za-z_][\w.:-]*)(?:\s[^<>]*)?>.*</\1>|"
    r"[A-Za-z_][\w.:-]*(?:\s[^<>]*)?/>|"
    r"\?xml\s[^<>]*\?>.*)$",
    re.DOTALL,
)
_FENCE_OPEN_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")


class SegmenterError(ValueError):
    """Raised on invalid raw input bytes (e.g. invalid UTF-8 or lone surrogates)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class SegmentRecord:
    seg_id: str
    paragraph_id: int
    raw_byte_start: int
    raw_byte_end: int
    seg_sha256: str
    segment_kind: str  # "plain_text" | "fenced_code" | "quoted_span" | "structured_or_log"
    structural_parent_id: str | None
    boundary_confidence: str  # "high" | "ambiguous"
    contains_unresolved_structure: bool
    window_partition: str  # "FULL" | "HEAD" | "TAIL" | "OMITTED"
    text: str

    def to_catalog_dict(self) -> dict[str, Any]:
        return {
            "seg_id": self.seg_id,
            "paragraph_id": self.paragraph_id,
            "raw_byte_start": self.raw_byte_start,
            "raw_byte_end": self.raw_byte_end,
            "seg_sha256": self.seg_sha256,
            "segment_kind": self.segment_kind,
            "structural_parent_id": self.structural_parent_id,
            "boundary_confidence": self.boundary_confidence,
            "contains_unresolved_structure": self.contains_unresolved_structure,
            "window_partition": self.window_partition,
        }

    def to_canonical_hash_dict(self) -> dict[str, Any]:
        """Window-independent canonical metadata bound into segment_catalog_sha256."""
        return {
            "seg_id": self.seg_id,
            "paragraph_id": self.paragraph_id,
            "raw_byte_start": self.raw_byte_start,
            "raw_byte_end": self.raw_byte_end,
            "seg_sha256": self.seg_sha256,
            "segment_kind": self.segment_kind,
            "structural_parent_id": self.structural_parent_id,
            "boundary_confidence": self.boundary_confidence,
            "contains_unresolved_structure": self.contains_unresolved_structure,
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SegmentCatalog:
    segmenter_version: str
    raw_input_sha256: str
    raw_input_byte_length: int
    segment_catalog_sha256: str
    segments: tuple[SegmentRecord, ...]
    visible_seg_ids: tuple[str, ...]

    def get(self, seg_id: str) -> SegmentRecord | None:
        for seg in self.segments:
            if seg.seg_id == seg_id:
                return seg
        return None

    def visible_segments(self) -> tuple[SegmentRecord, ...]:
        vis = set(self.visible_seg_ids)
        return tuple(s for s in self.segments if s.seg_id in vis)

    def to_dict(self) -> dict[str, Any]:
        return {
            "segmenter_version": self.segmenter_version,
            "raw_input_sha256": self.raw_input_sha256,
            "raw_input_byte_length": self.raw_input_byte_length,
            "segment_catalog_sha256": self.segment_catalog_sha256,
            "visible_seg_ids": list(self.visible_seg_ids),
            "segments": [s.to_catalog_dict() for s in self.segments],
        }


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_unicode_word_char(ch: str | None) -> bool:
    return bool(ch) and bool(_UNICODE_WORD_RE.match(ch))


def _is_unicode_whitespace(ch: str) -> bool:
    return ch in _UNICODE_WHITE_SPACE


def _has_lone_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def _decode_strict_raw_bytes(raw_input: bytes | str) -> tuple[bytes, str]:
    if isinstance(raw_input, str):
        if _has_lone_surrogate(raw_input):
            raise SegmenterError("LONE_SURROGATE_FORBIDDEN", "Input string contains lone surrogate codepoint")
        raw_bytes = raw_input.encode("utf-8", errors="strict")
        return raw_bytes, raw_input
    if not isinstance(raw_input, (bytes, bytearray)):
        raise SegmenterError("INVALID_INPUT_TYPE", f"Expected bytes or str, got {type(raw_input).__name__}")
    raw_bytes = bytes(raw_input)
    try:
        text = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise SegmenterError("INVALID_UTF8", f"Input bytes are not valid strict UTF-8: {exc}") from exc
    if _has_lone_surrogate(text):
        raise SegmenterError("LONE_SURROGATE_FORBIDDEN", "Decoded text contains lone surrogate codepoint")
    return raw_bytes, text


def _build_char_to_byte(text: str) -> list[int]:
    offsets = [0] * (len(text) + 1)
    pos = 0
    for idx, ch in enumerate(text):
        pos += len(ch.encode("utf-8"))
        offsets[idx + 1] = pos
    return offsets


def _trim_span(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and _is_unicode_whitespace(text[start]):
        start += 1
    while end > start and _is_unicode_whitespace(text[end - 1]):
        end -= 1
    return start, end


def _is_blank_line(line_no_eol: str) -> bool:
    return all(_is_unicode_whitespace(ch) for ch in line_no_eol)


def _match_fence_open(line_no_eol: str) -> tuple[str, int] | None:
    m = _FENCE_OPEN_RE.match(line_no_eol)
    if not m:
        return None
    fence_seq = m.group(2)
    info = m.group(3)
    fence_char = fence_seq[0]
    # CommonMark §4.5: backtick fence info strings cannot contain backticks.
    if fence_char == "`" and "`" in info:
        return None
    return fence_char, len(fence_seq)


def _is_fence_close(line_no_eol: str, fence_char: str, min_len: int) -> bool:
    # 0..3 leading ASCII spaces, >= min_len matching fence chars, only optional spaces/tabs after.
    i = 0
    n = len(line_no_eol)
    while i < n and i < 3 and line_no_eol[i] == " ":
        i += 1
    j = i
    while j < n and line_no_eol[j] == fence_char:
        j += 1
    if j - i < min_len:
        return False
    return all(ch in (" ", "\t") for ch in line_no_eol[j:])


def _is_blockquote_line(line_no_eol: str) -> bool:
    i = 0
    n = len(line_no_eol)
    while i < n and i < 3 and line_no_eol[i] == " ":
        i += 1
    return i < n and line_no_eol[i] == ">"


def _is_structured_json_span(trimmed: str) -> bool:
    if len(trimmed) < 2:
        return False
    if (trimmed[0] == "{" and trimmed[-1] == "}") or (trimmed[0] == "[" and trimmed[-1] == "]"):
        try:
            parsed = json.loads(trimmed)
        except Exception:
            return False
        if isinstance(parsed, dict):
            return True
        if isinstance(parsed, list) and any(isinstance(el, (dict, list)) for el in parsed):
            return True
    return False


def _is_structured_xml_span(trimmed: str) -> bool:
    return trimmed.startswith("<") and bool(_XML_TAG_BLOCK_RE.match(trimmed))


def _is_log_or_stack_line(line_no_eol: str) -> bool:
    stripped = line_no_eol.strip()
    if not stripped:
        return False
    return bool(
        _TIMESTAMP_LOG_RE.match(stripped)
        or _SYSLOG_OR_KV_LOG_RE.match(stripped)
        or _STACKTRACE_HEAD_RE.match(stripped)
        or _STACKTRACE_FRAME_RE.match(line_no_eol)
    )


def _is_outer_quoted(trimmed: str) -> bool:
    if len(trimmed) < 2:
        return False
    first = trimmed[0]
    closers = _OUTER_QUOTE_MATCH.get(first)
    if closers is None:
        return False
    if trimmed[-1] not in closers:
        return False
    # Verify outer quote is not closed prematurely before the final char (e.g. '"a" and "b"').
    # Track simple depth for asymmetric quotes or escape-aware scan for symmetric quotes.
    n = len(trimmed)
    if first in ('"', "'", "’"):
        i = 1
        while i < n - 1:
            ch = trimmed[i]
            if ch == "\\" and i + 1 < n - 1 and trimmed[i + 1] in _ASCII_PUNCTUATION:
                i += 2
                continue
            if ch == first:
                if first in ("'", "’"):
                    prev_ch = trimmed[i - 1]
                    next_ch = trimmed[i + 1]
                    if _is_unicode_word_char(prev_ch) and _is_unicode_word_char(next_ch):
                        i += 1
                        continue
                return False
            i += 1
        return True
    depth = 1
    i = 1
    while i < n - 1:
        ch = trimmed[i]
        if ch == "\\" and i + 1 < n - 1 and trimmed[i + 1] in _ASCII_PUNCTUATION:
            i += 2
            continue
        if ch == first:
            depth += 1
        elif ch in closers:
            depth -= 1
            if depth == 0:
                return False
        i += 1
    return depth == 1


def _detect_segment_kind(trimmed: str, *, default_kind: str = "plain_text", unclosed_quote: bool = False) -> str:
    if default_kind != "plain_text":
        return default_kind
    if _is_structured_json_span(trimmed) or _is_structured_xml_span(trimmed):
        return "structured_or_log"
    lines = trimmed.splitlines()
    if lines and _is_log_or_stack_line(lines[0]):
        return "structured_or_log"
    if _is_outer_quoted(trimmed) or unclosed_quote:
        return "quoted_span"
    return "plain_text"


def _scan_url_end(text: str, start: int, limit: int) -> int | None:
    """If text[start:limit] starts with http(s)://, return end index after stripping trailing punctuation."""
    rem = text[start:limit]
    low = rem[:8].lower()
    if low.startswith("https://"):
        scheme_len = 8
    elif low.startswith("http://"):
        scheme_len = 7
    else:
        return None

    # Must not be mid-word (e.g. "foohttp://").
    if start > 0 and _is_unicode_word_char(text[start - 1]):
        return None

    j = start + scheme_len
    if j >= limit or _is_unicode_whitespace(text[j]) or text[j] in _URL_CJK_AND_DELIM_STOP:
        return None

    while j < limit:
        ch = text[j]
        if _is_unicode_whitespace(ch) or ch in _URL_CJK_AND_DELIM_STOP:
            break
        j += 1

    # Strip trailing ASCII sentence-final punctuation and unbalanced )/]/}.
    while j > start + scheme_len:
        last = text[j - 1]
        if last in _URL_TRAILING_ASCII_STRIP:
            j -= 1
            continue
        if last == ")":
            sub = text[start:j]
            if sub.count(")") > sub.count("("):
                j -= 1
                continue
        if last == "]":
            sub = text[start:j]
            if sub.count("]") > sub.count("["):
                j -= 1
                continue
        if last == "}":
            sub = text[start:j]
            if sub.count("}") > sub.count("{"):
                j -= 1
                continue
        break

    if j <= start + scheme_len:
        return None
    return j


def _find_matching_backtick_run(text: str, pos_after_open: int, limit: int, k: int) -> int | None:
    """Find closing run of exact length k backticks inside [pos_after_open, limit)."""
    i = pos_after_open
    while i < limit:
        if text[i] == "`":
            j = i
            while j < limit and text[j] == "`":
                j += 1
            if j - i == k:
                return j
            i = j
        else:
            i += 1
    return None


@dataclass
class _LineSlice:
    start: int
    end: int  # excludes trailing \r\n or \n
    full_end: int  # includes trailing \r\n or \n
    content: str


def _split_lines_with_offsets(text: str) -> list[_LineSlice]:
    lines: list[_LineSlice] = []
    n = len(text)
    i = 0
    while i < n:
        start = i
        while i < n and text[i] not in ("\n", "\r"):
            i += 1
        end = i
        if i < n:
            if text[i] == "\r" and i + 1 < n and text[i + 1] == "\n":
                i += 2
            else:
                i += 1
        lines.append(_LineSlice(start=start, end=end, full_end=i, content=text[start:end]))
    return lines


@dataclass
class _RawDraftSeg:
    paragraph_id: int
    char_start: int
    char_end: int
    segment_kind: str
    structural_parent_idx: int | None
    boundary_confidence: str
    contains_unresolved_structure: bool


def _scan_inline_block(
    text: str,
    block_start: int,
    block_end: int,
    paragraph_id: int,
    drafts: list[_RawDraftSeg],
    sticky_parent_idx: int | None,
) -> int | None:
    """Scan a non-fenced, non-blockquote, non-structured paragraph block with inline delimiters & URL protection.

    Returns updated sticky_parent_idx if an unclosed inline delimiter triggered recovery.
    """
    stack: list[tuple[str, int]] = []  # (opener_token, char_pos)
    seg_start = block_start
    i = block_start
    n = block_end
    unclosed_backtick_pos: int | None = None

    def _emit_draft(
        s_start: int,
        s_end: int,
        *,
        unresolved: bool = False,
        parent_idx: int | None = None,
        unclosed_quote: bool = False,
    ) -> int | None:
        ts, te = _trim_span(text, s_start, s_end)
        if ts >= te:
            return None
        trimmed = text[ts:te]
        eff_unresolved = unresolved or (sticky_parent_idx is not None)
        eff_parent = parent_idx if parent_idx is not None else sticky_parent_idx
        eff_conf = "ambiguous" if eff_unresolved else "high"
        kind = _detect_segment_kind(trimmed, unclosed_quote=unclosed_quote)
        idx = len(drafts)
        drafts.append(
            _RawDraftSeg(
                paragraph_id=paragraph_id,
                char_start=ts,
                char_end=te,
                segment_kind=kind,
                structural_parent_idx=eff_parent,
                boundary_confidence=eff_conf,
                contains_unresolved_structure=eff_unresolved,
            )
        )
        return idx

    while i < n:
        ch = text[i]

        # 1. Backslash escape for ASCII punctuation outside code spans/fences.
        if ch == "\\" and i + 1 < n and text[i + 1] in _ASCII_PUNCTUATION:
            i += 2
            continue

        # 2. Inline multi-backtick code span (exact length k).
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            k = j - i
            close_end = _find_matching_backtick_run(text, j, n, k)
            if close_end is not None:
                i = close_end
                continue
            # Unclosed backtick span -> remains unresolved to end of paragraph.
            if unclosed_backtick_pos is None:
                unclosed_backtick_pos = i
            stack.append(("`" * k, i))
            i = j
            continue

        # 3. URL protection at depth 0.
        if not stack and ch in ("h", "H"):
            url_end = _scan_url_end(text, i, n)
            if url_end is not None:
                i = url_end
                continue

        # 4. Handle balanced delimiters.
        # 4a. Check closing top of stack first (important for symmetric " and „...“).
        if stack:
            top_tok, _ = stack[-1]
            if top_tok == '"' and ch == '"':
                stack.pop()
                i += 1
                continue
            if top_tok in ("'", "’") and ch == top_tok:
                prev_ch = text[i - 1] if i > block_start else None
                next_ch = text[i + 1] if i + 1 < n else None
                if not (_is_unicode_word_char(prev_ch) and _is_unicode_word_char(next_ch)):
                    stack.pop()
                i += 1
                continue
            if top_tok in _ASYMMETRIC_PAIRS and ch in _ASYMMETRIC_PAIRS[top_tok]:
                if top_tok == "‘" and ch == "’":
                    prev_ch = text[i - 1] if i > block_start else None
                    next_ch = text[i + 1] if i + 1 < n else None
                    if _is_unicode_word_char(prev_ch) and _is_unicode_word_char(next_ch):
                        i += 1
                        continue
                stack.pop()
                i += 1
                continue

        # 4b. Open new delimiters.
        if ch == '"':
            stack.append(('"', i))
            i += 1
            continue
        if ch in ("'", "’"):
            prev_ch = text[i - 1] if i > 0 else None
            # Opens ONLY at byte 0 or after non-Unicode-\w.
            if not _is_unicode_word_char(prev_ch):
                stack.append((ch, i))
            i += 1
            continue
        if ch in _ASYMMETRIC_PAIRS:
            stack.append((ch, i))
            i += 1
            continue

        # 5. Depth-0 splitting rules.
        if not stack:
            # 5a. Line breaks (\r?\n+)
            if ch in ("\n", "\r"):
                _emit_draft(seg_start, i)
                if ch == "\r" and i + 1 < n and text[i + 1] == "\n":
                    i += 2
                else:
                    i += 1
                seg_start = i
                continue

            # 5b. Unconditional sentence terminators.
            if ch in _DEPTH0_TERMINATORS:
                end_pos = i + 1
                # Keep consecutive sentence terminators (e.g. "?!", "！！") attached to the same segment.
                while end_pos < n and text[end_pos] in _DEPTH0_TERMINATORS:
                    end_pos += 1
                _emit_draft(seg_start, end_pos)
                i = end_pos
                seg_start = i
                continue

            # 5c. ASCII '.' followed ONLY by Unicode White_Space or EOF.
            if ch == ".":
                if i + 1 >= n or _is_unicode_whitespace(text[i + 1]):
                    _emit_draft(seg_start, i + 1)
                    i += 1
                    seg_start = i
                    continue

        i += 1

    # Flush trailing segment in paragraph.
    has_unclosed = bool(stack) or (unclosed_backtick_pos is not None)
    unclosed_is_quote = any(tok in _QUOTE_OPENERS for tok, _ in stack)
    emitted_idx = _emit_draft(
        seg_start,
        n,
        unresolved=has_unclosed,
        parent_idx=sticky_parent_idx if sticky_parent_idx is not None else None,
        unclosed_quote=unclosed_is_quote,
    )
    if has_unclosed and sticky_parent_idx is None and emitted_idx is not None:
        return emitted_idx
    return sticky_parent_idx


def _looks_like_multiline_json_start(lines: list[_LineSlice], idx: int) -> int | None:
    """If lines[idx:] begins a multi-line valid JSON object/array up to a blank line, return end line index (exclusive)."""
    first = lines[idx].content.strip()
    if not first or first[0] not in ("{", "["):
        return None
    # Single-line valid JSON handled cleanly too.
    if _is_structured_json_span(first):
        return idx + 1
    end_idx = idx
    while end_idx < len(lines) and not _is_blank_line(lines[end_idx].content):
        end_idx += 1
    candidate = "\n".join(ln.content for ln in lines[idx:end_idx]).strip()
    if _is_structured_json_span(candidate):
        return end_idx
    return None


def _looks_like_multiline_xml_start(lines: list[_LineSlice], idx: int) -> int | None:
    first = lines[idx].content.strip()
    if not first.startswith("<"):
        return None
    if _is_structured_xml_span(first):
        return idx + 1
    m = re.match(r"^<([A-Za-z_][\w.:-]*)(?:\s[^<>]*)?>$", first)
    if not m:
        return None
    tag = m.group(1)
    close_tag = f"</{tag}>"
    for j in range(idx + 1, len(lines)):
        if lines[j].content.strip() == close_tag:
            return j + 1
    return None


def segment_raw_input(
    raw_input: bytes | str,
    *,
    max_visible_segments: int | None = None,
    head_count: int | None = None,
    tail_count: int | None = None,
) -> SegmentCatalog:
    """Deterministically segment unmodified raw UTF-8 input per uaea.seg.v3.3.

    Windowing:
    - If max_visible_segments is None (or total segments <= max_visible_segments),
      every segment gets window_partition="FULL" and appears in visible_seg_ids.
    - Otherwise, the first head_count segments get "HEAD", the last tail_count get "TAIL",
      and middle segments get "OMITTED" (excluded from visible_seg_ids).
    """
    raw_bytes, text = _decode_strict_raw_bytes(raw_input)
    raw_sha = _sha256_hex(raw_bytes)
    char_to_byte = _build_char_to_byte(text)

    lines = _split_lines_with_offsets(text)
    drafts: list[_RawDraftSeg] = []

    paragraph_id = 0
    in_paragraph = False
    sticky_parent_idx: int | None = None
    li = 0
    num_lines = len(lines)

    while li < num_lines:
        ln = lines[li]

        # Blank line separates paragraphs and resets inline stacks (preserving sticky_parent_idx).
        if _is_blank_line(ln.content):
            in_paragraph = False
            li += 1
            continue

        if not in_paragraph:
            paragraph_id += 1
            in_paragraph = True

        # 1. CommonMark fenced code block.
        fence = _match_fence_open(ln.content)
        if fence is not None:
            fence_char, fence_len = fence
            block_start = ln.start
            closed = False
            lj = li + 1
            while lj < num_lines:
                if _is_fence_close(lines[lj].content, fence_char, fence_len):
                    closed = True
                    block_end = lines[lj].end
                    lj += 1
                    break
                lj += 1
            if not closed:
                block_end = lines[num_lines - 1].end
            ts, te = _trim_span(text, block_start, block_end)
            if ts < te:
                unresolved = (not closed) or (sticky_parent_idx is not None)
                conf = "ambiguous" if unresolved else "high"
                idx = len(drafts)
                drafts.append(
                    _RawDraftSeg(
                        paragraph_id=paragraph_id,
                        char_start=ts,
                        char_end=te,
                        segment_kind="fenced_code",
                        structural_parent_idx=sticky_parent_idx,
                        boundary_confidence=conf,
                        contains_unresolved_structure=unresolved,
                    )
                )
                if not closed and sticky_parent_idx is None:
                    sticky_parent_idx = idx
            li = lj
            in_paragraph = False
            continue

        # 2. Blockquote lines (`0..3` leading spaces + `>`).
        if _is_blockquote_line(ln.content):
            opener_idx: int | None = None
            lj = li
            while lj < num_lines and _is_blockquote_line(lines[lj].content):
                ts, te = _trim_span(text, lines[lj].start, lines[lj].end)
                if ts < te:
                    eff_unresolved = sticky_parent_idx is not None
                    eff_conf = "ambiguous" if eff_unresolved else "high"
                    parent = opener_idx if opener_idx is not None else sticky_parent_idx
                    cur_idx = len(drafts)
                    drafts.append(
                        _RawDraftSeg(
                            paragraph_id=paragraph_id,
                            char_start=ts,
                            char_end=te,
                            segment_kind="quoted_span",
                            structural_parent_idx=parent,
                            boundary_confidence=eff_conf,
                            contains_unresolved_structure=eff_unresolved,
                        )
                    )
                    if opener_idx is None:
                        opener_idx = cur_idx
                lj += 1
            li = lj
            continue

        # 3. Structured multi-line/single-line JSON or XML block.
        json_end = _looks_like_multiline_json_start(lines, li)
        if json_end is not None:
            ts, te = _trim_span(text, lines[li].start, lines[json_end - 1].end)
            if ts < te:
                eff_unresolved = sticky_parent_idx is not None
                drafts.append(
                    _RawDraftSeg(
                        paragraph_id=paragraph_id,
                        char_start=ts,
                        char_end=te,
                        segment_kind="structured_or_log",
                        structural_parent_idx=sticky_parent_idx,
                        boundary_confidence="ambiguous" if eff_unresolved else "high",
                        contains_unresolved_structure=eff_unresolved,
                    )
                )
            li = json_end
            continue

        xml_end = _looks_like_multiline_xml_start(lines, li)
        if xml_end is not None:
            ts, te = _trim_span(text, lines[li].start, lines[xml_end - 1].end)
            if ts < te:
                eff_unresolved = sticky_parent_idx is not None
                drafts.append(
                    _RawDraftSeg(
                        paragraph_id=paragraph_id,
                        char_start=ts,
                        char_end=te,
                        segment_kind="structured_or_log",
                        structural_parent_idx=sticky_parent_idx,
                        boundary_confidence="ambiguous" if eff_unresolved else "high",
                        contains_unresolved_structure=eff_unresolved,
                    )
                )
            li = xml_end
            continue

        # 4. Contiguous timestamp/level log or stacktrace lines.
        if _is_log_or_stack_line(ln.content):
            opener_idx = None
            lj = li
            while lj < num_lines and not _is_blank_line(lines[lj].content):
                cur_line = lines[lj].content
                if lj > li and not (
                    _is_log_or_stack_line(cur_line)
                    or cur_line.startswith(("  ", "\t"))
                ):
                    break
                ts, te = _trim_span(text, lines[lj].start, lines[lj].end)
                if ts < te:
                    eff_unresolved = sticky_parent_idx is not None
                    parent = opener_idx if opener_idx is not None else sticky_parent_idx
                    cur_idx = len(drafts)
                    drafts.append(
                        _RawDraftSeg(
                            paragraph_id=paragraph_id,
                            char_start=ts,
                            char_end=te,
                            segment_kind="structured_or_log",
                            structural_parent_idx=parent,
                            boundary_confidence="ambiguous" if eff_unresolved else "high",
                            contains_unresolved_structure=eff_unresolved,
                        )
                    )
                    if opener_idx is None:
                        opener_idx = cur_idx
                lj += 1
            li = lj
            continue

        # 5. Normal inline paragraph up to next blank line / fence / blockquote / structured start.
        lj = li + 1
        while lj < num_lines:
            next_c = lines[lj].content
            if (
                _is_blank_line(next_c)
                or _match_fence_open(next_c) is not None
                or _is_blockquote_line(next_c)
                or _is_log_or_stack_line(next_c)
                or _looks_like_multiline_json_start(lines, lj) is not None
                or _looks_like_multiline_xml_start(lines, lj) is not None
            ):
                break
            lj += 1
        block_start = lines[li].start
        block_end = lines[lj - 1].end
        sticky_parent_idx = _scan_inline_block(
            text, block_start, block_end, paragraph_id, drafts, sticky_parent_idx
        )
        li = lj

    # Materialize SegmentRecords with exact UTF-8 byte offsets and window partitions.
    total = len(drafts)
    use_window = max_visible_segments is not None and total > max_visible_segments
    if use_window:
        h_cnt = head_count if head_count is not None else (max_visible_segments // 2)
        t_cnt = tail_count if tail_count is not None else (max_visible_segments - h_cnt)
        if h_cnt < 0 or t_cnt < 0 or (h_cnt + t_cnt) == 0 or (h_cnt + t_cnt) >= total:
            use_window = False

    records: list[SegmentRecord] = []
    visible_ids: list[str] = []

    for idx, d in enumerate(drafts):
        seg_id = f"U{idx + 1}"
        parent_id = f"U{d.structural_parent_idx + 1}" if d.structural_parent_idx is not None else None
        b_start = char_to_byte[d.char_start]
        b_end = char_to_byte[d.char_end]
        seg_bytes = raw_bytes[b_start:b_end]
        seg_text = seg_bytes.decode("utf-8", errors="strict")
        if use_window:
            if idx < h_cnt:
                wpart = "HEAD"
                visible_ids.append(seg_id)
            elif idx >= total - t_cnt:
                wpart = "TAIL"
                visible_ids.append(seg_id)
            else:
                wpart = "OMITTED"
        else:
            wpart = "FULL"
            visible_ids.append(seg_id)

        records.append(
            SegmentRecord(
                seg_id=seg_id,
                paragraph_id=d.paragraph_id,
                raw_byte_start=b_start,
                raw_byte_end=b_end,
                seg_sha256=_sha256_hex(seg_bytes),
                segment_kind=d.segment_kind,
                structural_parent_id=parent_id,
                boundary_confidence=d.boundary_confidence,
                contains_unresolved_structure=d.contains_unresolved_structure,
                window_partition=wpart,
                text=seg_text,
            )
        )

    catalog_hash_payload = {
        "segmenter_version": SEGMENTER_VERSION,
        "raw_input_sha256": raw_sha,
        "raw_input_byte_length": len(raw_bytes),
        "segments": [r.to_canonical_hash_dict() for r in records],
    }
    catalog_sha = _sha256_hex(
        json.dumps(catalog_hash_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )

    return SegmentCatalog(
        segmenter_version=SEGMENTER_VERSION,
        raw_input_sha256=raw_sha,
        raw_input_byte_length=len(raw_bytes),
        segment_catalog_sha256=catalog_sha,
        segments=tuple(records),
        visible_seg_ids=tuple(visible_ids),
    )
