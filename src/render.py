from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from math import ceil
from pathlib import Path

from PIL import Image, ImageFont
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml import parse_xml
from pptx.oxml.ns import qn
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Inches, Pt

from src.pptx_reveal import add_reveal_timing

_FONT = "Arial"
_NAVY = "112D40"
_INK = "183548"
_TEAL = "087873"
_MINT = "68DBCF"
_PAPER = "DCECED"
_WHITE = "FFFFFF"
_PALE = "F2F9F7"
_PALE_BLUE = "EEF4FA"
_LINE = "ACC5C8"
_MUTED = "4C6470"
_LEFT = 0.76
_RIGHT = 12.57
_IMAGE_LEFT = 8.01
_AUTOMATIC_FIGURE_MIN_TEXT_SIZE = 17
_CONTINUATION = "Eir teaching continuation"


@dataclass(frozen=True)
class ImagePlacement:
    slide_number: int
    path: Path | bytes
    alt_text: str
    credit: str
    source_url: str | None
    key: tuple[tuple[str, str], ...] = ()
    automatic: bool = False


def _citation_text(c, *, enriched, include_location):
    label = "Supplemental source" if c.kind == "supplemental" else (
        "Primary source" if c.has_slide_locator else "Primary CPG"
    )
    text = f"{label}: {c.source}" if enriched else c.source
    if include_location:
        text += f", {c.section}"
        if c.pages and not c.has_slide_locator:
            text += f", pp. {c.pages}"
    return text


def _add_citation(paragraph, citation, *, enriched, include_location=True):
    paragraph.text = _citation_text(citation, enriched=enriched, include_location=include_location)
    if citation.url:
        link = paragraph.add_run()
        link.text = " — Source link"
        link.hyperlink.address = citation.url


def _place(shape, x, y, width, height):
    shape.left = Inches(x)
    shape.top = Inches(y)
    shape.width = Inches(width)
    shape.height = Inches(height)


def _style_links(prs):
    part = prs.slide_masters[0].part.part_related_by(RT.THEME)
    theme = parse_xml(part.blob)
    for role, color in (("a:hlink", _TEAL), ("a:folHlink", _MUTED)):
        path = "/".join(qn(tag) for tag in ("a:themeElements", "a:clrScheme", role, "a:srgbClr"))
        theme.find(path).set("val", color)
    part._blob = theme.xml.encode("utf-8")


def _rect(slide, x, y, width, height, fill):
    rect = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x), Inches(y),
                                  Inches(width), Inches(height))
    rect.fill.solid()
    rect.fill.fore_color.rgb = RGBColor.from_string(fill)
    rect.line.fill.background()
    rect.shadow.inherit = False
    return rect


def _setup_frame(frame, anchor=MSO_ANCHOR.TOP):
    frame.margin_top = 0
    frame.margin_bottom = 0
    frame.margin_left = 0
    frame.margin_right = 0
    frame.word_wrap = True
    frame.auto_size = MSO_AUTO_SIZE.NONE
    frame.vertical_anchor = anchor


def _format_paragraph(paragraph, size, color, *, bold=False, gap=0, marker=None,
                      align=PP_ALIGN.LEFT):
    paragraph.alignment = align
    paragraph.space_before = Pt(0)
    paragraph.space_after = Pt(gap)
    paragraph.line_spacing = Pt(size + 6)
    props = paragraph._p.get_or_add_pPr()
    props.set("marL", str(Pt(20 if marker else 0)))
    props.set("indent", str(Pt(-20 if marker else 0)))
    if marker:
        bullet_color = OxmlElement("a:buClr")
        rgb = OxmlElement("a:srgbClr")
        rgb.set("val", marker)
        bullet_color.append(rgb)
        props.insert_element_before(bullet_color, "a:tabLst", "a:defRPr", "a:extLst")
        bullet = OxmlElement("a:buChar")
        bullet.set("char", "•")
    else:
        bullet = OxmlElement("a:buNone")
    props.insert_element_before(bullet, "a:tabLst", "a:defRPr", "a:extLst")
    for run in paragraph.runs:
        run.font.name = _FONT
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.color.rgb = RGBColor.from_string(color)


