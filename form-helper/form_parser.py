"""Fetch a public Google Form and turn it into a list of questions.

The viewform page embeds the whole form definition as a JavaScript array named
``FB_PUBLIC_LOAD_DATA_``. This module pulls that array out of the HTML and maps
each item to a :class:`Question`. If the page can't be parsed, the user can
paste the questions instead (see :func:`parse_manual_questions`).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse, urlunparse

# Google Forms item type codes (as found in FB_PUBLIC_LOAD_DATA_).
TYPE_SHORT_ANSWER = 0
TYPE_PARAGRAPH = 1
TYPE_MULTIPLE_CHOICE = 2
TYPE_DROPDOWN = 3
TYPE_CHECKBOXES = 4
TYPE_LINEAR_SCALE = 5
TYPE_TITLE_AND_DESCRIPTION = 6
TYPE_GRID = 7
TYPE_SECTION = 8
TYPE_DATE = 9
TYPE_TIME = 10
TYPE_IMAGE = 11
TYPE_VIDEO = 12
TYPE_FILE_UPLOAD = 13

SHORT_ANSWER = "short_answer"
PARAGRAPH = "paragraph"
MULTIPLE_CHOICE = "multiple_choice"
CHECKBOXES = "checkboxes"
DROPDOWN = "dropdown"

CHOICE_TYPES = {MULTIPLE_CHOICE, CHECKBOXES, DROPDOWN}

TYPE_LABELS = {
    SHORT_ANSWER: "Short answer",
    PARAGRAPH: "Paragraph",
    MULTIPLE_CHOICE: "Multiple choice",
    CHECKBOXES: "Checkboxes",
    DROPDOWN: "Dropdown",
}

_LISTENING_WORDS = re.compile(
    r"\b(listen\w*|audio|video|recording|youtube)\b|듣기|들어\s*봅시다|들어\s*보세요|청해|녹음|오디오|비디오|동영상|영상", re.I
)
# Questions about the person filling in the form: Claude can't know these.
# Korean fields must START the question ("이름이 무엇입니까?"), so a listening
# question like "이 사람의 이름은?" is not skipped.
_PERSONAL_START = re.compile(
    r"^\s*((full|first|last)\s+name|name|surname|e-?mail(\s+address)?|student\s*(id|number|no)"
    r"|phone(\s+number)?|class\s+section)\b"
    r"|^\s*((당신|본인|학생)의\s*)?(이름|성함|학번|이메일|전화번호|연락처|분반)",
    re.I,
)
_PERSONAL_ANYWHERE = re.compile(
    r"\byour\s+((full|first|last)\s+)?(name|e-?mail|student\s*(id|number)|phone)\b", re.I
)


def is_personal_question(title: str) -> bool:
    title = title or ""
    return bool(_PERSONAL_START.search(title) or _PERSONAL_ANYWHERE.search(title))


class FormParseError(Exception):
    """Raised when a form URL or page can't be turned into questions."""


@dataclass
class Question:
    id: str
    title: str
    qtype: str
    options: list[str] = field(default_factory=list)
    description: str = ""
    section: str = ""
    section_description: str = ""  # e.g. "p.74": often says which textbook page to use
    required: bool = False
    listening: bool = False
    personal: bool = False  # asks for the user's own info (name, ID...): never sent to Claude

    @property
    def is_choice(self) -> bool:
        return self.qtype in CHOICE_TYPES

    @property
    def type_label(self) -> str:
        return TYPE_LABELS.get(self.qtype, self.qtype)


@dataclass
class Form:
    title: str
    description: str
    questions: list[Question]


# --------------------------------------------------------------------------- URL


def normalize_form_url(url: str) -> str:
    """Validate a Google Form URL and point it at the public viewform page."""
    url = (url or "").strip()
    if not url:
        raise FormParseError("Please paste a Google Form URL.")
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    parsed = urlparse(url)
    host = parsed.netloc.lower()

    if host in ("forms.gle", "www.forms.gle"):
        return url  # short link; requests will follow the redirect
    if host not in ("docs.google.com", "forms.google.com"):
        raise FormParseError(
            "That doesn't look like a Google Form URL. It should start with "
            "https://docs.google.com/forms/ or https://forms.gle/."
        )
    if "/forms/" not in parsed.path:
        raise FormParseError("That Google URL isn't a form (no /forms/ in the path).")

    path = parsed.path
    # Editor and response links -> public viewform page.
    path = re.sub(r"/(edit|viewanalytics|formResponse|prefill)/?$", "/viewform", path)
    if not path.rstrip("/").endswith("viewform"):
        path = path.rstrip("/") + "/viewform"
    return urlunparse((parsed.scheme or "https", parsed.netloc, path, "", "", ""))


