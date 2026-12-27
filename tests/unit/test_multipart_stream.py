import os
import shutil
import tempfile
import time
from unittest.mock import patch

import pytest
from flask import Flask, Response, request
from tornado.httputil import HTTPHeaders, HTTPServerRequest
from tornado.testing import AsyncHTTPTestCase

from cps.multipart_stream import (
    MultipartStreamParser,
    PreparsedFormRequest,
    StreamedUpload,
    UploadLimitExceeded,
    move_upload,
)
from cps.tornado_wsgi import MyWSGIContainer, UploadRoutingApplication

BOUNDARY = "XBOUNDARY"
FIELD_VALUE = "Hello w\u00f6rld"
# Contains CRLF and the start of the delimiter without the whole thing, to check the parser doesn't cut early
FILE_BYTES = b"first line\r\n--XBOUNDAR-not-a-delimiter\r\nlast line" + bytes(range(256)) * 200


def build_body(file_bytes=FILE_BYTES):
    return (
        b"--XBOUNDARY\r\n"
        b'Content-Disposition: form-data; name="title"\r\n'
        b"\r\n"
        + FIELD_VALUE.encode("utf-8") + b"\r\n"
        b"--XBOUNDARY\r\n"
        b'Content-Disposition: form-data; name="btn-upload"; filename="a.epub"\r\n'
        b"Content-Type: application/epub+zip\r\n"
        b"\r\n"
        + file_bytes + b"\r\n"
        b"--XBOUNDARY--\r\n"
    )


@pytest.mark.parametrize("chunk_size", [1, 7, 4096])
def test_parts_are_recovered_however_the_body_is_chunked(tmp_path, chunk_size):
    body = build_body()
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))
    for offset in range(0, len(body), chunk_size):
        parser.feed(body[offset:offset + chunk_size])

    form, files = parser.finish()

    assert form["title"] == FIELD_VALUE
    assert files["btn-upload"].filename == "a.epub"
    assert files["btn-upload"].stream.read() == FILE_BYTES


def test_file_part_is_not_opened_until_body_bytes_arrive(tmp_path):
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))
    header = (
        b"--XBOUNDARY\r\n"
        b'Content-Disposition: form-data; name="book"; filename="empty.epub"\r\n'
        b"\r\n"
    )

    parser.feed(header)

    assert list(tmp_path.iterdir()) == []

    parser.feed(b"\r\n--XBOUNDARY--\r\n")
    _form, files = parser.finish()

    assert files["book"].stream.read() == b""


def test_finished_file_stream_is_opened_only_when_read(tmp_path, monkeypatch):
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))
    open_calls = []
    real_open = open

    def tracking_open(*args, **kwargs):
        open_calls.append(args[0])
        return real_open(*args, **kwargs)

    monkeypatch.setattr("builtins.open", tracking_open)
    parser.feed(build_body())
    _form, files = parser.finish()
    calls_before_read = len(open_calls)

    assert files["btn-upload"].stream.read() == FILE_BYTES
    assert len(open_calls) == calls_before_read + 1


def test_discard_ignores_upload_close_errors(tmp_path, monkeypatch):
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))
    parser.feed(build_body())
    _form, files = parser.finish()

    def fail_close():
        raise OSError("no space left")

    monkeypatch.setattr(files["btn-upload"].stream, "close", fail_close)
    parser.discard()

    assert list(tmp_path.iterdir()) == []


def test_too_many_file_parts_are_rejected(tmp_path):
    parts = []
    for index in range(101):
        parts.append(
            b"--XBOUNDARY\r\n"
            + f'Content-Disposition: form-data; name="book{index}"; filename="book{index}.epub"\r\n'.encode()
            + b"\r\n\r\n"
        )
    body = b"".join(parts) + b"--XBOUNDARY--\r\n"
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))

    with pytest.raises(UploadLimitExceeded):
        parser.feed(body)

    parser.discard()
    assert list(tmp_path.iterdir()) == []


def field_part(name, value):
    return (b"--XBOUNDARY\r\n"
            + b'Content-Disposition: form-data; name="' + name.encode() + b'"\r\n'
            + b"\r\n"
            + value + b"\r\n")


def test_exactly_the_werkzeug_default_number_of_parts_is_accepted(tmp_path):
    body = b"".join(field_part(f"f{i}", b"v") for i in range(1000)) + b"--XBOUNDARY--\r\n"
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))
    parser.feed(body)

    form, _files = parser.finish()

    assert len(form) == 1000


def test_more_than_the_werkzeug_default_number_of_parts_is_rejected(tmp_path):
    body = b"".join(field_part(f"f{i}", b"v") for i in range(1001)) + b"--XBOUNDARY--\r\n"
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))

    with pytest.raises(UploadLimitExceeded):
        parser.feed(body)


def test_text_field_over_the_werkzeug_default_size_is_rejected(tmp_path):
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))

    with pytest.raises(UploadLimitExceeded):
        parser.feed(field_part("big", b"x" * 500_001) + b"--XBOUNDARY--\r\n")