@lru_cache(maxsize=2)
def _measurement_font(bold):
    arial = "arialbd.ttf" if bold else "arial.ttf"
    fallback = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    for filename in (arial, fallback):
        try:
            return ImageFont.truetype(filename, 120)
        except OSError:
            continue
    return ImageFont.load_default(size=120)


def _line_count(value, limit, font):
    total = 0
    for line in value.replace("\v", "\n").split("\n"):
        total += 1
        width = 0
        for word in line.split():
            width_with_space = width + font.getlength(f" {word}")
            if width and width_with_space <= limit:
                width = width_with_space
                continue
            total += bool(width)
            word_width = font.getlength(word)
            extra_lines = max(0, ceil(word_width / limit) - 1)
            total += extra_lines
            width = word_width - extra_lines * limit
    return total


def _fit(frame, width, height, max_size, gap, *, bold=False, bullet=False):
    font = _measurement_font(bold)
    width_points = width * 72 - (20 if bullet else 0)
    for size in range(max_size, 11, -1):
        limit = width_points * 0.97 * 120 / size
        lines = [_line_count(p.text, limit, font) for p in frame.paragraphs]
        if sum(lines) * (size + 6) + (len(lines) - 1) * gap <= height * 72:
            return size, lines
    frame.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE
    return 12, None


def _style_frame(frame, width, height, size, color, *, gap=0, bold=False, marker=None, minimum_size=0):
    fitted_size, _ = _fit(frame, width, height, size, gap, bold=bold, bullet=bool(marker))
    if fitted_size < minimum_size and gap > 16:
        compact_size, _ = _fit(frame, width, height, size, 16, bold=bold, bullet=bool(marker))
        if compact_size >= minimum_size:
            fitted_size, gap = compact_size, 16
            frame.auto_size = MSO_AUTO_SIZE.NONE
    for paragraph in frame.paragraphs:
        _format_paragraph(paragraph, fitted_size, color, bold=bold, gap=gap, marker=marker)
    return fitted_size


def _textbox(slide, value, x, y, width, height, size, color, *, align=PP_ALIGN.LEFT):
    shape = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(width), Inches(height))
    frame = shape.text_frame
    frame.text = value
    _setup_frame(frame)
    for paragraph in frame.paragraphs:
        _format_paragraph(paragraph, size, color, align=align)
    return shape


def _header(slide, title, *, opening):
    slide.background.fill.solid()
    slide.background.fill.fore_color.rgb = RGBColor.from_string(_PAPER)
    shape = slide.shapes.title
    band = _rect(slide, 0, 0, 40 / 3, 1.81, _NAVY)
    band.name = "Eir title band"
    shape._element.addprevious(band._element)
    _rect(slide, _LEFT, 0.21, 0.58, 0.055, _MINT)
    width = _RIGHT - _LEFT
    _place(shape, _LEFT, 0.37, width, 1.31)
    shape.text = title
    _setup_frame(shape.text_frame, MSO_ANCHOR.MIDDLE)
    _style_frame(shape.text_frame, width, 1.31, 42 if opening else 37, _WHITE, bold=True)


def _footer(slide, number=None):
    _rect(slide, _LEFT, 6.89, _RIGHT - _LEFT, 0.012, _LINE)
    _textbox(slide, "Draft · See matching review packet", _LEFT, 7.05, 9.55, 0.32, 12, _MUTED)
    if number is not None:
        _textbox(slide, str(number), 11.8, 7.05, _RIGHT - 11.8, 0.32, 12, _MUTED,
                 align=PP_ALIGN.RIGHT)


def _set_bullets(frame, bullets):
    # Match the original PowerPoint string encoding, including embedded line breaks.
    if bullets:
        frame.text = bullets[0]
        for bullet in bullets[1:]:
            frame.add_paragraph().text = bullet