SIGN_IN_HELP = (
    "This form requires a Google sign-in (for example because it records your email), "
    "so the app can't download it by itself.\n\n"
    "Instead: open the form in your browser while signed in, press Ctrl+S (Cmd+S on a Mac) "
    "to save the page as HTML, then click 'Open saved page…' and choose that file. "
    "All pages of the form are in that one file, even the ones behind 'Next'."
)


def fetch_form_html(url: str, timeout: float = 20.0) -> str:
    """Download the viewform page. Raises FormParseError with a readable message."""
    import requests  # imported lazily so tests don't need it

    normalized = normalize_form_url(url)
    try:
        resp = requests.get(
            normalized,
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 (form-helper desktop app)"},
        )
    except requests.exceptions.RequestException as exc:
        raise FormParseError(f"Couldn't reach Google Forms: {exc}") from exc

    if "accounts.google.com" in resp.url or "ServiceLogin" in resp.url:
        raise FormParseError(SIGN_IN_HELP)
    if resp.status_code == 404:
        raise FormParseError("Form not found (404). Check the URL.")
    if resp.status_code >= 400:
        raise FormParseError(f"Google Forms returned HTTP {resp.status_code}.")
    return resp.text


# ------------------------------------------------------------------- page parse


def extract_load_data(html: str) -> list:
    """Return the decoded FB_PUBLIC_LOAD_DATA_ array from the page HTML."""
    match = re.search(
        r"FB_PUBLIC_LOAD_DATA_\s*=\s*(.*?);\s*</script>", html, re.S
    )
    if not match:
        raise FormParseError(
            "Couldn't find the form data in the page. The form may be closed, "
            "private, or Google changed the page format. Paste the questions in by hand instead."
        )
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise FormParseError(f"The form data couldn't be decoded: {exc}") from exc
    if not isinstance(data, list) or len(data) < 2 or not isinstance(data[1], list):
        raise FormParseError("The form data has an unexpected shape.")
    return data


def _get(seq, *idx, default=None):
    cur = seq
    for i in idx:
        if not isinstance(cur, list) or i >= len(cur) or cur[i] is None:
            return default
        cur = cur[i]
    return cur


def _options(entry) -> list[str]:
    opts = []
    for opt in _get(entry, 1, default=[]) or []:
        text = _get(opt, 0, default="")
        if isinstance(text, str) and text.strip():
            opts.append(text.strip())
        elif _get(opt, 4) == 1:  # the "Other: ____" option
            opts.append("Other")
    return opts


def parse_load_data(data: list) -> Form:
    """Turn a decoded FB_PUBLIC_LOAD_DATA_ array into a Form."""
    info = data[1]
    description = _get(info, 0, default="") or ""
    title = _get(info, 8) or (data[3] if len(data) > 3 and isinstance(data[3], str) else "")
    items = _get(info, 1, default=[]) or []

    questions: list[Question] = []
    section = ""
    section_desc = ""
    section_is_listening = False

    for item in items:
        if not isinstance(item, list) or len(item) < 4:
            continue
        item_id = str(_get(item, 0, default=len(questions)))
        q_title = (_get(item, 1, default="") or "").strip()
        q_desc = (_get(item, 2, default="") or "").strip()
        code = _get(item, 3)
        entries = _get(item, 4, default=[]) or []

        if code == TYPE_SECTION:
            section = q_title
            section_desc = q_desc
            section_is_listening = bool(_LISTENING_WORDS.search(f"{q_title} {q_desc}"))
            continue
        if code == TYPE_VIDEO:
            # A video in a section usually means a listening section.
            section_is_listening = True
            continue
        if code in (TYPE_TITLE_AND_DESCRIPTION, TYPE_IMAGE):
            if _LISTENING_WORDS.search(f"{q_title} {q_desc}"):
                section_is_listening = True
            continue

        def make(qid, qtitle, qtype, options, required):
            listening = section_is_listening or bool(
                _LISTENING_WORDS.search(f"{qtitle} {q_desc}")
            )
            return Question(
                id=qid,
                title=qtitle or "(untitled question)",
                qtype=qtype,
                options=options,
                description=q_desc,
                section=section,
                section_description=section_desc,
                required=bool(required),
                listening=listening,
                personal=is_personal_question(qtitle),
            )

        entry = entries[0] if entries else None
        required = _get(entry, 2, default=0)

        if code == TYPE_SHORT_ANSWER:
            questions.append(make(item_id, q_title, SHORT_ANSWER, [], required))
        elif code == TYPE_PARAGRAPH:
            questions.append(make(item_id, q_title, PARAGRAPH, [], required))
        elif code == TYPE_MULTIPLE_CHOICE:
            questions.append(make(item_id, q_title, MULTIPLE_CHOICE, _options(entry), required))
        elif code == TYPE_DROPDOWN:
            questions.append(make(item_id, q_title, DROPDOWN, _options(entry), required))
        elif code == TYPE_CHECKBOXES:
            questions.append(make(item_id, q_title, CHECKBOXES, _options(entry), required))
        elif code == TYPE_LINEAR_SCALE:
            questions.append(make(item_id, q_title, MULTIPLE_CHOICE, _options(entry), required))
        elif code == TYPE_GRID:
            # Each grid row becomes its own question.
            for n, row in enumerate(entries):
                row_label = _get(row, 3, 0, default=f"Row {n + 1}")
                is_checkbox = bool(_get(row, 11, 0))
                questions.append(
                    make(
                        f"{item_id}.{n}",
                        f"{q_title} — {row_label}",
                        CHECKBOXES if is_checkbox else MULTIPLE_CHOICE,
                        _options(row),
                        _get(row, 2, default=0),
                    )
                )
        elif code in (TYPE_DATE, TYPE_TIME):
            questions.append(make(item_id, q_title, SHORT_ANSWER, [], required))
        # File upload and unknown types are skipped: nothing to answer with text.

    if not questions:
        raise FormParseError("The form was read, but it has no answerable questions.")
    return Form(title=title or "Untitled form", description=description, questions=questions)


