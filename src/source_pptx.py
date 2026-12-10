"""Extract local slide text in presentation order without opening links or embedded objects."""

from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile

from lxml.etree import XMLSyntaxError
from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.exc import PackageNotFoundError
from pptx.oxml.ns import qn
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.shapes.graphfrm import GraphicFrame

from src.ingest import doc_id, doc_title
from src.source_pdf import SelectedPdf, SourcePage, SourcePdfError


def _check_archive(data):
    with ZipFile(BytesIO(data)) as archive:
        members = archive.infolist()
        if len(members) > 10000 or sum(member.file_size for member in members) > 256 * 1024 * 1024:
            raise SourcePdfError("The PowerPoint package exceeds the extraction limit.")
        names = set()
        for member in members:
            name = member.filename
            if (name in names or name.startswith("/") or "\\" in name or ".." in PurePosixPath(name).parts
                    or member.flag_bits & 1 or member.compress_type not in (ZIP_STORED, ZIP_DEFLATED)):
                raise SourcePdfError("The PowerPoint contains an unsupported package entry.")
            names.add(name)
        if "ppt/presentation.xml" not in names:
            raise SourcePdfError("Choose a valid PowerPoint (.pptx) presentation.")


def _shapes(shapes):
    for shape in shapes:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _shapes(shape.shapes)
        else:
            yield shape


def _slide_content(slide):
    lines = []
    visuals = []
    for shape in _shapes(slide.shapes):
        if shape.has_table:
            for row in shape.table.rows:
                lines.append(" | ".join(cell.text.strip() for cell in row.cells))
            visuals.append(shape.name)
        elif shape.has_text_frame and shape.text.strip():
            lines.append(shape.text.strip())
        elif isinstance(shape, GraphicFrame) or shape.shape_type in {
            MSO_SHAPE_TYPE.PICTURE, MSO_SHAPE_TYPE.DIAGRAM, MSO_SHAPE_TYPE.IGX_GRAPHIC,
            MSO_SHAPE_TYPE.LINE, MSO_SHAPE_TYPE.FREEFORM,
        }:
            visuals.append(shape.name)
    if slide.has_notes_slide:
        notes = slide.notes_slide.notes_text_frame
        if notes is not None and notes.text.strip():
            lines.append("Speaker notes\n" + notes.text.strip())
    return "\n".join(lines), tuple(visuals)


def read_presentation(path, data):
    try:
        _check_archive(data)
        presentation = Presentation(BytesIO(data))
        pages = []
        warnings = []
        for number, slide in enumerate(presentation.slides, 1):
            title = slide.shapes.title
            section = f"Slide {number}"
            if title is not None and title.text.strip():
                section += " — " + title.text.strip()
            text, visuals = _slide_content(slide)
            if visuals:
                warnings.append(f"Slide {number} has visual content to review in the original presentation.")
            if not text:
                warnings.append(f"Slide {number} has no extractable text. Review the original slide.")
            pages.append(SourcePage(f"{doc_id(path)}-slide-s{number}", number, section, text, text, visuals))
    except SourcePdfError:
        raise
    except (BadZipFile, KeyError, IndexError, XMLSyntaxError, PackageNotFoundError, ValueError, RecursionError) as error:
        raise SourcePdfError("Eir could not read the PowerPoint. Choose a valid .pptx file.") from error
    if not any(page.text for page in pages):
        raise SourcePdfError("The selected PowerPoint has no extractable text. Review the original slides.")
    return SelectedPdf(path.name, doc_title(path), sha256(data).hexdigest(), tuple(pages),
                       tuple(warnings), "pptx", len(pages), data)


def presentation_image_candidates(source, slide_number):
    """Return up to two decodable embedded PNG/JPEG pictures from a pinned source slide."""
    if (source.extractor != "pptx" or type(slide_number) is not int
            or not 1 <= slide_number <= source.page_count):
        raise SourcePdfError("Choose a slide in the selected PowerPoint.")
    presentation = Presentation(BytesIO(source.pdf_bytes))
    slide = presentation.slides[slide_number - 1]
    candidates = []
    for shape in _shapes(slide.shapes):
        if shape.element.tag != qn("p:pic"):
            continue
        if any((shape.crop_left, shape.crop_top, shape.crop_right, shape.crop_bottom)):
            continue
        blips = shape.element.xpath("./p:blipFill/a:blip")
        rel_id = blips[0].get(qn("r:embed")) if blips else None
        rel = slide.part.rels.get(rel_id)
        if rel is None or rel.is_external or rel.reltype != RT.IMAGE:
            continue
        data = rel.target_part.blob
        if len(data) > 4 * 1024 * 1024:
            continue
        try:
            with Image.open(BytesIO(data), formats=["PNG", "JPEG"]) as image:
                if image.width * image.height > 16_000_000 or getattr(image, "n_frames", 1) > 1:
                    continue
                image.verify()
            with Image.open(BytesIO(data), formats=["PNG", "JPEG"]) as image:
                image.load()
        except (OSError, SyntaxError, Image.DecompressionBombError):
            continue
        properties = shape.element.xpath("./p:nvPicPr/p:cNvPr")
        alt = properties[0].get("descr", "") if properties else ""
        candidates.append((shape.name, data, alt))
        if len(candidates) == 2:
            break
    return tuple(candidates)
