"""Answer-flow tests with a fake Anthropic client (no API key or network needed)."""

import json
from types import SimpleNamespace

import pytest

import answerer
import form_parser as fp
import textbook as tb


class FakeMessages:
    def __init__(self, replies, stop_reason="end_turn"):
        self.replies = list(replies)
        self.stop_reason = stop_reason
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        reply = self.replies.pop(0) if self.replies else {}
        text = reply if isinstance(reply, str) else json.dumps(reply)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)],
            stop_reason=self.stop_reason,
            model=kwargs["model"],
        )


class FakeClient:
    """Mimics client.messages.create and client.beta.messages.create."""

    def __init__(self, replies, stop_reason="end_turn"):
        self.messages = FakeMessages(replies, stop_reason)
        self.beta = SimpleNamespace(messages=self.messages)


def mc_question(**kw):
    defaults = dict(id="1", title="Which planet is red?", qtype=fp.MULTIPLE_CHOICE,
                    options=["Venus", "Mars", "Jupiter"])
    defaults.update(kw)
    return fp.Question(**defaults)


def small_ctx():
    book = tb.Textbook("astro.txt", [tb.Page("12", "Mars is called the Red Planet because of iron oxide.")])
    return tb.TextbookContext(book, max_tokens=10_000)


def test_multiple_choice_answer_and_request_shape():
    client = FakeClient([{"answer": "Mars", "explanation": "Iron oxide.", "source": "Page 12: 'Red Planet'",
                          "confidence": "high"}])
    bot = answerer.Answerer(client, model="claude-sonnet-5-5", textbook=small_ctx())
    result = bot.answer(mc_question())

    assert result.error is None
    assert result.answer == "Mars"
    assert result.confidence == "high"
    assert result.source.startswith("Page 12")

    call = client.messages.calls[0]
    assert call["model"] == "claude-sonnet-5-5"
    assert call["fallbacks"] == "default" and answerer.FALLBACK_BETA in call["betas"]
    # Whole textbook goes in a cached system block.
    assert "iron oxide" in call["system"][1]["text"]
    assert call["system"][1]["cache_control"] == {"type": "ephemeral"}
    # Options are constrained by the JSON schema.
    schema = call["output_config"]["format"]["schema"]
    assert schema["properties"]["answer"]["enum"] == ["Venus", "Mars", "Jupiter"]
    user = call["messages"][0]["content"]
    assert "- Mars" in user and "choose exactly one" in user
    assert "<transcript>" not in user


def test_other_models_use_plain_endpoint():
    client = FakeClient([{"answer": "Mars", "explanation": "", "source": "", "confidence": "high"}])
    answerer.Answerer(client, model="claude-haiku-5-5").answer(mc_question())
    assert "fallbacks" not in client.messages.calls[0]


def test_loose_option_text_is_matched():
    client = FakeClient([{"answer": "b) mars", "explanation": "x", "source": "y", "confidence": "medium"}])
    result = answerer.Answerer(client).answer(mc_question())
    assert result.answer == "Mars"


def test_answer_not_in_options_is_flagged_low():
    client = FakeClient([{"answer": "Pluto", "explanation": "x", "source": "y", "confidence": "high"}])
    result = answerer.Answerer(client).answer(mc_question())
    assert result.answer == ""
    assert result.confidence == "low" and result.is_low_confidence
    assert any("didn't match" in n for n in result.notes)


def test_checkboxes_return_list():
    q = mc_question(qtype=fp.CHECKBOXES, title="Gas giants?", options=["Jupiter", "Saturn", "Earth"])
    client = FakeClient([{"answer": ["Saturn", "Jupiter", "Moon"], "explanation": "x", "source": "y",
                          "confidence": "medium"}])
    result = answerer.Answerer(client).answer(q)
    assert result.answer == ["Saturn", "Jupiter"]
    assert result.answer_text == "Saturn; Jupiter"
    schema = client.messages.calls[0]["output_config"]["format"]["schema"]
    assert schema["properties"]["answer"]["type"] == "array"


def test_listening_question_gets_transcript():
    q = fp.Question(id="9", title="What did the speaker say?", qtype=fp.PARAGRAPH, listening=True)
    client = FakeClient([{"answer": "Olympus Mons is the tallest volcano.", "explanation": "Said at 1:20.",
                          "source": "Transcript", "confidence": "high"}])
    result = answerer.Answerer(client).answer(q, transcript="Olympus Mons is the tallest volcano.")
    user = client.messages.calls[0]["messages"][0]["content"]
    assert "<transcript>" in user and "Olympus Mons" in user
    assert "2-5 sentences" in user
    assert result.answer.startswith("Olympus")


