"""Load a textbook (PDF, DOCX or TXT) and pick the parts relevant to a question.

If the whole book fits in the token budget it is sent as-is (with page markers
so Claude can cite pages). Otherwise it is split into overlapping chunks and
each question gets the best few chunks by BM25 score.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

# Rough rule of thumb: one token is about four characters of English text.
CHARS_PER_TOKEN = 4

STOPWORDS = frozenset(
    """a about above after again against all am an and any are as at be because been
    before being below between both but by can could did do does doing down during each
    few for from further had has have having he her here hers him his how i if in into
    is it its itself just me more most my no nor not now of off on once only or other
    our ours out over own same she should so some such than that the their theirs them
    then there these they this those through to too under until up very was we were
    what when where which while who whom why will with would you your yours
    following true false best describes""".split()
)


class TextbookError(Exception):
    """Raised when a textbook file can't be read."""


@dataclass
class Page:
    label: str  # "12" for a PDF page, "§3" for a DOCX section, "" for plain text
    text: str


@dataclass
class Chunk:
    index: int
    label: str
    text: str
    tokens: list[str] = field(default_factory=list, repr=False)


@dataclass
class Textbook:
    path: str
    pages: list[Page]

    @property
    def name(self) -> str:
        return Path(self.path).name

    @property
    def is_pdf(self) -> bool:
        return self.path.lower().endswith(".pdf")

    @property
    def scanned(self) -> bool:
        """A PDF of page images with (almost) no text layer."""
        return self.is_pdf and self.char_count < 20 * max(1, len(self.pages))

    @property
    def full_text(self) -> str:
        parts = []
        for p in self.pages:
            if not p.text.strip():
                continue
            header = f"--- {_label_name(p.label)} ---\n" if p.label else ""
            parts.append(header + p.text.strip())
        return "\n\n".join(parts)

    @property
    def char_count(self) -> int:
        return sum(len(p.text) for p in self.pages)

    @property
    def estimated_tokens(self) -> int:
        return estimate_tokens(self.full_text)


def _label_name(label: str) -> str:
    if not label:
        return ""
    return label if label.startswith("§") else f"Page {label}"


_PAGE_REF = re.compile(
    r"\b(?:pp?\.|pages?)\s*(\d{1,4})(?:\s*[-–~]\s*(\d{1,4}))?|(\d{1,4})\s*(?:[-–~]\s*(\d{1,4})\s*)?쪽",
    re.I,
)


def find_page_refs(text: str) -> list[int]:
    """Printed page numbers mentioned in a question, e.g. "p.74", "pp. 74-75", "74쪽"."""
    pages: list[int] = []
    for m in _PAGE_REF.finditer(text or ""):
        start = int(m.group(1) or m.group(3))
        end_s = m.group(2) or m.group(4)
        end = int(end_s) if end_s else start
        if end < start or end - start > 5:
            end = start
        for n in range(start, end + 1):
            if n not in pages:
                pages.append(n)
    return pages


def _has_printed_number(text: str, n: int) -> bool:
    """True if the page prints number n on its own line near the top or bottom."""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    edge = lines[:3] + lines[-3:]
    pat = re.compile(rf"^(?:p\.?\s*|-\s*)?{n}(?:\s*-)?$|^{n}\s+\S.{{0,60}}$|^.{{0,60}}\S\s+{n}$", re.I)
    return any(pat.match(ln) for ln in edge)


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


# ------------------------------------------------------------------- loading