def _teaching_body(slide, bullets, right, *, automatic_figure=False):
    shape = slide.placeholders[1]
    if len(bullets) == 1:
        card = _rect(slide, _LEFT, 2.27, right - _LEFT, 3.36, _PALE)
        rule = _rect(slide, _LEFT, 2.27, 0.055, 3.36, _TEAL)
        shape._element.addprevious(card._element)
        shape._element.addprevious(rule._element)
        x, y, height = 1.12, 2.59, 2.72
        width = right - x - 0.32
        size, marker = 31, None
    else:
        x, y, height = _LEFT, 2.19, 4.05
        width = right - x
        size, marker = 27, _TEAL
    _place(shape, x, y, width, height)
    frame = shape.text_frame
    _set_bullets(frame, bullets)
    _setup_frame(frame, MSO_ANCHOR.MIDDLE)
    gap = min(26, 120 / len(frame.paragraphs))
    minimum_size = _AUTOMATIC_FIGURE_MIN_TEXT_SIZE if automatic_figure else 0
    return _style_frame(frame, width, height, size, _INK, gap=gap, marker=marker,
                        minimum_size=minimum_size)


def _comparison(slide, bullets, right):
    gap = 0.26
    width = (right - _LEFT - gap) / 2
    text_width = width - 0.7
    left = _LEFT
    second = slide.shapes.add_textbox(0, 0, 0, 0)
    second.name = _CONTINUATION
    for shape, text, fill in zip((slide.placeholders[1], second), bullets, (_PALE, _PALE_BLUE),
                                 strict=True):
        card = _rect(slide, left, 2.29, width, 3.42, fill)
        rule = _rect(slide, left, 2.29, width, 0.045, _TEAL)
        # Keep the decorations behind both editable content shapes.
        shape._element.addprevious(card._element)
        shape._element.addprevious(rule._element)
        _place(shape, left + 0.35, 2.65, text_width, 2.7)
        frame = shape.text_frame
        _setup_frame(frame, MSO_ANCHOR.MIDDLE)
        if shape.is_placeholder:
            frame.text = text
        else:
            frame.paragraphs[0].text = text
        _style_frame(frame, text_width, 2.7, 26, _INK)
        left += width + gap


def _readback(slide, bullets, right):
    shape = slide.placeholders[1]
    frame = shape.text_frame
    _set_bullets(frame, bullets)
    _setup_frame(frame)
    padding, gap = 0.15, 0.13
    width = right - _LEFT - 0.68
    paragraph_gap = (2 * padding + gap) * 72
    size, lines = _fit(frame, width, 4.32 - 2 * padding, 25, paragraph_gap)
    if lines is None:
        frame.clear()
        _teaching_body(slide, bullets, right)
        return
    top = row_y = 2.22
    for paragraph, line_count in zip(frame.paragraphs, lines, strict=True):
        height = line_count * (size + 6) / 72 + 2 * padding
        card = _rect(slide, _LEFT, row_y, right - _LEFT, height, _PALE)
        rule = _rect(slide, _LEFT, row_y, 0.055, height, _TEAL)
        shape._element.addprevious(card._element)
        shape._element.addprevious(rule._element)
        _format_paragraph(paragraph, size, _INK, gap=paragraph_gap)
        row_y += height + gap
    _place(shape, _LEFT + 0.34, top + padding, width, row_y - top - padding)


