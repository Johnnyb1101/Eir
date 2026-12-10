from io import BytesIO
from zipfile import ZipFile

import pytest
from pptx import Presentation
from pptx.util import Inches
from pypdf import PdfWriter
from pypdf.errors import PdfReadError

from src import source_pdf
from src.source_pdf import SourcePdfError, UploadedSource, read_source, reference_evidence


def test_uploaded_presentation_preserves_slide_order_tables_and_notes():
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    slide.shapes.title.text = "Scheduling"
    table = slide.shapes.add_table(2, 2, Inches(1), Inches(1), Inches(4), Inches(2)).table
    for cell, text in zip(table.iter_cells(), ["Day", "Start", "Monday", "Nine"], strict=True):
        cell.text = text
    slide.notes_slide.notes_text_frame.text = "The instructor opens the session."
    presentation.slides.add_slide(presentation.slide_layouts[6])
    data = BytesIO()
    presentation.save(data)
    doc = read_source(UploadedSource(r"C:\fakepath\Agenda.pptx", data.getvalue()))
    assert doc.filename == "Agenda.pptx"
    assert doc.page_count == 2
    assert doc.extractor == "pptx"
    page, blank = doc.pages
    assert "Day | Start\nMonday | Nine" in page.text
    assert "Speaker notes\nThe instructor opens the session." in page.text
    assert page.visual_candidates
    assert not blank.text
    assert [entry["id"] for entry in doc.outline_evidence()] == [page.id]
    entry, = reference_evidence(doc)
    assert entry["pages"] == "1"
    assert entry["section"] == "Slide 1 — Scheduling"
    assert entry["document_sha256"] == doc.sha256


def test_auto_chooses_parser_per_file_and_never_retries_encryption(monkeypatch):
    source = UploadedSource("Example.pdf", b"test")
    def broken(_):
        raise PdfReadError("bad stream")

    monkeypatch.setattr(source_pdf, "_extract_pypdf", broken)
    monkeypatch.setattr(source_pdf, "_extract_pdfium", lambda _: [(1, "Text", lambda: False)])
    assert read_source(source).extractor == "pdfium"

    writer = PdfWriter()
    writer.add_blank_page(width=80, height=80)
    writer.encrypt(user_password="", owner_password="owner", permissions_flag=0)
    data = BytesIO()
    writer.write(data)
    monkeypatch.undo()
    for engine in ("pypdf", "pdfium", "auto"):
        with pytest.raises(SourcePdfError, match="encrypted|restricts copying"):
            read_source(UploadedSource("Protected.pdf", data.getvalue()), extractor=engine)


def test_rejects_invalid_presentation_and_package_entries():
    with pytest.raises(SourcePdfError, match="could not read"):
        read_source(UploadedSource("bad.pptx", b"invalid"))
    data = BytesIO()
    with ZipFile(data, "w") as package:
        package.writestr("../outside", "text")
    with pytest.raises(SourcePdfError, match="unsupported package entry"):
        read_source(UploadedSource("unsafe.pptx", data.getvalue()))


@pytest.mark.parametrize("image_format", ["PNG", "JPEG"])
def test_slide_pictures_require_valid_embedded_rasters_and_limit_previews(image_format):
    from PIL import Image
    from src.source_pptx import presentation_image_candidates

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    slide.shapes.title.text = "Review"
    picture_data = BytesIO()
    Image.new("RGB", (8, 8), "red").save(picture_data, format=image_format)
    for i in range(3):
        shape = slide.shapes.add_picture(picture_data, Inches(i), Inches(1))
        shape.element.xpath("./p:nvPicPr/p:cNvPr")[0].set("descr", f"Source picture {i}")
    data = BytesIO()
    presentation.save(data)
    source = read_source(UploadedSource("Pictures.pptx", data.getvalue()))
    images = presentation_image_candidates(source, 1)
    assert len(images) == 2
    assert images[0][1:] == (picture_data.getvalue(), "Source picture 0")
    assert images[0][0] != images[1][0]

    damaged = BytesIO()
    with ZipFile(data) as original, ZipFile(damaged, "w") as changed:
        for name in original.namelist():
            changed.writestr(name, b"bad image" if name.startswith("ppt/media/") else original.read(name))
    source = read_source(UploadedSource("Pictures.pptx", damaged.getvalue()))
    assert not presentation_image_candidates(source, 1)


@pytest.mark.parametrize("engine", ["pypdf", "pdfium", "auto"])
def test_copy_authorized_pdf_opens_without_supplying_a_password(engine):
    from pypdf.constants import UserAccessPermissions
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 10 50 Td (Public copy) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.encrypt(user_password="", owner_password="owner", permissions_flag=UserAccessPermissions.EXTRACT)
    data = BytesIO()
    writer.write(data)
    source = read_source(UploadedSource("Readable.pdf", data.getvalue()), extractor=engine)
    assert source.pages[0].text == "Public copy"
