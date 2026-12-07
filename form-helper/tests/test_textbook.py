import textbook as tb


def make_book(pages):
    return tb.Textbook(path="book.txt", pages=[tb.Page(str(i + 1), t) for i, t in enumerate(pages)])


def test_txt_with_form_feeds(tmp_path):
    p = tmp_path / "book.txt"
    p.write_text("Page one about cells.\fPage two about mitochondria.", encoding="utf-8")
    book = tb.load_textbook(str(p))
    assert [pg.label for pg in book.pages] == ["1", "2"]
    assert "--- Page 2 ---" in book.full_text


def test_docx(tmp_path):
    import docx

    d = docx.Document()
    d.add_heading("Cells", level=1)
    d.add_paragraph("Cells are the basic unit of life.")
    d.add_heading("Energy", level=1)
    d.add_paragraph("Mitochondria make ATP.")
    p = tmp_path / "book.docx"
    d.save(str(p))
    book = tb.load_textbook(str(p))
    assert [pg.label for pg in book.pages] == ["§ Cells", "§ Energy"]


def test_unsupported_and_missing(tmp_path):
    (tmp_path / "x.xyz").write_text("hi")
    for path in (str(tmp_path / "x.xyz"), str(tmp_path / "nope.pdf")):
        try:
            tb.load_textbook(path)
        except tb.TextbookError:
            pass
        else:
            raise AssertionError("expected TextbookError")


def test_small_book_sent_whole():
    ctx = tb.TextbookContext(make_book(["short text"]), max_tokens=1000)
    assert ctx.fits_whole
    assert ctx.relevant_chunks("anything") == []


def test_large_book_uses_bm25_chunks():
    filler = " ".join(["general filler words about nothing in particular"] * 200)
    pages = [filler, filler + " the mitochondria is the powerhouse of the cell producing ATP", filler]
    ctx = tb.TextbookContext(make_book(pages), max_tokens=500, top_k=2)
    assert not ctx.fits_whole and len(ctx.chunks) > 2
    best = ctx.relevant_chunks("What does the mitochondria produce?")
    assert 1 <= len(best) <= 2  # chunks with no matching words are left out
    assert any("powerhouse" in c.text for c in best)
    assert all(c.label.startswith("Pages 2") or c.label == "Page 2" for c in best if "powerhouse" in c.text)


def make_blank_pdf(path, pages=20):
    from pypdf import PdfWriter

    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=200, height=200)
    with open(path, "wb") as fh:
        w.write(fh)


def test_scanned_pdf_and_page_offset(tmp_path):
    from pypdf import PdfReader
    import io

    path = tmp_path / "scan.pdf"
    make_blank_pdf(path)
    book = tb.load_textbook(str(path))
    assert book.scanned and len(book.pages) == 20
    ctx = tb.TextbookContext(book, page_offset=10)
    assert not ctx.fits_whole and ctx.chunks == []
    assert ctx.page_indices_for(5) == [14]  # printed 5 -> PDF page 15
    assert ctx.attached_page_indices([5]) == [14, 15]
    assert ctx.page_indices_for(50) == []  # past the end
    assert len(PdfReader(io.BytesIO(ctx.pdf_for([14, 15]))).pages) == 2
    no_offset = tb.TextbookContext(book)
    assert no_offset.page_indices_for(5) == [4]


def test_find_page_refs():
    assert tb.find_page_refs("p.74") == [74]
    assert tb.find_page_refs("See pp. 74-75 and page 80") == [74, 75, 80]
    assert tb.find_page_refs("74쪽을 보십시오") == [74]
    assert tb.find_page_refs("Choose the person") == []
