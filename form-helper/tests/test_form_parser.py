import json

import pytest

import form_parser as fp

# A trimmed-down FB_PUBLIC_LOAD_DATA_ value in the shape Google Forms uses.
SAMPLE_DATA = [
    None,
    [
        "A short quiz on chapter 3.",
        [
            [101, "Which planet is known as the Red Planet?", None, 2,
             [[1001, [["Venus", None, None, None, 0], ["Mars", None, None, None, 0],
                      ["Jupiter", None, None, None, 0]], 1]]],
            [102, "Select all the gas giants.", None, 4,
             [[1002, [["Jupiter"], ["Saturn"], ["Earth"], ["", None, None, None, 1]], 0]]],
            [103, "Your name", None, 0, [[1003, None, 1]]],
            [104, "Explain why Mars is red.", "Use the textbook.", 1, [[1004, None, 0]]],
            [105, "Pick a chapter", None, 3, [[1005, [["Ch 1"], ["Ch 2"]], 0]]],
            [106, "Listening section", "Watch the video, then answer.", 8, None],
            [107, "Lecture video", None, 12, None, None, ["dQw4w9WgXcQ", None, [320, 180]]],
            [108, "What did the speaker say about Olympus Mons?", None, 0, [[1008, None, 1]]],
            [109, "Rate the lecture", None, 5, [[1009, [["1"], ["2"], ["3"]], 0, ["Bad", "Good"]]]],
            [110, "Match each moon", None, 7,
             [[1101, [["Mars"], ["Jupiter"]], 0, ["Phobos"]],
              [1102, [["Mars"], ["Jupiter"]], 0, ["Europa"]]]],
            [111, "Upload a file", None, 13, [[1111, None, 0]]],
        ],
        None, None, None, None, None, None,
        "Astronomy Quiz",
    ],
    "/forms",
    "Astronomy Quiz (file name)",
]


def sample_html(data=SAMPLE_DATA):
    return (
        "<html><head><script>var foo = 1;</script>"
        f"<script type=\"text/javascript\" nonce=\"x\">var FB_PUBLIC_LOAD_DATA_ = {json.dumps(data)}\n;</script>"
        "</head><body></body></html>"
    )


def test_parses_title_and_questions():
    form = fp.parse_form_html(sample_html())
    assert form.title == "Astronomy Quiz"
    assert form.description == "A short quiz on chapter 3."
    titles = [q.title for q in form.questions]
    assert "Upload a file" not in titles  # file upload is skipped
    assert "Listening section" not in titles  # section headers aren't questions
    assert len(form.questions) == 9  # 7 regular + 2 grid rows


def test_question_types_and_options():
    qs = {q.id: q for q in fp.parse_form_html(sample_html()).questions}
    assert qs["101"].qtype == fp.MULTIPLE_CHOICE
    assert qs["101"].options == ["Venus", "Mars", "Jupiter"]
    assert qs["101"].required is True
    assert qs["102"].qtype == fp.CHECKBOXES
    assert qs["102"].options == ["Jupiter", "Saturn", "Earth", "Other"]
    assert qs["103"].qtype == fp.SHORT_ANSWER and qs["103"].options == []
    assert qs["104"].qtype == fp.PARAGRAPH
    assert qs["104"].description == "Use the textbook."
    assert qs["105"].qtype == fp.DROPDOWN
    assert qs["109"].qtype == fp.MULTIPLE_CHOICE and qs["109"].options == ["1", "2", "3"]
    assert qs["110.0"].title == "Match each moon — Phobos"
    assert qs["110.1"].options == ["Mars", "Jupiter"]


def test_listening_section_detected():
    qs = {q.id: q for q in fp.parse_form_html(sample_html()).questions}
    assert not qs["101"].listening
    assert qs["108"].listening
    assert qs["108"].section == "Listening section"


def test_missing_data_raises():
    with pytest.raises(fp.FormParseError):
        fp.parse_form_html("<html>no form here</html>")


def test_bad_json_raises():
    with pytest.raises(fp.FormParseError):
        fp.parse_form_html("<script>var FB_PUBLIC_LOAD_DATA_ = [1, 2,;</script>")


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://docs.google.com/forms/d/e/ABC/viewform?usp=sf_link",
         "https://docs.google.com/forms/d/e/ABC/viewform"),
        ("docs.google.com/forms/d/ABC/edit", "https://docs.google.com/forms/d/ABC/viewform"),
        ("https://docs.google.com/forms/d/e/ABC", "https://docs.google.com/forms/d/e/ABC/viewform"),
        ("https://forms.gle/xyz123", "https://forms.gle/xyz123"),
    ],
)
def test_normalize_url(url, expected):
    assert fp.normalize_form_url(url) == expected


@pytest.mark.parametrize("url", ["", "https://example.com/forms/x", "https://docs.google.com/document/d/1"])
def test_bad_urls(url):
    with pytest.raises(fp.FormParseError):
        fp.normalize_form_url(url)


def test_manual_questions():
    text = """1. What is the capital of France?
a) Berlin
b) Paris
c) Rome

2) Which are prime? [checkboxes]
- 2
- 4
- 5

3. Explain photosynthesis.

Q4. What did the speaker mention first? [listening] [short]
"""
    qs = fp.parse_manual_questions(text)
    assert [q.qtype for q in qs] == [fp.MULTIPLE_CHOICE, fp.CHECKBOXES, fp.PARAGRAPH, fp.SHORT_ANSWER]
    assert qs[0].title == "What is the capital of France?"
    assert qs[0].options == ["Berlin", "Paris", "Rome"]
    assert qs[1].options == ["2", "4", "5"]
    assert qs[3].listening and qs[3].title == "What did the speaker mention first?"


def test_manual_empty_raises():
    with pytest.raises(fp.FormParseError):
        fp.parse_manual_questions("   \n\n ")


@pytest.mark.parametrize(
    "title,expected",
    [
        ("이름이 무엇입니까?", True),
        ("학번", True),
        ("What is your name?", True),
        ("Email address", True),
        ("이 사람의 이름은 무엇입니까?", False),
        ("Which name did the speaker use?", False),
        ("1. Choose the person who speaks in a wrong way.", False),
    ],
)
def test_personal_questions(title, expected):
    assert fp.is_personal_question(title) is expected


def test_korean_listening_section():
    data = json.loads(json.dumps(SAMPLE_DATA))
    data[1][1] = [
        [1, "II. 듣기", None, 8, None],
        [2, "민수 씨는 어디에 갑니까?", None, 0, [[20, None, 1]]],
    ]
    q = fp.parse_form_html(sample_html(data)).questions[0]
    assert q.listening and not q.personal


def test_load_saved_page(tmp_path):
    page = tmp_path / "form.html"
    page.write_text(sample_html(), encoding="utf-8")
    assert fp.load_form_file(str(page)).title == "Astronomy Quiz"
    other = tmp_path / "other.html"
    other.write_text("<html>thanks for your response</html>", encoding="utf-8")
    with pytest.raises(fp.FormParseError, match="doesn't contain"):
        fp.load_form_file(str(other))