def parse_form_html(html: str) -> Form:
    return parse_load_data(extract_load_data(html))


def load_form_file(path: str) -> Form:
    """Parse a form page the user saved from their browser (works for sign-in forms)."""
    try:
        with open(path, "rb") as fh:
            html = fh.read().decode("utf-8", errors="replace")
    except OSError as exc:
        raise FormParseError(f"Couldn't open {path}: {exc}") from exc
    if "FB_PUBLIC_LOAD_DATA_" not in html:
        raise FormParseError(
            "That file doesn't contain Google Form data. Save the form page itself "
            "(the one with the questions), not a response or confirmation page."
        )
    return parse_form_html(html)


def load_form(url: str) -> Form:
    """Fetch and parse a public Google Form."""
    return parse_form_html(fetch_form_html(url))


# --------------------------------------------------------------- manual entry

MANUAL_HELP = """\
Separate questions with a blank line. The first line is the question; the
lines after it are the options (start them with "-", "*", "a)", "A." or "(a)").

Optional tags anywhere in the question line:
  [checkboxes]  more than one option can be right
  [dropdown]    a dropdown question
  [paragraph]   a free-response answer (the default when there are no options)
  [short]       a short free-response answer
  [listening]   use the listening transcript for this question
  [skip]        your own info (name, student ID...): not sent to Claude

Example:

1. What is the capital of France?
a) Berlin
b) Paris
c) Rome

2. Explain photosynthesis in your own words. [paragraph]

3. What did the speaker say about rivers? [listening]
"""

_OPTION_LINE = re.compile(r"^\s*(?:[-*•]|\(?[a-zA-Z]\)|[a-zA-Z][.)]|\(?\d+\))\s+(.*\S)\s*$")
_NUMBER_PREFIX = re.compile(r"^\s*(?:Q(?:uestion)?\s*)?\d+\s*[.):-]\s*", re.I)
_TAG = re.compile(r"\[(checkboxes|checkbox|dropdown|paragraph|listening|short|skip)\]", re.I)


def parse_manual_questions(text: str) -> list[Question]:
    """Parse questions the user typed or pasted by hand."""
    blocks = [b for b in re.split(r"\n\s*\n", text.strip()) if b.strip()]
    questions: list[Question] = []
    for block in blocks:
        lines = [ln for ln in block.splitlines() if ln.strip()]
        title_lines, options = [], []
        for ln in lines:
            m = _OPTION_LINE.match(ln)
            if m and title_lines:
                options.append(m.group(1).strip())
            elif options:
                options[-1] += " " + ln.strip()  # wrapped option text
            else:
                title_lines.append(ln.strip())
        title = " ".join(title_lines)
        tags = {t.lower() for t in _TAG.findall(title)}
        title = _NUMBER_PREFIX.sub("", _TAG.sub("", title)).strip()
        if not title:
            continue

        if "checkboxes" in tags or "checkbox" in tags:
            qtype = CHECKBOXES
        elif "dropdown" in tags:
            qtype = DROPDOWN
        elif options:
            qtype = MULTIPLE_CHOICE
        elif "paragraph" in tags:
            qtype = PARAGRAPH
        else:
            qtype = SHORT_ANSWER if "short" in tags else PARAGRAPH
        questions.append(
            Question(
                id=f"m{len(questions) + 1}",
                title=title,
                qtype=qtype,
                options=options if qtype in CHOICE_TYPES else [],
                listening="listening" in tags,
                personal="skip" in tags or is_personal_question(title),
            )
        )
    if not questions:
        raise FormParseError("No questions found. See the format help above the text box.")
    return questions