def _reveal_rows(slide, prompts, answers, right):
    pairs = list(zip(prompts, answers, strict=True))
    width = right - _LEFT - 0.65
    available = 4.64
    padding, gap, text_gap = 0.11, 0.12, 0.04
    for size in range(26, 15, -1):
        # Leave room for PowerPoint's line wrapping on different font installations.
        question_limit = width * 72 * 0.95 * 120 / size
        answer_limit = width * 72 * 0.95 * 120 / (size - 1)
        heights = [
            (_line_count(q, question_limit, _measurement_font(True)) * (size + 6) / 72,
             _line_count(a, answer_limit, _measurement_font(False)) * (size + 5) / 72)
            for q, a in pairs
        ]
        total = sum(qh + ah + 2 * padding + text_gap for qh, ah in heights)
        total += (len(pairs) - 1) * gap
        if total <= available:
            break
    else:
        raise ValueError("Reveal questions and answers exceed the available slide space")

    y = 2.00 + (available - total) / 2
    x = _LEFT + 0.33
    answer_ids = []
    for index, ((prompt, answer), (qh, ah)) in enumerate(zip(pairs, heights, strict=True), start=1):
        question = slide.placeholders[1] if index == 1 else slide.shapes.add_textbox(0, 0, 0, 0)
        height = qh + ah + 2 * padding + text_gap
        card = _rect(slide, _LEFT, y, right - _LEFT, height, _PALE)
        rule = _rect(slide, _LEFT, y, 0.055, height, _TEAL)
        question._element.addprevious(card._element)
        question._element.addprevious(rule._element)
        question.name = f"Eir reveal question {index}"
        _place(question, x, y + padding, width, qh)
        question.text = prompt
        _setup_frame(question.text_frame)
        for paragraph in question.text_frame.paragraphs:
            _format_paragraph(paragraph, size, _TEAL, bold=True)
        answer_shape = _textbox(slide, answer, x, y + padding + qh + text_gap,
                                width, ah, size - 1, _INK)
        answer_shape.name = f"Eir reveal answer {index}"
        answer_ids.append(answer_shape.shape_id)
        y += height + gap
    add_reveal_timing(slide, answer_ids)


def _caption_height(text, width, size):
    lines = _line_count(text, width * 72 * 0.95 * 120 / size, _measurement_font(False))
    return lines * (size + 6) / 72 + 0.06


def _add_image(slide, placement, index, count):
    row_height = 4.6 / count
    y = 2.1 + index * row_height
    width = _RIGHT - _IMAGE_LEFT
    credit_height = _caption_height(placement.credit, width, 11)
    height = row_height - credit_height - 0.22
    if height < 1:
        raise ValueError(f"Slide {placement.slide_number} has too many figures or too much credit text to fit.")
    x = _IMAGE_LEFT
    if placement.key:
        key_width = 2.92
        x -= key_width + 0.12
        key_text = "\n".join(f"{number}. {label}" for number, label in placement.key)
        if _caption_height(key_text, key_width, 12) > height:
            raise ValueError(f"The complete figure key on slide {placement.slide_number} does not fit. "
                             "Divide these figures or labels across slides.")
        key = _textbox(slide, key_text, x, y, key_width, height, 12, _INK)
        key.name = f"Eir figure key {index + 1}"
        x += key_width + 0.12
    payload = BytesIO(placement.path) if isinstance(placement.path, bytes) else str(placement.path)
    with Image.open(payload) as image:
        scale = min(width / image.width, height / image.height)
        image_width, image_height = image.width * scale, image.height * scale
    _rect(slide, x, y, width, height, _PALE_BLUE)
    picture = slide.shapes.add_picture(
        payload, Inches(x + (width - image_width) / 2),
        Inches(y + (height - image_height) / 2), Inches(image_width), Inches(image_height)
    )
    picture.name = "Eir credited image"
    picture._element.nvPicPr.cNvPr.set("descr", placement.alt_text)
    credit = _textbox(slide, placement.credit, _IMAGE_LEFT, y + height + 0.07, width, credit_height, 11,
                      _TEAL)
    if placement.source_url:
        for paragraph in credit.text_frame.paragraphs:
            for run in paragraph.runs:
                run.hyperlink.address = placement.source_url
                run.font.underline = True


def automatic_figure_fits(slide, placement):
    """Check automatic placements with the same body and caption sizing used on export."""
    preview = Presentation()
    body = preview.slides.add_slide(preview.slide_layouts[1])
    size = _teaching_body(body, slide.bullets, _IMAGE_LEFT - 0.36, automatic_figure=True)
    if size < _AUTOMATIC_FIGURE_MIN_TEXT_SIZE:
        return False
    width = _RIGHT - _IMAGE_LEFT
    height = 4.6 - _caption_height(placement.credit, width, 11) - 0.22
    with Image.open(BytesIO(placement.path)) as image:
        return min(height, width * image.height / image.width) >= 1.45