def load_textbook(path: str) -> Textbook:
    p = Path(path)
    if not p.exists():
        raise TextbookError(f"File not found: {path}")
    suffix = p.suffix.lower()
    try:
        if suffix == ".pdf":
            pages = _load_pdf(p)
        elif suffix == ".docx":
            pages = _load_docx(p)
        elif suffix in (".txt", ".md", ".text"):
            pages = _load_txt(p)
        else:
            raise TextbookError("Unsupported file type. Choose a PDF, DOCX or TXT file.")
    except TextbookError:
        raise
    except Exception as exc:  # library-specific parse errors
        raise TextbookError(f"Couldn't read {p.name}: {exc}") from exc

    if suffix == ".pdf":
        # Keep every page (even image-only ones) so page numbers stay correct.
        if not pages:
            raise TextbookError(f"{p.name} has no pages.")
        return Textbook(path=str(p), pages=pages)
    pages = [pg for pg in pages if pg.text.strip()]
    if not pages:
        raise TextbookError(f"No text found in {p.name}.")
    return Textbook(path=str(p), pages=pages)


MAX_ATTACHED_PAGES = 6


def extract_pdf_pages(path: str, indices: list[int]) -> bytes:
    """Copy the given 0-based pages of a PDF into a new, small PDF."""
    import io

    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(path)
    writer = PdfWriter()
    for i in indices:
        writer.add_page(reader.pages[i])
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _load_pdf(path: Path) -> list[Page]:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception as exc:
            raise TextbookError("This PDF is password protected.") from exc
    pages = []
    for i, page in enumerate(reader.pages, start=1):
        pages.append(Page(label=str(i), text=page.extract_text() or ""))
    return pages


def _load_docx(path: Path) -> list[Page]:
    import docx

    document = docx.Document(str(path))
    # DOCX has no fixed pages; split on headings so excerpts can still be cited.
    sections: list[Page] = []
    current_title, current_lines = "", []

    def flush():
        if current_lines:
            label = f"§ {current_title}" if current_title else f"§{len(sections) + 1}"
            sections.append(Page(label=label, text="\n".join(current_lines)))

    for para in document.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        style = (para.style.name or "").lower() if para.style is not None else ""
        if style.startswith("heading") or style == "title":
            flush()
            current_title, current_lines = text, [text]
        else:
            current_lines.append(text)
    flush()

    for table in document.tables:
        rows = [" | ".join(c.text.strip() for c in row.cells) for row in table.rows]
        if rows:
            sections.append(Page(label=f"§ Table {len(sections) + 1}", text="\n".join(rows)))
    return sections


def _load_txt(path: Path) -> list[Page]:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    # Form feeds mark page breaks in text exported from PDFs.
    parts = text.split("\f")
    if len(parts) > 1:
        return [Page(label=str(i), text=t) for i, t in enumerate(parts, start=1)]
    return [Page(label="", text=text)]


# ------------------------------------------------------------------ chunking


def tokenize(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOPWORDS and len(w) > 1]


def chunk_textbook(book: Textbook, words_per_chunk: int = 600, overlap: int = 100) -> list[Chunk]:
    """Split the book into overlapping word windows, keeping page labels."""
    # Build one word stream that remembers which page each word came from.
    words: list[tuple[str, str]] = []
    for page in book.pages:
        words.extend((w, page.label) for w in page.text.split())

    chunks: list[Chunk] = []
    step = max(1, words_per_chunk - overlap)
    for start in range(0, len(words), step):
        window = words[start : start + words_per_chunk]
        if not window:
            break
        labels = []
        for _, lab in window:
            if lab and lab not in labels:
                labels.append(lab)
        text = " ".join(w for w, _ in window)
        chunks.append(Chunk(index=len(chunks), label=_range_label(labels), text=text, tokens=tokenize(text)))
        if start + words_per_chunk >= len(words):
            break
    return chunks


def _range_label(labels: list[str]) -> str:
    if not labels:
        return ""
    if len(labels) == 1:
        return _label_name(labels[0])
    if all(lab.isdigit() for lab in labels):
        return f"Pages {labels[0]}–{labels[-1]}"
    return ", ".join(_label_name(lab) for lab in labels)


