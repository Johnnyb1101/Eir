"""Find reusable Commons originals and verify them against their file records."""

import hashlib
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from io import BytesIO
import json
import re
from time import monotonic
import unicodedata
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

from PIL import Image

from src.visual_catalog import VerifiedImage


_COMMONS_HOST = "commons.wikimedia.org"
_UPLOAD_HOST = "upload.wikimedia.org"
_USER_AGENT = "EirVisualDiscovery/1.0 (https://github.com/Johnnyb1101/Eir)"
_MAX_RESULTS = 6
_MAX_DOWNLOADS = 4
_MAX_IMAGES = 2
_MAX_METADATA_BYTES = 384 * 1024
_MAX_IMAGE_BYTES = 4 * 1024 * 1024
_MAX_IMAGE_PIXELS = 16_000_000
_SOCKET_TIMEOUT = 4.0
_SEARCH_SECONDS = 12.0
_FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG"}
_ORIGINAL_TRACKING = (
    ("utm_campaign", "imageinfo"), ("utm_content", "original"), ("utm_source", "commons.wikimedia.org"),
)
_LICENSE_PATHS = {
    "CC BY 4.0": "/licenses/by/4.0/",
    "CC BY-SA 4.0": "/licenses/by-sa/4.0/",
    "CC0 1.0": "/publicdomain/zero/1.0/",
}
_METADATA_FIELDS = (
    "Artist", "Attribution", "AttributionRequired", "Categories", "Copyrighted", "Credit",
    "DeletionReason", "ImageDescription", "LicenseShortName", "LicenseUrl", "NonFree",
    "ObjectName", "Permission", "Restrictions",
)
_RIGHTS_FLAGS = re.compile(
    r"copyright violations?|deletion requests?|disputed copyright|missing legal information|"
    r"missing (?:permission|license|source)|no (?:permission|license|source)|"
    r"(?:needing|requiring) (?:permission|license review)|license review (?:needed|failed)|"
    r"(?:personality|privacy) rights|trademarks?",
    re.IGNORECASE,
)


class VisualSearchError(ValueError):
    """Commons search or download failed. Callers may continue without an image."""


class _MetadataText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "div", "li", "p", "td"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in {"div", "li", "p", "td"}:
            self.parts.append(" ")


def _plain_text(value):
    if not isinstance(value, str):
        return ""
    parser = _MetadataText()
    try:
        parser.feed(value)
        parser.close()
    except AssertionError:
        return ""
    clean = "".join(
        " " if character.isspace() else character
        for character in "".join(parser.parts)
        if not unicodedata.category(character).startswith("C") or character.isspace()
    )
    return " ".join(clean.split())


def _value(metadata, field):
    entry = metadata.get(field)
    return entry.get("value") if isinstance(entry, dict) else None


def _license(metadata):
    for field in ("LicenseShortName", "LicenseUrl"):
        entry = metadata.get(field)
        if not isinstance(entry, dict) or entry.get("source") != "commons-desc-page":
            return None
    label = _plain_text(_value(metadata, "LicenseShortName")).upper()
    if label == "CC0":
        label = "CC0 1.0"
    path = _LICENSE_PATHS.get(label)
    raw_url = _value(metadata, "LicenseUrl")
    if not path or not isinstance(raw_url, str):
        return None
    if raw_url.strip().rstrip("/") not in {
        f"{scheme}//creativecommons.org{path.rstrip('/')}" for scheme in ("https:", "http:", "")
    }:
        return None
    attribution_required = _value(metadata, "AttributionRequired")
    copyrighted = _value(metadata, "Copyrighted")
    attribution_license = label != "CC0 1.0"
    flag = "true" if attribution_license else "false"
    for value in (attribution_required, copyrighted):
        if value is not None and str(value).casefold() != flag:
            return None
    if attribution_license and not attribution_required:
        return None
    return f"https://creativecommons.org{path}", label


