import asyncio
import contextvars

from tornado.wsgi import WSGIContainer
import tornado

import asyncio
import os
import tempfile

from tornado import httputil
from tornado.ioloop import IOLoop
from tornado.iostream import StreamClosedError
from tornado.log import access_log, app_log
from tornado.web import Application, FallbackHandler, RequestHandler, stream_request_body

from typing import Callable, Any, Dict, Text

# Body bytes are pulled from the app and written to the socket in batches of this size
STREAM_WRITE_BATCH_BYTES = 256 * 1024
_END = object()


def _pull_body(body: Any, written: list[bytes], limit: int) -> tuple[bytes, bool]:
    # Runs in a worker thread. Returns about `limit` bytes in order, with write() data ahead of the chunk it preceded.
    out = bytearray()
    while True:
        if written:
            out += b"".join(written)
            written.clear()
        chunk = next(body, _END)
        if chunk is _END:
            return bytes(out), True
        out += chunk
        if len(out) >= limit:
            return bytes(out), False


class MyWSGIContainer(WSGIContainer):

    def __call__(self, request: httputil.HTTPServerRequest) -> None:
        IOLoop.current().spawn_callback(self.stream_response, request)

    async def stream_response(self, request: httputil.HTTPServerRequest, body_file: Any = None) -> None:
        connection = request.connection
        assert connection is not None

        loop = asyncio.get_running_loop()
        # One context for the whole request: Flask keeps its request state in contextvars.
        context = contextvars.copy_context()

        async def run(func: Callable[..., Any], *args: Any) -> Any:
            # Each step is a short job in a worker thread; the event loop writes to the socket between steps
            return await loop.run_in_executor(None, context.run, func, *args)

        wsgi_state: dict[str, Any] = {}
        written_chunks: list[bytes] = []

        def start_response(
            status: str,
            headers: list[tuple[str, str]],
            exc_info: Any | None = None,
        ) -> Callable[[bytes], Any]:
            wsgi_state["status"] = status
            wsgi_state["headers"] = headers
            return written_chunks.append

        try:
            environ = MyWSGIContainer.environ(self, request)
            if body_file is not None:
                environ["wsgi.input"] = body_file
        except ValueError:
            # Malformed request line or Host header
            try:
                await connection.write_headers(
                    httputil.ResponseStartLine("HTTP/1.1", 400, "Bad Request"),
                    httputil.HTTPHeaders({"Content-Length": "0"}),
                )
                connection.finish()
            except StreamClosedError:
                pass
            return

        app_response: Any = None
        status_code: int | None = None
        headers_sent = False
        try:
            app_response = await run(self.wsgi_application, environ, start_response)
            body = iter(app_response)
            # PEP 3333 allows start_response to be called lazily from the first body chunk, so pull first
            first_data, body_ended = await run(_pull_body, body, written_chunks, STREAM_WRITE_BATCH_BYTES)
            if "status" not in wsgi_state:
                raise RuntimeError("WSGI app did not call start_response")
            status_code_str, reason = wsgi_state["status"].split(" ", 1)
            status_code = int(status_code_str)
            headers = list(wsgi_state["headers"])
            header_names = {k.lower() for (k, _v) in headers}
            declared_length: int | None = None
            if "content-length" in header_names:
                declared_length = int(next(v for (k, v) in headers if k.lower() == "content-length"))
            if status_code != 304 and "content-type" not in header_names:
                headers.append(("Content-Type", "text/html; charset=UTF-8"))
            if "server" not in header_names:
                headers.append(("Server", f"TornadoServer/{tornado.version}"))
            # Without Content-Length an HTTP/1.0 body is delimited only by connection close
            body_allowed = status_code not in (204, 304) and status_code >= 200 and request.method != "HEAD"
            close_after_body = body_allowed and declared_length is None and request.version == "HTTP/1.0"

            start_line = httputil.ResponseStartLine("HTTP/1.1", status_code, reason)
            header_obj = httputil.HTTPHeaders()
            for key, value in headers:
                header_obj.add(key, value)
            await connection.write_headers(start_line, header_obj)
            headers_sent = True

            if body_allowed:
                await self._send_body(connection, run, body, written_chunks,
                                      first_data, body_ended, declared_length)
            connection.finish()
            if close_after_body:
                connection.close()
        except StreamClosedError:
            # The client went away; nothing more can be sent on this connection.
            pass
        except Exception:
            app_log.exception("Error while streaming WSGI response for %s", request.uri)
            if headers_sent:
                # Headers already promised a length or chunked body: close so the client sees a truncated transfer
                connection.close()
            else:
                status_code = 500
                try:
                    await connection.write_headers(
                        httputil.ResponseStartLine("HTTP/1.1", 500, "Internal Server Error"),
                        httputil.HTTPHeaders({"Content-Length": "0"}),
                    )
                    connection.finish()
                except StreamClosedError:
                    pass
        finally:
            if hasattr(app_response, "close"):
                try:
                    await run(app_response.close)
                except Exception:
                    app_log.exception("Error closing WSGI response for %s", request.uri)
            if status_code is not None:
                self._log(status_code, request, environ)

    async def _send_body(
        self,
        connection: Any,
        run: Callable[..., Any],
        body: Any,
        written_chunks: list[bytes],
        first_data: bytes,
        body_ended: bool,
        declared_length: int | None,
    ) -> None:
        sent = 0
        data, ended = first_data, body_ended
        while True:
            if data:
                sent += len(data)
                if declared_length is not None and sent > declared_length:
                    raise RuntimeError(f"WSGI body exceeds declared Content-Length {declared_length}")
                await connection.write(data)
            if ended:
                break
            data, ended = await run(_pull_body, body, written_chunks, STREAM_WRITE_BATCH_BYTES)
        if declared_length is not None and sent != declared_length:
            raise RuntimeError(f"WSGI body is {sent} bytes, but Content-Length declared {declared_length}")

    def environ(self, request: httputil.HTTPServerRequest) -> Dict[Text, Any]:
        environ = WSGIContainer.environ(self, request)
        environ['RAW_URI'] = request.path
        return environ

    def _log(self, status_code: int, request: httputil.HTTPServerRequest, environ: Dict[Text, Any]) -> None:
        if status_code < 400:
            log_method = access_log.info
        elif status_code < 500:
            log_method = access_log.warning
        else:
            log_method = access_log.error
        request_time = 1000.0 * request.request_time()
        assert request.method is not None
        assert request.uri is not None
        ip = environ.get("REMOTE_ADDR") or request.remote_ip
        summary = (
            request.method  # type: ignore[operator]
            + " "
            + request.uri
            + " ("
            + ip
            + ")"
        )
        log_method("%d %s %.2fms", status_code, summary, request_time)


