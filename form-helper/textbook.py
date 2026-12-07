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
    def full_text(self) -> str:
        parts = []
        for p in self.pages:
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

    pages = [pg for pg in pages if pg.text.strip()]
    if not pages:
        raise TextbookError(
            f"No text found in {p.name}. If it's a scanned PDF, run it through OCR first."
        )
    return Textbook(path=str(p), pages=pages)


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

    def __init__(self, book: Textbook, max_tokens: int = 150_000, top_k: int = 6):
        self.book = book
        self.max_tokens = max_tokens
        self.top_k = top_k
        self.full_text = book.full_text
        self.fits_whole = estimate_tokens(self.full_text) <= max_tokens
        self.chunks: list[Chunk] = []
        self._bm25: BM25 | None = None
        if not self.fits_whole:
            self.chunks = chunk_textbook(book)
            self._bm25 = BM25([c.tokens for c in self.chunks])

    @property
    def mode_description(self) -> str:
        tokens = estimate_tokens(self.full_text)
        if self.fits_whole:
            return f"Whole textbook sent with each question (~{tokens:,} tokens, cached)."
        return (
            f"Textbook is ~{tokens:,} tokens (over the {self.max_tokens:,} limit): "
            f"split into {len(self.chunks)} chunks, top {self.top_k} sent per question."
        )

    def relevant_chunks(self, query: str, k: int | None = None) -> list[Chunk]:
        if self.fits_whole or not self._bm25:
            return []
        k = k or self.top_k
        scores = self._bm25.scores(tokenize(query))
        ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        picked = [i for i in ranked[:k] if scores[i] > 0] or ranked[:k]
        return [self.chunks[i] for i in sorted(picked)]  # keep book order
