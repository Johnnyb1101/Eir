import hashlib
import json
from email.message import Message
from io import BytesIO
from time import monotonic
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image

from src import visual_search


def _png(color="white"):
    buffer = BytesIO()
    with Image.new("RGB", (20, 16), color) as image:
        image.save(buffer, format="PNG")
    return buffer.getvalue()


def _file(number, data=None, *, index=1):
    data = _png() if data is None else data
    name = f"Example_{number}.png"
    metadata = {
        "Artist": '<a href="/wiki/User:Example">Example &amp; Co</a>',
        "AttributionRequired": "true",
        "Categories": "CC-BY-SA-4.0|Artwork",
        "Copyrighted": "True",
        "Credit": "Own work",
        "ImageDescription": "<p>First line</p><p>Second line</p>",
        "LicenseShortName": "CC BY-SA 4.0",
        "LicenseUrl": "https://creativecommons.org/licenses/by-sa/4.0",
    }
    return {
        "ns": 6,
        "title": f"File:{name.replace('_', ' ')}",
        "index": index,
        "imageinfo": [{
            "url": (f"https://upload.wikimedia.org/wikipedia/commons/a/a1/{name}"
                    "?utm_source=commons.wikimedia.org&utm_campaign=imageinfo&utm_content=original"),
            "descriptionurl": f"https://commons.wikimedia.org/wiki/File:{name}",
            "mime": "image/png",
            "size": len(data),
            "width": 20,
            "height": 16,
            "sha1": hashlib.sha1(data).hexdigest(),
            "extmetadata": {key: {"value": value, "source": "commons-desc-page"} for key, value in metadata.items()},
        }],
    }


def _mock_get(monkeypatch, pages, assets):
    calls = []

    def get(host, path, mime, limit, deadline):
        calls.append((host, path, mime, limit))
        assert deadline > 0
        if host == "commons.wikimedia.org":
            return json.dumps({"query": {"pages": pages}}).encode()
        assert host == "upload.wikimedia.org"
        return assets[path.rsplit("/", 1)[-1]]

    monkeypatch.setattr(visual_search, "_get", get)
    return calls


def test_verified_images_keep_exact_bytes_file_credit_and_relevance_order(monkeypatch):
    data = [_png("white"), _png("black"), _png("blue")]
    pages = [_file(1, data[0], index=3), _file(2, data[1], index=1), _file(3, data[2], index=2)]
    calls = _mock_get(monkeypatch, pages, {f"Example_{i}.png": value for i, value in enumerate(data, 1)})

    first, second = visual_search.search_images('EYE &gsrlimit=500 "danger" -filemime:png')

    host, path, mime, limit = calls[0]
    assert (host, mime, limit) == ("commons.wikimedia.org", "application/json", 384 * 1024)
    params = parse_qs(urlsplit(path).query)
    assert params["gsrnamespace"] == ["6"]
    assert params["gsrlimit"] == ["6"]
    assert params["gsrsearch"] == ["eye gsrlimit 500 danger filemime png filetype:bitmap"]
    assert len(calls) == 3
    assert calls[1][1] == "/wikipedia/commons/a/a1/Example_2.png"
    assert first.title == "Example 2"
    assert first.description == "First line Second line"
    assert first.credit == "Example & Co / Wikimedia Commons | CC BY-SA 4.0 | Unmodified original"
    assert first.source_url == "https://commons.wikimedia.org/wiki/File:Example_2.png"
    assert first.license_url == "https://creativecommons.org/licenses/by-sa/4.0/"
    assert first.changes == "Unmodified original"
    assert first.data == data[1]
    assert first.source_sha256 == hashlib.sha256(data[1]).hexdigest()
    assert second.data == data[2]


@pytest.mark.parametrize(("field", "value"), [
    ("LicenseUrl", "https://creativecommons.org.example/"),
    ("LicenseUrl", "https://creativecommons.org/licenses/by/4.0/"),
    ("LicenseShortName", "CC BY-NC 4.0"),
    ("AttributionRequired", "false"),
    ("Artist", "Unknown author"),
    ("Restrictions", ["personality"]),
    ("DeletionReason", "Please review permission"),
    ("Categories", "Copyright violations"),
    ("Permission", "Only with written permission"),
])
def test_ambiguous_or_unsupported_rights_never_trigger_download(monkeypatch, field, value):
    page = _file(1)
    page["imageinfo"][0]["extmetadata"][field] = {"value": value, "source": "commons-desc-page"}
    calls = _mock_get(monkeypatch, [page], {})
    assert visual_search.search_images("example") == ()
    assert len(calls) == 1


