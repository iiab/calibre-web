import os
import shutil
import tempfile
import time

from flask import Flask, Response, request, stream_with_context
from tornado.simple_httpclient import HTTPStreamClosedError
from tornado.tcpclient import TCPClient
from tornado.testing import AsyncHTTPTestCase, gen_test

from cps.tornado_wsgi import STREAM_WRITE_BATCH_BYTES, MyWSGIContainer, UploadRoutingApplication


flask_app = Flask(__name__)


@flask_app.route("/context")
def flask_context():
    @stream_with_context
    def body():
        yield request.path.encode()
        yield request.path.encode()

    return Response(body(), headers={"Content-Length": "16"})


class StreamingWSGITest(AsyncHTTPTestCase):
    body = b"x" * (3 * STREAM_WRITE_BATCH_BYTES + 17)
    declared_length = len(body)
    chunk_size = 8192

    def wsgi_app(self, environ, start_response):
        path = environ["PATH_INFO"]
        if path == "/context":
            return flask_app.wsgi_app(environ, start_response)
        if path == "/exact":
            start_response("200 OK", [("Content-Length", str(self.declared_length))])
            return self.chunks(self.body)
        if path == "/unsized":
            start_response("200 OK", [("Content-Type", "application/octet-stream")])
            return self.chunks(self.body)
        if path == "/short":
            start_response("200 OK", [("Content-Length", str(self.declared_length + 100))])
            return self.chunks(self.body)
        if path == "/lazy":
            def lazy_body():
                start_response("200 OK", [("Content-Length", "5")])
                yield b"hello"
            return lazy_body()
        if path == "/slow":
            time.sleep(0.5)
            start_response("200 OK", [("Content-Length", "4")])
            return iter([b"slow"])
        if path == "/fast":
            start_response("200 OK", [("Content-Length", "4")])
            return iter([b"fast"])
        if path == "/write":
            write = start_response("200 OK", [("Content-Length", "8")])
            write(b"HEAD")
            return iter([b"BODY"])
        start_response("200 OK", [("Content-Length", "10")])
        return self.chunks(b"0123456789abcdef")

    def chunks(self, data):
        for offset in range(0, len(data), self.chunk_size):
            yield data[offset:offset + self.chunk_size]

    def get_app(self):
        return MyWSGIContainer(self.wsgi_app)

    def test_body_matching_declared_length_is_streamed_in_full(self):
        response = self.fetch("/exact")

        assert response.code == 200
        assert response.body == self.body

    @gen_test
    async def test_unsized_body_to_http10_client_closes_the_connection_after_body(self):
        stream = await TCPClient().connect("127.0.0.1", self.get_http_port())
        await stream.write(b"GET /unsized HTTP/1.0\r\nConnection: keep-alive\r\n\r\n")
        raw = await stream.read_until_close()

        assert raw.endswith(self.body)

    def test_body_shorter_than_declared_length_aborts_the_connection(self):
        with self.assertRaises(HTTPStreamClosedError):
            self.fetch("/short")

    def test_start_response_called_lazily_from_body_still_responds(self):
        response = self.fetch("/lazy")

        assert response.code == 200
        assert response.body == b"hello"

    def test_flask_streaming_context_is_preserved_for_every_chunk(self):
        fetched = self.fetch("/context")

        assert fetched.body == b"/context/context"

    def test_write_callable_data_precedes_the_body(self):
        response = self.fetch("/write")

        assert response.body == b"HEADBODY"

    def test_body_longer_than_declared_length_aborts_the_connection(self):
        with self.assertRaises(HTTPStreamClosedError):
            self.fetch("/long")

    @gen_test
    async def test_malformed_host_receives_bad_request(self):
        stream = await TCPClient().connect("127.0.0.1", self.get_http_port())
        await stream.write(b"GET / HTTP/1.1\r\nHost: a:\r\nConnection: close\r\n\r\n")
        response = await stream.read_until(b"\r\n\r\n")

        assert response.startswith(b"HTTP/1.1 400 Bad Request")

    @gen_test
    async def test_slow_app_call_does_not_block_other_requests(self):
        slow = self.http_client.fetch(self.get_url("/slow"))
        fast = await self.http_client.fetch(self.get_url("/fast"))
        slow_response = await slow

        assert fast.body == b"fast"
        assert slow_response.body == b"slow"


class UploadStreamingTest(AsyncHTTPTestCase):
    upload = b"u" * (3 * STREAM_WRITE_BATCH_BYTES + 17)

    def setUp(self):
        self.spool_dir = tempfile.mkdtemp()
        super().setUp()

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self.spool_dir, ignore_errors=True)

    def get_app(self):
        return UploadRoutingApplication(MyWSGIContainer(self.compare_input), self.spool_dir)

    def compare_input(self, environ, start_response):
        received = environ["wsgi.input"].read()
        verdict = b"match" if received == self.request_body else b"mismatch"
        start_response("200 OK", [("Content-Length", str(len(verdict)))])
        return [verdict]

    def test_multipart_body_reaches_app_intact_and_spool_file_is_removed(self):
        self.request_body = (b"--XBOUNDARY\r\n"
                             b'Content-Disposition: form-data; name="btn-upload"; filename="a.bin"\r\n\r\n'
                             + self.upload + b"\r\n--XBOUNDARY--\r\n")
        response = self.fetch("/upload", method="POST", body=self.request_body,
                              headers={"Content-Type": "multipart/form-data; boundary=XBOUNDARY"})

        assert response.body == b"match"
        assert os.listdir(self.spool_dir) == []

    def test_plain_post_still_receives_its_whole_body(self):
        self.request_body = b"plain body"
        response = self.fetch("/form", method="POST", body=self.request_body,
                              headers={"Content-Type": "application/x-www-form-urlencoded"})

        assert response.body == b"match"
