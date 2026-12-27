"""Offsets are half-open Unicode code point intervals in UTF-8 decoded Markdown."""

from __future__ import annotations

from array import array
from bisect import bisect_right
from dataclasses import replace
import re

from markitdown._sanitizer import sanitize_knowledge_markdown


class _SourceText(str):
    offsets: array


def source_text(raw: str) -> str:
    offsets = array("q")
    clean = sanitize_knowledge_markdown(raw, offsets=offsets)
    if not offsets:
        return clean
    value = _SourceText(clean)
    value.offsets = offsets
    return value


class Sections:
    """Only explicit ATX headings establish context. A preamble is not a chapter."""

    def __init__(self, text: str):
        self.text = text
        self.offsets = getattr(text, "offsets", None)
        self.starts = []
        fenced = ""
        for match in re.finditer(r"(?m)^ {0,3}(`{3,}|~{3,}|#{1,6}(?=[ \t]))[^\n]*", text):
            marker = match[1]
            if fenced:
                if marker.startswith(fenced) and match[0].strip() == marker:
                    fenced = ""
            elif marker.startswith("#"):
                if self.offset(match.start()) >= 0:
                    self.starts.append(match.start())
            else:
                fenced = marker

    def offset(self, index):
        return self.offsets[index] if self.offsets is not None else index

    def at(self, start, end):
        index = bisect_right(self.starts, start)
        if not index or (index < len(self.starts) and self.starts[index] < end):
            return None
        return f"h:{self.offset(self.starts[index - 1])}"

    def _runs(self, start, end):
        """(relative start, relative end, source start, section) for unchanged runs."""
        cursor = start
        while cursor < end:
            raw = self.offset(cursor)
            if raw < 0:
                cursor += 1
                continue
            index = bisect_right(self.starts, cursor)
            stop = min(end, self.starts[index]) if index < len(self.starts) else end
            if self.offsets is not None:
                stop = next((i for i in range(cursor + 1, stop)
                             if self.offsets[i] != raw + i - cursor), stop)
            yield cursor - start, stop - start, raw, self.at(cursor, stop)
            cursor = stop

    def locate_chunk(self, spec):
        start, end = spec.char_start, spec.char_end
        runs = tuple(self._runs(start, end))
        contiguous = bool(runs) and sum(b - a for a, b, _, _ in runs) == end - start and (
            self.offset(end - 1) - self.offset(start) == end - start - 1
        )
        return replace(
            spec, section_id=self.at(start, end),
            char_start=self.offset(start) if contiguous else None,
            char_end=self.offset(end - 1) + 1 if contiguous else None,
            source_ranges=None if contiguous and len(runs) == 1 else runs,
        )

    def mention(self, quote, confidence, names=()):
        # A duplicate quote has no uniquely attributable occurrence. Never
        # infer a relation from the mere co-occurrence of its endpoints.
        for value in (quote, *names):
            if not value or not value.strip():
                continue
            start = self.text.find(value)
            if start < 0 or self.text.find(value, start + 1) >= 0:
                continue
            end = start + len(value)
            raw = self.offset(start)
            if raw < 0 or (self.offsets is not None and any(
                self.offset(i) != raw + i - start for i in range(start, end)
            )):
                continue
            if (value != quote or value in names) and not whole_term(self.text, start, end):
                continue
            return self.at(start, end), raw, raw + len(value), value, "direct", confidence
        return None, None, None, None, "document", None


def whole_term(text, start, end):
    def word(char):
        return char.isascii() and (char.isalnum() or char == "_")

    return not (
        (start and word(text[start - 1]) and word(text[start]))
        or (end < len(text) and word(text[end - 1]) and word(text[end]))
    )