@stream_request_body
class UploadSpoolHandler(RequestHandler):
    # Writes a multipart request body to a temp file as it arrives, then gives the file to the WSGI app as
    # wsgi.input. Only the current chunk is in RAM, so large uploads don't grow the process.

    def initialize(self, container: MyWSGIContainer, spool_dir: str) -> None:
        self.container = container
        self.spool_dir = spool_dir
        self._spool = None
        self._spool_path = None
        self._pending_write = None
        # The WSGI response is written straight to the connection, so RequestHandler must not finish it
        self._auto_finish = False

    def prepare(self) -> None:
        fd, self._spool_path = tempfile.mkstemp(dir=self.spool_dir, prefix="upload-")
        self._spool = os.fdopen(fd, "w+b")

    async def data_received(self, chunk: bytes) -> None:
        # Disk writes run in a worker thread so the event loop keeps serving other connections.
        # Tornado waits for this before reading more of the body, which applies backpressure.
        self._pending_write = asyncio.get_running_loop().run_in_executor(None, self._spool.write, chunk)
        try:
            await self._pending_write
        finally:
            self._pending_write = None

    async def post(self) -> None:
        try:
            self._spool.seek(0)
            await self.container.stream_response(self.request, body_file=self._spool)
        finally:
            self._remove_spool()

    def on_connection_close(self) -> None:
        # A worker thread may still be writing; remove the file once that write has finished
        if self._pending_write is not None:
            self._pending_write.add_done_callback(lambda _: self._remove_spool())
        else:
            self._remove_spool()

    def _remove_spool(self) -> None:
        if self._spool is None:
            return
        self._spool.close()
        self._spool = None
        try:
            os.remove(self._spool_path)
        except OSError:
            app_log.warning("Could not remove upload spool file %s", self._spool_path)


class UploadRoutingApplication(Application):
    # Multipart POSTs stream to disk; every other request keeps the buffered WSGI path
    def __init__(self, container: MyWSGIContainer, spool_dir: str) -> None:
        self.container = container
        self.spool_dir = spool_dir
        super().__init__([(r".*", FallbackHandler, {"fallback": container})])

    def find_handler(self, request: httputil.HTTPServerRequest, **kwargs: Any) -> Any:
        content_type = request.headers.get("Content-Type", "")
        if request.method == "POST" and content_type.lower().startswith("multipart/form-data"):
            return self.get_handler_delegate(request, UploadSpoolHandler,
                                             {"container": self.container, "spool_dir": self.spool_dir})
        return super().find_handler(request, **kwargs)