def _add_references(prs, refs, *, enriched):
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    _header(slide, "References", opening=False)
    shape = slide.placeholders[1]
    card = _rect(slide, _LEFT, 2.13, _RIGHT - _LEFT, 4.44, _WHITE)
    shape._element.addprevious(card._element)
    width, height = _RIGHT - _LEFT - 0.66, 3.9
    _place(shape, _LEFT + 0.33, 2.4, width, height)
    frame = shape.text_frame
    _setup_frame(frame)
    for index, citation in enumerate(refs):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        _add_citation(paragraph, citation, enriched=enriched, include_location=False)
    _style_frame(frame, width, height, 18, _INK, gap=min(12, 65 / len(refs)))
    for paragraph in frame.paragraphs:
        for run in paragraph.runs:
            if run.hyperlink.address:
                run.font.color.rgb = RGBColor.from_string(_TEAL)
                run.font.underline = True
    _footer(slide)


def render_deck(deck, path, *, layouts=None, image: ImagePlacement | None = None, images=()):
    """Render editable PowerPoint slides with optional one-based teaching layouts and image."""
    prs = Presentation()
    prs.slide_width = Inches(40 / 3)
    prs.slide_height = Inches(7.5)
    _style_links(prs)
    layouts = layouts or {}
    if any(type(number) is not int or not 1 <= number <= len(deck.slides) for number in layouts):
        raise ValueError("Layout numbers must identify one-based teaching slides")
    by_slide = {}
    figures = list(images)
    if image is not None:
        figures.append(image)
    for figure in figures:
        if type(figure.slide_number) is not int or not 1 <= figure.slide_number <= len(deck.slides):
            raise ValueError("The image must be placed on a teaching slide")
        by_slide.setdefault(figure.slide_number, []).append(figure)
    enriched = any(c.kind == "supplemental" for slide in deck.slides for c in slide.sources)
    refs = {}
    for number, s in enumerate(deck.slides, start=1):
        if not s.bullets:
            raise ValueError(f"Teaching slide {number} must have visible content")
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        opening = number == 1
        figures = by_slide.get(number, ())
        has_keys = any(figure.key for figure in figures)
        right = _IMAGE_LEFT - 0.36 if figures else _RIGHT
        if has_keys:
            right -= 3.04
        _header(slide, s.title, opening=opening)
        layout = layouts.get(number)
        if s.reveal_prompts:
            if layout not in (None, "readback"):
                raise ValueError(f"Reveal questions are incompatible with layout {layout!r}")
            if layout == "readback" and len(s.bullets) != 3:
                raise ValueError("The readback layout requires three teaching bullets")
            _reveal_rows(slide, s.reveal_prompts, s.bullets, right)
        elif layout == "comparison":
            if len(s.bullets) != 2:
                raise ValueError("The comparison layout requires two teaching bullets")
            _comparison(slide, s.bullets, right)
        elif layout == "readback":
            if len(s.bullets) != 3:
                raise ValueError("The readback layout requires three teaching bullets")
            _readback(slide, s.bullets, right)
        elif layout is None:
            automatic_figure = len(figures) == 1 and figures[0].automatic and not has_keys
            _teaching_body(slide, s.bullets, right, automatic_figure=automatic_figure)
        else:
            raise ValueError(f"Unsupported teaching layout {layout!r}")
        for index, figure in enumerate(figures):
            _add_image(slide, figure, index, len(figures))
        _footer(slide, number)

        notes = slide.notes_slide.notes_text_frame
        notes.text = s.speaker_notes
        notes.add_paragraph().text = ""
        for citation in s.sources:
            _add_citation(notes.add_paragraph(), citation, enriched=enriched)
            refs.setdefault((citation.kind, citation.source, citation.url), citation)

    if refs:
        _add_references(prs, refs.values(), enriched=enriched)
    prs.save(path)
