import os
import shutil
import tempfile

import pytest
from flask import Flask, Response, request
from tornado.testing import AsyncHTTPTestCase

from cps.multipart_stream import MultipartStreamParser, PreparsedFormRequest, move_upload
from cps.tornado_wsgi import MyWSGIContainer, UploadRoutingApplication

BOUNDARY = "XBOUNDARY"
FIELD_VALUE = "Hello w\u00f6rld"
# Contains CRLF and the start of the delimiter without the whole thing, to check the parser doesn't cut early
FILE_BYTES = b"first line\r\n--XBOUNDAR-not-a-delimiter\r\nlast line" + bytes(range(256)) * 200


def build_body():
    return (
        b"--XBOUNDARY\r\n"
        b'Content-Disposition: form-data; name="title"\r\n'
        b"\r\n"
        + FIELD_VALUE.encode("utf-8") + b"\r\n"
        b"--XBOUNDARY\r\n"
        b'Content-Disposition: form-data; name="btn-upload"; filename="a.epub"\r\n'
        b"Content-Type: application/epub+zip\r\n"
        b"\r\n"
        + FILE_BYTES + b"\r\n"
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


def test_move_upload_renames_the_spooled_file_into_place(tmp_path):
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))
    parser.feed(build_body())
    _form, files = parser.finish()
    destination = str(tmp_path / "book.epub")

    move_upload(files["btn-upload"], destination)

    with open(destination, "rb") as moved:
        assert moved.read() == FILE_BYTES
    assert [name for name in os.listdir(tmp_path) if name.startswith("upload-")] == []


def test_discard_removes_files_that_were_not_moved(tmp_path):
    parser = MultipartStreamParser(BOUNDARY, str(tmp_path))
    parser.feed(build_body())
    parser.finish()

    parser.discard()

    assert os.listdir(tmp_path) == []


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

    def test_flask_sees_multipart_fields_and_file_and_spool_is_cleaned_up(self):
        response = self.fetch("/upload", method="POST", body=build_body(),
                              headers={"Content-Type": "multipart/form-data; boundary=XBOUNDARY"})

        assert response.body == FIELD_VALUE.encode("utf-8") + b"|a.epub|" + FILE_BYTES
        assert os.listdir(self.spool_dir) == []
