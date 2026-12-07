"""Ask Claude for a suggested answer to each question.

The Anthropic client is passed in, so tests can use a fake client and run
without an API key or network access.
"""

from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from form_parser import CHECKBOXES, CHOICE_TYPES, PARAGRAPH, Question
from textbook import TextbookContext, find_page_refs


DEFAULT_MODEL = "claude-sonnet-5-5"
MAX_TOKENS = 16_000

# Models that accept server-side refusal fallbacks: if the model declines a
# request, the API retries it on a suitable fallback model in the same call.
FALLBACK_MODELS = {
    "claude-sonnet-5-5",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-fable-5-2",
    "claude-fable-5-1",
}
FALLBACK_BETA = "server-side-fallback-2026-07-01"

CONFIDENCE_LEVELS = ("high", "medium", "low")

SYSTEM_INSTRUCTIONS = """\
You help a student check their answers to a Google Form quiz that they will fill in themselves.
For each question you get the question, its type and options, textbook material, and for
listening questions a transcript of the audio (made by speech recognition, so it may contain
small mistakes).

Rules:
- Base the answer on the textbook and the transcript. Use general knowledge only when they
  don't cover the question, and then lower your confidence and say so in the explanation.
- Multiple choice or dropdown: "answer" must be exactly one of the listed options, copied
  word for word.
- Checkboxes: "answer" is a list of every correct option, each copied word for word.
- Free response: write a clear, well-formed answer of 2-5 sentences, unless the question
  clearly asks for something shorter (a word, a number, a name) or longer.
- Write the answer in the language the question expects: if the question is in Korean (or
  another language), answer in that language unless it asks for a translation. Copy option
  text exactly as given, including any Korean.
- When the question names a textbook page (e.g. "p.74"), that is the page number printed in
  the book. Answer from that page. If the options are only labels such as "1)", "2)", "A",
  they refer to the numbered items (pictures, speakers, sentences) on that page: work out
  which item is right and answer with its label exactly as the option shows it.
- A checkbox question that asks for one thing ("choose the person who ...") gets one option.
- "explanation": one to three sentences (in English) on why this is the answer.
- "source": the page or section the answer comes from (e.g. "Page 42" or "Transcript"),
  followed by a short quote that supports it. Write "General knowledge" if neither source covers it.
- "confidence": "high" if the source states it directly, "medium" if it needs some
  inference, "low" if it is a guess or the sources disagree or are unclear.
"""


class AnswerError(Exception):
    """A readable error for the UI."""


@dataclass
class Answer:
    question: Question
    answer: Any = ""  # str, or list[str] for checkboxes
    explanation: str = ""
    source: str = ""
    confidence: str = "low"
    error: str | None = None
    notes: list[str] = field(default_factory=list)
    model: str = ""
    skipped: bool = False  # personal question: not sent to Claude

    @property
    def answer_text(self) -> str:
        if self.skipped:
            return "(fill this in yourself)"
        if isinstance(self.answer, list):
            return "; ".join(self.answer) if self.answer else "(none selected)"
        return str(self.answer)

    @property
    def is_low_confidence(self) -> bool:
        return self.error is None and not self.skipped and self.confidence == "low"


# ------------------------------------------------------------------ client


def resolve_api_key(settings_key: str | None = None) -> str | None:
    return os.environ.get("ANTHROPIC_API_KEY") or (settings_key or "").strip() or None


def create_client(api_key: str | None):
    if not api_key:
        raise AnswerError(
            "No Anthropic API key. Set the ANTHROPIC_API_KEY environment variable "
            "or enter a key in Settings."
        )
    try:
        import anthropic
    except ImportError as exc:
        raise AnswerError("The 'anthropic' package isn't installed. Run: pip install anthropic") from exc
    return anthropic.Anthropic(api_key=api_key)


