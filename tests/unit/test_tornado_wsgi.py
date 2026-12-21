from tornado.simple_httpclient import HTTPStreamClosedError
from tornado.testing import AsyncHTTPTestCase

from cps.tornado_wsgi import STREAM_WRITE_BATCH_BYTES, MyWSGIContainer


class StreamingWSGITest(AsyncHTTPTestCase):
    body = b"x" * (3 * STREAM_WRITE_BATCH_BYTES + 17)
    declared_length = len(body)
    chunk_size = 8192

    def wsgi_app(self, environ, start_response):
        path = environ["PATH_INFO"]
        if path == "/exact":
            start_response("200 OK", [("Content-Length", str(self.declared_length))])
            return self.chunks(self.body)
        if path == "/short":
            start_response("200 OK", [("Content-Length", str(self.declared_length + 100))])
            return self.chunks(self.body)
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

    def test_body_shorter_than_declared_length_aborts_the_connection(self):
        with self.assertRaises(HTTPStreamClosedError):
            self.fetch("/short")

    def test_body_longer_than_declared_length_aborts_the_connection(self):
        with self.assertRaises(HTTPStreamClosedError):
            self.fetch("/long")
