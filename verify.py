"""Check extracted articles against the PDF, word by word.

This deliberately does not reuse the extractor's layout logic. It takes the words in
the order they are stored in the PDF, cuts them into printed lines, and requires that
the extracted text is made of exactly those lines: each one whole, used once, with
nothing missing, added, or moved out of its line.
"""
from __future__ import annotations

import re
from collections import Counter

import pymupdf

HEADER_BAND = 36.0
FOOTER_BAND = 48.0
BULLETS = "•●▪◦‣∙·"
KEY_LINE = re.compile(r"^key\s*highlights?\b[\s:\-–]*$", re.I)
ENDS_WELL = re.compile(r"[.!?:;][\"'”’)\]]*$")


def _norm(text: str) -> str:
    return " ".join(text.split())


def _page_lines(page: pymupdf.Page) -> tuple[list[str], list[str], list[str], list[str]]:
    """(printed lines, header words, footer words, lines that may be two columns)."""
    h = page.rect.height
    lines, header, footer, current = [], [], [], []
    flags = pymupdf.TEXTFLAGS_WORDS & ~pymupdf.TEXT_PRESERVE_LIGATURES
    for w in page.get_text("words", flags=flags):
        x0, y0, x1, y1, text = w[:5]
        if y1 < HEADER_BAND or y0 > h - FOOTER_BAND:
            (header if y1 < HEADER_BAND else footer).append(text)
            continue
        prev = current[-1] if current else None
        if prev and not (abs((y0 + y1) - (prev[1] + prev[3])) / 2 < 3.5 and x0 >= prev[2] - 2):
            lines.append(current)
            current = []
        current.append(w)
    if current:
        lines.append(current)
    out, doubtful = [], []
    for words in lines:
        text = _norm(" ".join(w[4] for w in words)).lstrip(BULLETS + " ")
        if not text or KEY_LINE.match(text):
            continue
        out.append(text)
        # Justified lines have even gaps; one far wider gap may be a column gutter.
        if words[0][4].strip(BULLETS) == "":
            words = words[1:]
        gaps = sorted(b[0] - a[2] for a, b in zip(words, words[1:]))
        if len(gaps) > 1 and gaps[-1] > 12 and gaps[-1] > 2.5 * max(gaps[-2], 1):
            doubtful.append(text)
    return out, header, footer, doubtful


def _fits(output: str, line: str, pos: int) -> bool:
    end = pos + len(line)
    return output.startswith(line, pos) and (
        end == len(output) or output[end].isspace() or line.endswith("-"))


def _tiles(output: str, lines: list[str]) -> bool:
    """Is the output exactly these lines, in some order, each used once?"""
    left = Counter(lines)
    by_word: dict[str, list[str]] = {}
    for line in sorted(left, key=len, reverse=True):
        by_word.setdefault(line[:1], []).append(line)

    def options(pos):
        return iter([t for t in by_word.get(output[pos:pos + 1], ()) if left[t] and _fits(output, t, pos)])

    if not output:
        return not lines
    stack, steps = [(0, options(0), None)], 0
    while stack and steps < 200_000:
        steps += 1
        pos, opts, _ = stack[-1]
        line = next(opts, None)
        if line is None:
            _, _, used = stack.pop()
            if used is not None:
                left[used] += 1
            continue
        left[line] -= 1
        end = pos + len(line)
        while end < len(output) and output[end].isspace():
            end += 1
        if end == len(output):
            if not +left:
                return True
            left[line] += 1
            continue
        stack.append((end, options(end), line))
    return False


def _differences(output: str, lines: list[str]) -> tuple[list[str], list[str]]:
    """For the message only: (PDF lines not found whole, output left over)."""
    free = [(0, len(output))]
    missing = []
    for line in sorted(lines, key=len, reverse=True):
        for n, (a, b) in enumerate(free):
            pos = output.find(line, a, b)
            while pos >= 0 and not (_fits(output, line, pos) and
                                    (pos == 0 or output[pos - 1].isspace() or output[pos - 1] == "-")):
                pos = output.find(line, pos + 1, b)
            if pos >= 0:
                free[n:n + 1] = [(a, pos), (pos + len(line), b)]
                break
        else:
            missing.append(line)
    return missing, [t for a, b in free if (t := output[a:b].strip())]


def check(doc: pymupdf.Document, articles: list) -> list[list[str]]:
    """For each article, a list of problems (empty = the text is identical to the PDF)."""
    if not articles:
        return []
    first = min(p for a in articles for p in a.pages)
    pages = {p: _page_lines(doc[p - 1]) for p in range(first, doc.page_count + 1)}
    footers = Counter(t for page in pages.values() for t in set(page[2]))

    result = []
    for art in articles:
        problems = []
        lines = [line for p in art.pages for line in pages[p][0]]
        output = "\n".join(t for t in map(_norm, [art.title, art.location, *art.paragraphs,
                                                  *art.highlights, *art.links]) if t)
        if not _tiles(output, lines):
            missing, extra = _differences(output, lines)
            problems += [f"Line in the PDF is broken or missing: “{t}”" for t in missing]
            problems += [f"Text does not match the PDF: “{t}”" for t in extra]
            if not problems:
                problems.append("The text could not be matched to the PDF line by line.")
        for p in art.pages:
            _, header, footer, doubtful = pages[p]
            problems += [f"Two columns may have been joined (page {p}): “{t}”" for t in doubtful]
            # The header holds the article number, on the article's first page only.
            if other := [t for t in header if t != art.number or p != art.pages[0]]:
                problems.append(f"Page {p} is headed “{' '.join(other)}”, but was read as part of "
                                f"{art.number or art.title}. A temple may have been missed.")
            # Footers repeat on every page; anything else there would be lost text.
            lost = [t for t in footer if footers[t] < 2 and not t.isdigit()]
            if lost and len(pages) > 1:
                problems.append(f"Text at the foot of page {p} was left out: “{' '.join(lost)}”")
        # Whole lines in the wrong order leave a sentence cut in two.
        for t in art.paragraphs:
            if not ENDS_WELL.search(t):
                problems.append(f"Paragraph stops mid-sentence: “…{t[-60:]}”")
            if t[:1].islower():
                problems.append(f"Paragraph starts mid-sentence: “{t[:60]}…”")
        result.append(problems)
    return result