def test_chunked_textbook_sends_excerpts():
    filler = " ".join(["unrelated filler sentence text"] * 300)
    book = tb.Textbook("big.txt", [tb.Page("1", filler), tb.Page("2", filler + " Mars has two moons Phobos Deimos")])
    ctx = tb.TextbookContext(book, max_tokens=300, top_k=2)
    client = FakeClient([{"answer": "Mars", "explanation": "", "source": "", "confidence": "high"}])
    answerer.Answerer(client, textbook=ctx).answer(mc_question(title="Which planet has Phobos and Deimos?"))
    call = client.messages.calls[0]
    assert len(call["system"]) == 1  # no whole-book block
    assert "<excerpt" in call["messages"][0]["content"] and "Phobos" in call["messages"][0]["content"]


def test_refusal_and_bad_json_become_errors():
    refused = answerer.Answerer(FakeClient([{}], stop_reason="refusal")).answer(mc_question())
    assert refused.error and "declined" in refused.error
    garbled = answerer.Answerer(FakeClient(["not json at all"])).answer(mc_question())
    assert garbled.error and "JSON" in garbled.error


def test_api_exception_becomes_error():
    class Boom:
        def create(self, **kw):
            raise RuntimeError("network down")

    client = SimpleNamespace(messages=Boom(), beta=SimpleNamespace(messages=Boom()))
    result = answerer.Answerer(client).answer(mc_question())
    assert result.error and "network down" in result.error


def test_missing_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert answerer.resolve_api_key("") is None
    with pytest.raises(answerer.AnswerError, match="API key"):
        answerer.create_client(None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
    assert answerer.resolve_api_key("from-settings") == "from-env"


def test_exports():
    ok = answerer.Answer(question=mc_question(), answer="Mars", explanation="e", source="Page 12",
                         confidence="low")
    bad = answerer.Answer(question=mc_question(id="2", title="Q2"), error="Rate limited")
    md = answerer.export_markdown([ok, bad], "Quiz")
    assert "# Quiz" in md and "**Answer:** Mars" in md and "⚠️" in md and "**Error:** Rate limited" in md
    txt = answerer.export_text([ok, bad], "Quiz")
    assert "Answer: Mars" in txt and "LOW CONFIDENCE" in txt and "ERROR: Rate limited" in txt


def test_personal_question_not_sent():
    client = FakeClient([])
    q = fp.Question(id="n", title="이름이 무엇입니까?", qtype=fp.SHORT_ANSWER, personal=True)
    result = answerer.Answerer(client).answer(q)
    assert result.skipped and not result.is_low_confidence and result.error is None
    assert client.messages.calls == []
    assert "SKIPPED" in answerer.export_text([result])


def test_referenced_pdf_pages_are_attached(tmp_path):
    import base64
    from test_textbook import make_blank_pdf

    path = tmp_path / "scan.pdf"
    make_blank_pdf(path)
    ctx = tb.TextbookContext(tb.load_textbook(str(path)), page_offset=10)
    q = fp.Question(id="1", title="Choose the person who speaks in a wrong way.", qtype=fp.CHECKBOXES,
                    options=["1)", "2)", "3)", "4)"], section="I. 준비해 봅시다", section_description="p.5")
    client = FakeClient([{"answer": ["2)"], "explanation": "x", "source": "p.5", "confidence": "medium"}])
    result = answerer.Answerer(client, textbook=ctx).answer(q)
    assert result.answer == ["2)"]
    content = client.messages.calls[0]["messages"][0]["content"]
    doc, text = content
    assert doc["type"] == "document" and doc["source"]["media_type"] == "application/pdf"
    assert base64.b64decode(doc["source"]["data"]).startswith(b"%PDF")
    assert "file pages 15, 16" in text["text"] and "only labels" in text["text"]


def test_scanned_book_without_page_ref():
    from types import SimpleNamespace as NS

    ctx = NS(book=NS(is_pdf=True, scanned=True), fits_whole=False)
    q = fp.Question(id="1", title="What is 약속?", qtype=fp.SHORT_ANSWER)
    msg = answerer.build_user_message(q, ctx)
    assert "names no page" in msg