def test_text_field_at_the_werkzeug_default_size_is_accepted(tmp_path):
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))
    parser.feed(field_part("big", b"x" * 500_000) + b"--XBOUNDARY--\r\n")

    form, _files = parser.finish()

    assert len(form["big"]) == 500_000


def test_total_text_field_memory_is_limited(tmp_path):
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))

    with pytest.raises(UploadLimitExceeded):
        parser.feed(field_part("first", b"x" * 300_000)
                    + field_part("second", b"y" * 200_001)
                    + b"--XBOUNDARY--\r\n")


@pytest.mark.parametrize("chunk_size", [1, 7, 4096])
def test_boundary_prefix_in_file_data_is_not_treated_as_a_delimiter(tmp_path, chunk_size):
    file_bytes = b"before\r\n--XBOUNDARY-not-a-delimiter\nafter"
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))
    body = build_body(file_bytes)
    for offset in range(0, len(body), chunk_size):
        parser.feed(body[offset:offset + chunk_size])

    _form, files = parser.finish()

    assert files["btn-upload"].stream.read() == file_bytes


def test_move_upload_renames_the_spooled_file_into_place(tmp_path):
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))
    parser.feed(build_body())
    _form, files = parser.finish()
    destination = str(tmp_path / "book.epub")

    move_upload(files["btn-upload"], destination)

    with open(destination, "rb") as moved:
        assert moved.read() == FILE_BYTES
    assert [name for name in os.listdir(tmp_path) if name.startswith("upload-")] == []


def test_uploader_moves_streamed_upload_within_the_spool_directory(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cps import uploader

    source = tmp_path / "upload-source"
    source.write_bytes(b"book")
    upload = StreamedUpload(str(source), "book.epub", "book", "application/epub+zip")
    monkeypatch.setattr(uploader, "get_temp_dir", lambda: pytest.fail("RAM temp dir should not be used"))
    monkeypatch.setattr(uploader, "process",
                        lambda path, filename, extension, rar_executable: SimpleNamespace(file_path=path))

    meta = uploader.upload(upload, None)

    assert os.path.dirname(meta.file_path) == str(tmp_path)
    with open(meta.file_path, "rb") as moved:
        assert moved.read() == b"book"
    assert not source.exists()


def test_discard_removes_files_that_were_not_moved(tmp_path):
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))
    parser.feed(build_body())
    parser.finish()

    parser.discard()

    assert os.listdir(tmp_path) == []


def test_unknown_content_length_is_routed_to_disk_spooling(tmp_path):
    selected_sizes = []
    application = UploadRoutingApplication(
        MyWSGIContainer(flask_app.wsgi_app),
        lambda size: selected_sizes.append(size) or str(tmp_path),
    )
    request = HTTPServerRequest(
        method="POST",
        uri="/upload",
        version="HTTP/1.1",
        headers=HTTPHeaders({
            "Host": "localhost",
            "Content-Type": "multipart/form-data; boundary=XBOUNDARY",
            "Transfer-Encoding": "chunked",
        }),
        body=b"",
    )

    application.find_handler(request)

    assert selected_sizes == [None]


flask_app = Flask(__name__)
flask_app.request_class = PreparsedFormRequest


@flask_app.route("/upload", methods=["POST"])
def flask_upload():
    upload = request.files["btn-upload"]
    return Response(request.form["title"].encode("utf-8") + b"|" + upload.filename.encode() + b"|"
                    + upload.stream.read())


class MultipartUploadEndToEndTest(AsyncHTTPTestCase):
    def setUp(self):
        self.spool_dir = tempfile.mkdtemp()
        super().setUp()

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self.spool_dir, ignore_errors=True)

    def get_app(self):
        return UploadRoutingApplication(MyWSGIContainer(flask_app.wsgi_app), lambda size: self.spool_dir)

    def test_oversized_text_field_gets_413_and_leaves_no_spool_files(self):
        body = field_part("title", b"x" * 500_001) + b"--XBOUNDARY--\r\n"
        response = self.fetch("/upload", method="POST", body=body,
                              headers={"Content-Type": "multipart/form-data; boundary=XBOUNDARY"})

        assert response.code == 413
        assert os.listdir(self.spool_dir) == []

    def test_full_disk_while_spooling_gets_507(self):
        with patch.object(MultipartStreamParser, "feed", side_effect=OSError("no space left")):
            response = self.fetch("/upload", method="POST", body=build_body(),
                                  headers={"Content-Type": "multipart/form-data; boundary=XBOUNDARY"})

        assert response.code == 507

    def test_flask_sees_multipart_fields_and_file_and_spool_is_cleaned_up(self):
        response = self.fetch("/upload", method="POST", body=build_body(),
                              headers={"Content-Type": "multipart/form-data; boundary=XBOUNDARY"})

        assert response.body == FIELD_VALUE.encode("utf-8") + b"|a.epub|" + FILE_BYTES
        deadline = time.monotonic() + 1
        while os.listdir(self.spool_dir) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert os.listdir(self.spool_dir) == []