def friendly_api_error(exc: Exception) -> str:
    """Turn an SDK exception into a short message (never includes the key)."""
    try:
        import anthropic
    except ImportError:
        return str(exc)
    if isinstance(exc, anthropic.AuthenticationError):
        return "The API key was rejected. Check it in Settings or ANTHROPIC_API_KEY."
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "This API key doesn't have access to that model or feature."
    if isinstance(exc, anthropic.NotFoundError):
        return "Model not found. Check the model name in Settings."
    if isinstance(exc, anthropic.RateLimitError):
        return "Rate limited by the API. Wait a minute and try again."
    if isinstance(exc, anthropic.BadRequestError):
        return f"The API rejected the request: {getattr(exc, 'message', exc)}"
    if isinstance(exc, anthropic.InternalServerError):
        return "The Claude API had a server error. Try again shortly."
    if isinstance(exc, anthropic.APIStatusError):
        return f"API error {exc.status_code}: {getattr(exc, 'message', exc)}"
    if isinstance(exc, anthropic.APIConnectionError):
        return "Couldn't connect to the Claude API. Check your internet connection."
    return f"{type(exc).__name__}: {exc}"


# ----------------------------------------------------------------- prompts


def build_system(ctx: TextbookContext | None) -> list[dict]:
    blocks: list[dict] = [{"type": "text", "text": SYSTEM_INSTRUCTIONS}]
    if ctx is not None and ctx.fits_whole:
        blocks.append(
            {
                "type": "text",
                "text": f"<textbook name=\"{ctx.book.name}\">\n{ctx.full_text}\n</textbook>",
                # The same textbook goes with every question, so cache it.
                "cache_control": {"type": "ephemeral"},
            }
        )
    return blocks


def _question_query(q: Question) -> str:
    return " ".join([q.title, q.description, q.section, q.section_description, *q.options])


def _labels_only(options: list[str]) -> bool:
    return bool(options) and all(re.fullmatch(r"\(?[0-9A-Za-z①-⑳ㄱ-ㅎ가-하]{1,2}[).]?", o.strip()) for o in options)


def question_page_refs(q: Question) -> list[int]:
    return find_page_refs(" ".join([q.title, q.description, q.section, q.section_description]))


def build_user_content(q: Question, ctx: TextbookContext | None, transcript: str = ""):
    """The user turn: referenced PDF pages (if any) as a document, then the question text."""
    text = build_user_message(q, ctx, transcript)
    refs = question_page_refs(q)
    if not (ctx and ctx.book.is_pdf and refs):
        return text
    indices = ctx.attached_page_indices(refs)
    if not indices:
        return text
    data = base64.standard_b64encode(ctx.pdf_for(indices)).decode("ascii")
    return [
        {
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf", "data": data},
            "title": f"Textbook, printed page(s) {', '.join(map(str, refs))}",
        },
        {"type": "text", "text": text},
    ]


def build_user_message(q: Question, ctx: TextbookContext | None, transcript: str = "") -> str:
    parts = [f"Question type: {q.type_label}"]
    if q.section:
        parts.append(f"Form section: {q.section}")
    if q.section_description:
        parts.append(f"Section instructions: {q.section_description}")
    parts.append(f"Question: {q.title}")
    if q.description:
        parts.append(f"Question details: {q.description}")
    if q.is_choice and q.options:
        how = "choose every correct option" if q.qtype == CHECKBOXES else "choose exactly one"
        opts = "\n".join(f"- {o}" for o in q.options)
        parts.append(f"Options ({how}):\n{opts}")
        if _labels_only(q.options):
            parts.append(
                "The options are only labels: they refer to the numbered items on the textbook "
                "page this question or its section points to."
            )
    elif q.qtype == PARAGRAPH:
        parts.append("Answer format: free response, 2-5 sentences unless the question needs more.")
    else:
        parts.append("Answer format: free response; keep it short if the question asks for a single fact.")

    page_refs = question_page_refs(q)
    attached = ctx.attached_page_indices(page_refs) if (ctx and ctx.book.is_pdf and page_refs) else []
    if ctx is None:
        parts.append("No textbook was provided.")
    else:
        if page_refs:
            refs = ", ".join(map(str, page_refs))
            if attached:
                pdf_pages = ", ".join(str(i + 1) for i in attached)
                parts.append(
                    f"The question refers to printed textbook page(s) {refs}. Those pages and the page "
                    f"after each are attached above as a PDF (file pages {pdf_pages}, in order). "
                    "Look at the pictures and numbered items on them."
                )
            else:
                parts.append(f"The question refers to printed textbook page(s) {refs}.")
        if ctx.book.scanned:
            if not attached:
                parts.append(
                    "The textbook is a scan and this question names no page, so no textbook pages "
                    "are attached. Lower your confidence if the answer depends on the book."
                )
        elif ctx.fits_whole:
            parts.append("The textbook text is in the system prompt.")
        elif not attached:
            excerpts = [
                f"<excerpt location=\"{c.label or 'unknown'}\">\n{c.text}\n</excerpt>"
                for c in ctx.relevant_chunks(_question_query(q))
            ]
            parts.append("Relevant textbook excerpts:\n" + "\n\n".join(excerpts))

    if q.listening:
        if transcript.strip():
            parts.append(
                "This is a listening question. Transcript of the audio:\n"
                f"<transcript>\n{transcript.strip()}\n</transcript>"
            )
        else:
            parts.append(
                "This is a listening question, but no transcript is available. "
                "Say so in the explanation and set confidence to low."
            )
    return "\n\n".join(parts)