def test_cc0_dedication_can_use_commons_credit_when_no_creator_is_given(monkeypatch):
    page = _file(1)
    metadata = page["imageinfo"][0]["extmetadata"]
    for key, value in {
        "AttributionRequired": "false", "Copyrighted": "false", "Artist": "Unknown author",
        "LicenseShortName": "CC0", "LicenseUrl": "//creativecommons.org/publicdomain/zero/1.0/",
    }.items():
        metadata[key]["value"] = value
    _mock_get(monkeypatch, [page], {"Example_1.png": _png()})

    image, = visual_search.search_images("example")

    assert image.license_url == "https://creativecommons.org/publicdomain/zero/1.0/"
    assert image.credit == "Wikimedia Commons | CC0 1.0 | Unmodified original"


@pytest.mark.parametrize(("field", "value"), [
    ("url", "https://upload.wikimedia.org@example.com/wikipedia/commons/a/a1/Example_1.png"),
    ("url", "https://upload.wikimedia.org:443/wikipedia/commons/a/a1/Example_1.png"),
    ("url", "https://upload.wikimedia.org/wikipedia/commons/a/a1/%2e%2e%2fExample_1.png"),
    ("url", "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a1/Example_1.png"),
    ("url", "https://upload.wikimedia.org/wikipedia/commons/a/a1/Other.png"),
    ("url", "https://upload.wikimedia.org/wikipedia/commons/a/a1/Example_1.png?tracked=1"),
    ("descriptionurl", "https://commons.wikimedia.org/wiki/File:Other.png"),
    ("width", 2_000_000),
    ("size", 4 * 1024 * 1024 + 1),
])
def test_mismatched_paths_and_oversized_images_never_trigger_download(monkeypatch, field, value):
    page = _file(1)
    page["imageinfo"][0][field] = value
    calls = _mock_get(monkeypatch, [page], {})
    assert visual_search.search_images("example") == ()
    assert len(calls) == 1


def test_bytes_must_match_reported_type_size_dimensions_and_sha1_within_four_downloads(monkeypatch):
    original = _png()
    malformed = b"not an image"
    bad_dimensions = _file(3, original)
    bad_dimensions["imageinfo"][0]["width"] = 21
    pages = [_file(1, malformed), _file(2, original), bad_dimensions, _file(4, _png("red")), _file(5, _png("blue"))]
    assets = {"Example_1.png": malformed, "Example_2.png": original[::-1], "Example_3.png": original,
              "Example_4.png": _png("red")[:-1], "Example_5.png": _png("blue")}
    calls = _mock_get(monkeypatch, pages, assets)

    assert visual_search.search_images("example") == ()
    assert len(calls) == 5


def test_decoder_rejects_reported_dimensions_that_differ_from_matching_bytes(monkeypatch):
    page = _file(1)
    page["imageinfo"][0]["width"] = 21
    _mock_get(monkeypatch, [page], {"Example_1.png": _png()})
    assert visual_search.search_images("example") == ()


def test_copies_of_a_verified_image_do_not_count_as_another_candidate(monkeypatch):
    calls = _mock_get(monkeypatch, [_file(1), _file(2)], {"Example_1.png": _png()})

    image, = visual_search.search_images("example")

    assert image.title == "Example 1"
    assert len(calls) == 2


@pytest.mark.parametrize("payload", [b"{", b'{"errors":[{}]}', b'{"query":{"pages":{}}}'])
def test_api_failures_are_reported_for_optional_fallback(monkeypatch, payload):
    monkeypatch.setattr(visual_search, "_get", lambda *args: payload)
    with pytest.raises(visual_search.VisualSearchError, match="Wikimedia Commons"):
        visual_search.search_images("example")


class _Response(BytesIO):
    def __init__(self, data, status, content_type):
        super().__init__(data)
        self.status = status
        self.length = None
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        self.headers["Location"] = "https://example.com/"


@pytest.mark.parametrize(("status", "content_type", "message"), [
    (302, "application/json", "HTTP 302"),
    (200, "text/html", "unexpected content type"),
    (200, "application/json", "exceeded the size limit"),
])
def test_transport_fails_closed_for_redirects_content_type_and_large_payloads(
    monkeypatch, status, content_type, message,
):
    calls = []

    class Connection:
        def __init__(self, host, *, timeout):
            assert host == "commons.wikimedia.org"
            assert 0 < timeout <= 4

        def request(self, method, path, *, headers):
            calls.append(path)
            assert method == "GET"
            assert set(headers) == {"User-Agent", "Accept", "Accept-Encoding"}

        def getresponse(self):
            return _Response(b"1234567890", status, content_type)

        def close(self):
            pass

    monkeypatch.setattr(visual_search, "HTTPSConnection", Connection)
    with pytest.raises(visual_search.VisualSearchError, match=message):
        visual_search._get("commons.wikimedia.org", "/w/api.php", "application/json", 8, monotonic() + 5)
    assert calls == ["/w/api.php"]