def _get(host, path, mime, limit, deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise VisualSearchError("Wikimedia Commons search ran out of time.")
    connection = HTTPSConnection(host, timeout=min(_SOCKET_TIMEOUT, remaining))
    try:
        connection.request("GET", path, headers={
            "User-Agent": _USER_AGENT,
            "Accept": mime,
            "Accept-Encoding": "identity",
        })
        with connection.getresponse() as response:
            if response.status != 200:
                raise VisualSearchError(f"Wikimedia Commons returned HTTP {response.status}.")
            if (response.headers.get_content_type() != mime
                    or response.headers.get("Content-Encoding", "identity").casefold() != "identity"):
                raise VisualSearchError("Wikimedia Commons returned an unexpected content type or encoding.")
            if response.length is not None and response.length > limit:
                raise VisualSearchError("Wikimedia Commons response exceeded the size limit.")
            data = bytearray()
            while len(data) <= limit:
                if monotonic() >= deadline:
                    raise VisualSearchError("Wikimedia Commons search ran out of time.")
                chunk = response.read1(min(64 * 1024, limit + 1 - len(data)))
                if not chunk:
                    return bytes(data)
                data.extend(chunk)
            raise VisualSearchError("Wikimedia Commons response exceeded the size limit.")
    except (OSError, HTTPException) as error:
        raise VisualSearchError("Wikimedia Commons could not be reached.") from error
    finally:
        connection.close()


def _response_pages(query, deadline):
    params = {
        "action": "query", "format": "json", "formatversion": 2,
        "generator": "search", "gsrnamespace": 6, "gsrlimit": _MAX_RESULTS,
        "gsrsearch": f"{query} filetype:bitmap", "prop": "imageinfo",
        "iiprop": "url|mime|size|sha1|badfile|extmetadata",
        "iiextmetadatafilter": "|".join(_METADATA_FIELDS), "maxlag": 5,
    }
    data = _get(_COMMONS_HOST, "/w/api.php?" + urlencode(params), "application/json",
                _MAX_METADATA_BYTES, deadline)
    try:
        result = json.loads(data)
    except (ValueError, RecursionError) as error:
        raise VisualSearchError("Wikimedia Commons returned unreadable search data.") from error
    if not isinstance(result, dict) or "error" in result or "errors" in result:
        raise VisualSearchError("Wikimedia Commons could not complete the search.")
    query_result = result.get("query", {})
    pages = query_result.get("pages", []) if isinstance(query_result, dict) else None
    if not isinstance(pages, list):
        raise VisualSearchError("Wikimedia Commons returned invalid search results.")
    candidates = [page for page in pages[:_MAX_RESULTS] if isinstance(page, dict)]
    return sorted(candidates, key=lambda page: page["index"] if type(page.get("index")) is int else _MAX_RESULTS)


def _file_path(raw_url, host):
    if not isinstance(raw_url, str) or len(raw_url) > 2048 or any(c.isspace() for c in raw_url):
        return ""
    try:
        url = urlsplit(raw_url)
        path = unquote(url.path, errors="strict")
        if url.query and (host != _UPLOAD_HOST or tuple(sorted(parse_qsl(
                url.query, strict_parsing=True, max_num_fields=3))) != _ORIGINAL_TRACKING):
            return ""
    except ValueError:
        return ""
    if (url.scheme != "https" or url.netloc != host or url.fragment
            or "\\" in path or any(unicodedata.category(c).startswith("C") for c in path)):
        return ""
    return path


def _candidate_details(page):
    title = page.get("title")
    images = page.get("imageinfo")
    if (page.get("ns") != 6 or not isinstance(title, str) or not title.startswith("File:")
            or not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], dict)):
        return None
    info = images[0]
    filename = title.removeprefix("File:").replace(" ", "_")
    source_path = _file_path(info.get("descriptionurl"), _COMMONS_HOST)
    media_path = _file_path(info.get("url"), _UPLOAD_HOST)
    match = re.fullmatch(r"/wikipedia/commons/([a-f0-9])/\1[a-f0-9]/([^/]+)", media_path)
    if (not match or match[2] != filename or source_path != f"/wiki/File:{filename}"
            or filename in {".", ".."} or info.get("badfile") or "filehidden" in info):
        return None

    mime, size, width, height, expected_sha1 = (info.get(key) for key in ("mime", "size", "width", "height", "sha1"))
    if (not isinstance(mime, str) or mime not in _FORMATS
            or any(type(value) is not int or value <= 0 for value in (size, width, height))
            or size > _MAX_IMAGE_BYTES or width * height > _MAX_IMAGE_PIXELS
            or not isinstance(expected_sha1, str) or not re.fullmatch(r"[0-9a-f]{40}", expected_sha1)):
        return None

    metadata = info.get("extmetadata")
    if not isinstance(metadata, dict) or any(_value(metadata, key) for key in ("Restrictions", "DeletionReason")):
        return None
    nonfree = _value(metadata, "NonFree")
    if nonfree is not None and str(nonfree).casefold() != "false":
        return None
    categories = _value(metadata, "Categories")
    if not isinstance(categories, str) or _RIGHTS_FLAGS.search(categories.replace("_", " ")):
        return None
    if _plain_text(_value(metadata, "Permission")):
        # Permission templates can add terms that cannot be represented by the credit line.
        return None
    license_details = _license(metadata)
    if license_details is None:
        return None
    license_url, license_label = license_details

    custom_credit = _plain_text(_value(metadata, "Attribution"))
    artist = _plain_text(_value(metadata, "Artist"))
    source_credit = _plain_text(_value(metadata, "Credit"))
    if not custom_credit and (not artist or artist.casefold() in {"unknown", "unknown author", "anonymous"}):
        if license_label != "CC0 1.0":
            return None
        artist = ""
    credit = custom_credit or " / ".join(dict.fromkeys(
        value for value in (artist, source_credit) if value and value.casefold() != "own work"
    ))
    attribution = f"{credit} / Wikimedia Commons" if credit else "Wikimedia Commons"
    credit = f"{attribution} | {license_label} | Unmodified original"
    label = _plain_text(_value(metadata, "ObjectName")) or filename.rsplit(".", 1)[0].replace("_", " ")
    if not label or len(label) > 180 or len(credit) > 220:
        return None

    return (quote(media_path, safe="/"), mime, size, (width, height), expected_sha1, {
        "title": label,
        "description": _plain_text(_value(metadata, "ImageDescription"))[:500],
        "credit": credit,
        "source_url": f"https://{_COMMONS_HOST}{quote(source_path, safe='/:')}",
        "license_url": license_url,
        "changes": "Unmodified original",
    })