class BM25:
    """Small Okapi BM25 implementation (no extra dependency)."""

    def __init__(self, docs: list[list[str]], k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.docs = docs
        self.doc_freqs = [Counter(d) for d in docs]
        self.doc_len = [len(d) for d in docs]
        self.avgdl = (sum(self.doc_len) / len(docs)) if docs else 0.0
        df: Counter = Counter()
        for d in docs:
            df.update(set(d))
        n = len(docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def scores(self, query: list[str]) -> list[float]:
        out = []
        for freqs, dl in zip(self.doc_freqs, self.doc_len):
            s = 0.0
            for term in query:
                f = freqs.get(term)
                if not f:
                    continue
                denom = f + self.k1 * (1 - self.b + self.b * dl / (self.avgdl or 1))
                s += self.idf.get(term, 0.0) * f * (self.k1 + 1) / denom
            out.append(s)
        return out


class TextbookContext:
    """Decides, per question, which textbook text goes into the prompt."""

    def __init__(self, book: Textbook, max_tokens: int = 150_000, top_k: int = 6,
                 page_offset: int | None = None):
        self.book = book
        self.max_tokens = max_tokens
        self.top_k = top_k
        # PDF page number = printed page number + page_offset (None = work it out).
        self.page_offset = page_offset
        self.full_text = book.full_text
        self.fits_whole = not book.scanned and estimate_tokens(self.full_text) <= max_tokens
        self.chunks: list[Chunk] = []
        self._bm25: BM25 | None = None
        self._pdf_cache: dict[tuple, bytes] = {}
        if not self.fits_whole and not book.scanned:
            self.chunks = chunk_textbook(book)
            self._bm25 = BM25([c.tokens for c in self.chunks])

    @property
    def mode_description(self) -> str:
        tokens = estimate_tokens(self.full_text)
        if self.book.scanned:
            offset = (
                f"printed page N = PDF page N{self.page_offset:+d}" if self.page_offset is not None
                else "page offset not set: printed page N is assumed to be PDF page N"
            )
            return (
                "Scanned PDF (no text layer). The page a question points to (e.g. p.74) and the "
                f"page after it are sent to Claude as page images ({offset})."
            )
        if self.fits_whole:
            return f"Whole textbook sent with each question (~{tokens:,} tokens, cached)."
        return (
            f"Textbook is ~{tokens:,} tokens (over the {self.max_tokens:,} limit): "
            f"split into {len(self.chunks)} chunks, top {self.top_k} sent per question."
        )

    def page_indices_for(self, printed_page: int) -> list[int]:
        """0-based indexes of the file pages showing this printed page number."""
        n = len(self.book.pages)
        if self.page_offset is not None:
            idx = printed_page + self.page_offset - 1
            return [idx] if 0 <= idx < n else []
        found = [i for i, p in enumerate(self.book.pages) if _has_printed_number(p.text, printed_page)]
        if found:
            return found[:2]
        return [printed_page - 1] if 0 < printed_page <= n else []

    def pages_for(self, printed_page: int) -> list[Page]:
        return [self.book.pages[i] for i in self.page_indices_for(printed_page)]

    def attached_page_indices(self, printed_pages: list[int]) -> list[int]:
        """Pages to send as images: each referenced page plus the one after it."""
        out: list[int] = []
        for n in printed_pages:
            for i in self.page_indices_for(n):
                for j in (i, i + 1):
                    if j < len(self.book.pages) and j not in out:
                        out.append(j)
        return sorted(out)[:MAX_ATTACHED_PAGES]

    def pdf_for(self, indices: list[int]) -> bytes:
        key = tuple(indices)
        if key not in self._pdf_cache:
            self._pdf_cache[key] = extract_pdf_pages(self.book.path, indices)
        return self._pdf_cache[key]

    def relevant_chunks(self, query: str, k: int | None = None) -> list[Chunk]:
        if self.fits_whole or not self._bm25:
            return []
        k = k or self.top_k
        scores = self._bm25.scores(tokenize(query))
        ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        picked = [i for i in ranked[:k] if scores[i] > 0] or ranked[:k]
        return [self.chunks[i] for i in sorted(picked)]  # keep book order