def answer_schema(q: Question) -> dict:
    options = list(dict.fromkeys(q.options))  # dedupe, keep order
    if q.qtype == CHECKBOXES and options:
        answer = {"type": "array", "items": {"type": "string", "enum": options}}
    elif q.qtype in CHOICE_TYPES and options:
        answer = {"type": "string", "enum": options}
    else:
        answer = {"type": "string"}
    return {
        "type": "object",
        "properties": {
            "answer": answer,
            "explanation": {"type": "string"},
            "source": {"type": "string"},
            "confidence": {"type": "string", "enum": list(CONFIDENCE_LEVELS)},
        },
        "required": ["answer", "explanation", "source", "confidence"],
        "additionalProperties": False,
    }


# ----------------------------------------------------------------- parsing


def _norm(s: str) -> str:
    return re.sub(r"[\s\W_]+", " ", s).strip().lower()


def _match_option(value: str, options: list[str]) -> str | None:
    if value in options:
        return value
    nv = _norm(value)
    for o in options:
        if _norm(o) == nv:
            return o
    # "B) Paris" / "B" style answers
    m = re.match(r"^\(?([A-Za-z])[).:]?\s*(.*)$", value.strip())
    if m:
        rest = _norm(m.group(2))
        for o in options:
            if rest and _norm(o) == rest:
                return o
        if not m.group(2):
            idx = ord(m.group(1).lower()) - ord("a")
            if 0 <= idx < len(options):
                return options[idx]
    return None


def _parse_json(text: str) -> dict:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    raise AnswerError("Claude's reply wasn't valid JSON.")


def parse_answer(q: Question, data: dict) -> Answer:
    """Validate Claude's JSON against the question and build an Answer."""
    result = Answer(
        question=q,
        explanation=str(data.get("explanation", "")).strip(),
        source=str(data.get("source", "")).strip(),
        confidence=str(data.get("confidence", "low")).strip().lower(),
    )
    if result.confidence not in CONFIDENCE_LEVELS:
        result.confidence = "low"

    raw = data.get("answer", "")
    if q.is_choice and q.options:
        values = raw if isinstance(raw, list) else [raw]
        matched, unmatched = [], []
        for v in values:
            opt = _match_option(str(v), q.options)
            if opt is not None:
                if opt not in matched:
                    matched.append(opt)
            else:
                unmatched.append(str(v))
        if q.qtype != CHECKBOXES and len(matched) > 1:
            result.notes.append("Claude picked more than one option; only the first is shown.")
            matched = matched[:1]
        if unmatched:
            result.notes.append(f"Ignored text that isn't one of the options: {unmatched}")
        if not matched:
            result.confidence = "low"
            result.notes.append("The answer didn't match any option. Check this one yourself.")
        result.answer = matched if q.qtype == CHECKBOXES else (matched[0] if matched else "")
    else:
        result.answer = "; ".join(map(str, raw)) if isinstance(raw, list) else str(raw).strip()
    return result


# ---------------------------------------------------------------- answering