def _image_matches(data, mime, dimensions):
    image_format = _FORMATS[mime]
    try:
        with Image.open(BytesIO(data), formats=[image_format]) as image:
            if image.size != dimensions or getattr(image, "n_frames", 1) != 1:
                return False
            image.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False
    return True


def search_images(query: str) -> tuple[VerifiedImage, ...]:
    """Return up to two intact original images, or raise VisualSearchError if service requests fail."""
    # Limit the input to plain terms so generated text cannot supply CirrusSearch operators or URLs.
    terms = " ".join(re.findall(r"[^\W_]+", query[:180].casefold())[:16])
    if not terms:
        return ()
    deadline = monotonic() + _SEARCH_SECONDS
    found = []
    checks = 0
    seen = set()
    download_error = None
    for page in _response_pages(terms, deadline):
        details = _candidate_details(page)
        if details is None:
            continue
        media_path, mime, size, dimensions, expected_sha1, fields = details
        if expected_sha1 in seen:
            continue
        checks += 1
        try:
            data = _get(_UPLOAD_HOST, media_path, mime, size, deadline)
        except VisualSearchError as error:
            download_error = error
        else:
            if (len(data) == size and hashlib.sha1(data, usedforsecurity=False).hexdigest() == expected_sha1
                    and _image_matches(data, mime, dimensions)):
                seen.add(expected_sha1)
                found.append(VerifiedImage(data=data, source_sha256=hashlib.sha256(data).hexdigest(), **fields))
        if len(found) == _MAX_IMAGES or checks == _MAX_DOWNLOADS or monotonic() >= deadline:
            break
    if not found and download_error is not None:
        raise download_error
    return tuple(found)