class Answerer:
    def __init__(self, client, model: str = DEFAULT_MODEL, textbook: TextbookContext | None = None):
        self.client = client
        self.model = (model or DEFAULT_MODEL).strip()
        self.textbook = textbook

    def _request(self, q: Question, transcript: str):
        kwargs = dict(
            model=self.model,
            max_tokens=MAX_TOKENS,
            system=build_system(self.textbook),
            messages=[{"role": "user", "content": build_user_content(q, self.textbook, transcript)}],
            output_config={"format": {"type": "json_schema", "schema": answer_schema(q)}},
        )
        if self.model in FALLBACK_MODELS:
            return self.client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **kwargs)
        return self.client.messages.create(**kwargs)

    def answer(self, q: Question, transcript: str = "") -> Answer:
        """Answer one question. Never raises: errors are stored on the Answer."""
        if q.personal:
            return Answer(
                question=q,
                skipped=True,
                confidence="",
                explanation="This asks for your own information, so it wasn't sent to Claude.",
            )
        try:
            response = self._request(q, transcript)
        except AnswerError as exc:
            return Answer(question=q, error=str(exc), model=self.model)
        except Exception as exc:
            return Answer(question=q, error=friendly_api_error(exc), model=self.model)

        stop = getattr(response, "stop_reason", None)
        if stop == "refusal":
            return Answer(question=q, error="Claude declined to answer this question.", model=self.model)
        if stop == "max_tokens":
            return Answer(question=q, error="The reply was cut off (max tokens). Try again.", model=self.model)

        text = "".join(
            getattr(b, "text", "") for b in getattr(response, "content", []) if getattr(b, "type", "") == "text"
        )
        try:
            result = parse_answer(q, _parse_json(text))
        except AnswerError as exc:
            return Answer(question=q, error=str(exc), model=self.model)
        result.model = getattr(response, "model", None) or self.model
        return result


# ------------------------------------------------------------------- export


def export_markdown(answers: list[Answer], title: str = "Suggested answers") -> str:
    lines = [f"# {title}", "", f"_Generated {datetime.now():%Y-%m-%d %H:%M}. Check every answer before you enter it._", ""]
    for n, a in enumerate(answers, start=1):
        q = a.question
        lines.append(f"## {n}. {q.title}")
        lines.append("")
        lines.append(f"*{q.type_label}{' · listening' if q.listening else ''}*")
        if q.options:
            lines.append("")
            lines.extend(f"- {o}" for o in q.options)
        lines.append("")
        if a.error:
            lines.append(f"**Error:** {a.error}")
        elif a.skipped:
            lines.append("**Skipped:** personal question, fill this in yourself.")
        else:
            flag = " ⚠️" if a.is_low_confidence else ""
            lines.append(f"**Answer:** {a.answer_text}")
            lines.append("")
            lines.append(f"**Explanation:** {a.explanation}")
            lines.append("")
            lines.append(f"**Source:** {a.source}")
            lines.append("")
            lines.append(f"**Confidence:** {a.confidence}{flag}")
            for note in a.notes:
                lines.append("")
                lines.append(f"> Note: {note}")
        lines.append("")
    return "\n".join(lines)


def export_text(answers: list[Answer], title: str = "Suggested answers") -> str:
    lines = [title, "=" * len(title), f"Generated {datetime.now():%Y-%m-%d %H:%M}. Check every answer before you enter it.", ""]
    for n, a in enumerate(answers, start=1):
        q = a.question
        lines.append(f"{n}. {q.title}")
        lines.append(f"   Type: {q.type_label}{' (listening)' if q.listening else ''}")
        if q.options:
            lines.append("   Options: " + " | ".join(q.options))
        if a.error:
            lines.append(f"   ERROR: {a.error}")
        elif a.skipped:
            lines.append("   SKIPPED: personal question, fill this in yourself.")
        else:
            flag = "  <-- LOW CONFIDENCE, double-check" if a.is_low_confidence else ""
            lines.append(f"   Answer: {a.answer_text}")
            lines.append(f"   Explanation: {a.explanation}")
            lines.append(f"   Source: {a.source}")
            lines.append(f"   Confidence: {a.confidence}{flag}")
            for note in a.notes:
                lines.append(f"   Note: {note}")
        lines.append("")
    return "\n".join(lines)
