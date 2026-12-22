# -*- coding: utf-8 -*-

#  This file is part of the Calibre-Web (https://github.com/janeczku/calibre-web)
#    Copyright (C) 2026 Jacob Chapman
#
#  This program is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with this program. If not, see <http://www.gnu.org/licenses/>.

import contextlib
import errno
import io
import os
import shutil
from typing import Any, BinaryIO, Iterator
from uuid import uuid4

from flask import Request
from werkzeug.datastructures import FileStorage, MultiDict
from werkzeug.http import parse_options_header

# environ key holding (form, files) parsed ahead of time by MultipartStreamParser
PREPARSED_PARTS_KEY = "cps.multipart_parts"
MAX_HEADER_BYTES = 16 * 1024
# Same defaults as Werkzeug's Request (max_form_parts and max_form_memory_size)
MAX_FORM_PARTS = 1000
MAX_FILE_PARTS = 100
MAX_FORM_MEMORY_BYTES = 500_000

_PREAMBLE, _AFTER_DELIMITER, _HEADERS, _BODY, _DONE = range(5)


class UploadLimitExceeded(ValueError):
    pass


class _LazyFile:
    def __init__(self, path: str) -> None:
        self._path = path
        self._file: BinaryIO | None = None

    def _open(self) -> BinaryIO:
        if self._file is None:
            self._file = open(self._path, "rb")
        return self._file

    def close(self) -> None:
        if self._file is not None:
            self._file.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._open(), name)

    def __iter__(self) -> Iterator[bytes]:
        return iter(self._open())

    def __next__(self) -> bytes:
        return next(self._open())


class StreamedUpload(FileStorage):
    # A file part already written to disk; `path` lets move_upload rename it instead of copying it
    def __init__(self, path: str, filename: str, name: str, content_type: str | None) -> None:
        super().__init__(stream=_LazyFile(path), filename=filename, name=name, content_type=content_type)
        self.path = path


class MultipartStreamParser:
    # Parses a multipart/form-data body as it arrives. Form fields stay in memory; file parts are written
    # to spool_dir as they arrive, so the body is never held in RAM.

    def __init__(self, boundary: str, spool_dir: str) -> None:
        self._delimiter = b"\r\n--" + boundary.encode("latin-1")
        self._spool_dir = spool_dir
        # The leading CRLF lets the first delimiter match like every later one
        self._buffer = bytearray(b"\r\n")
        self._state = _PREAMBLE
        self._form = MultiDict()
        self._files = MultiDict()
        self._part_count = 0
        self._file_part_count = 0
        self._created_paths: list[str] = []
        self._part_name = ""
        self._part_filename: str | None = None
        self._part_content_type: str | None = None
        self._part_path: str | None = None
        self._part_value = bytearray()
        self._form_memory_bytes = 0

    def feed(self, data: bytes) -> None:
        self._buffer += data
        while self._state != _DONE and self._step():
            pass
        if self._state == _DONE:
            self._buffer.clear()

    def finish(self) -> tuple[MultiDict, MultiDict]:
        if self._state != _DONE:
            raise ValueError("Incomplete multipart body")
        return self._form, self._files

    def discard(self) -> None:
        # Removes every file this parser created that wasn't moved away by move_upload
        for _name, upload in self._files.items(multi=True):
            with contextlib.suppress(OSError):
                upload.stream.close()
        for path in self._created_paths:
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)
        self._created_paths.clear()

    def _step(self) -> bool:
        if self._state in (_PREAMBLE, _BODY):
            return self._scan_for_delimiter()
        if self._state == _AFTER_DELIMITER:
            return self._read_after_delimiter()
        return self._read_headers()

    def _scan_for_delimiter(self) -> bool:
        while True:
            index = self._buffer.find(self._delimiter)
            if index < 0:
                # Keep a tail that could be the start of a delimiter split across chunks
                safe = len(self._buffer) - (len(self._delimiter) - 1)
                if safe > 0:
                    if self._state == _BODY:
                        self._write_part(bytes(self._buffer[:safe]))
                    del self._buffer[:safe]
                return False

            delimiter_end = index + len(self._delimiter)
            if len(self._buffer) < delimiter_end + 2:
                if index > 0:
                    if self._state == _BODY:
                        self._write_part(bytes(self._buffer[:index]))
                    del self._buffer[:index]
                return False

            marker = bytes(self._buffer[delimiter_end:delimiter_end + 2])
            if marker not in (b"--", b"\r\n"):
                # A boundary-looking byte sequence in file data is not a delimiter unless
                # it is followed by a valid closing or part separator marker.
                if self._state == _BODY:
                    self._write_part(bytes(self._buffer[:index + 1]))
                del self._buffer[:index + 1]
                continue

            if self._state == _BODY:
                self._write_part(bytes(self._buffer[:index]))
                self._finish_part()
            del self._buffer[:delimiter_end]
            self._state = _AFTER_DELIMITER
            return True

    def _read_after_delimiter(self) -> bool:
        if len(self._buffer) < 2:
            return False
        marker = bytes(self._buffer[:2])
        if marker == b"--":
            self._state = _DONE
            return True
        if marker != b"\r\n":
            raise ValueError("Malformed multipart body")
        del self._buffer[:2]
        self._state = _HEADERS
        return True

    def _read_headers(self) -> bool:
        if self._buffer.startswith(b"\r\n"):
            # A part with no headers
            block = b""
            del self._buffer[:2]
        else:
            end = self._buffer.find(b"\r\n\r\n")
            if end < 0:
                if len(self._buffer) > MAX_HEADER_BYTES:
                    raise ValueError("Multipart part headers are too large")
                return False
            block = bytes(self._buffer[:end])
            del self._buffer[:end + 4]
        self._start_part(block)
        return True

    def _start_part(self, block: bytes) -> None:
        self._part_count += 1
        if self._part_count > MAX_FORM_PARTS:
            raise UploadLimitExceeded("Too many multipart form parts")
        headers = {}
        for line in block.decode("utf-8", "replace").split("\r\n"):
            key, sep, value = line.partition(":")
            if sep:
                headers[key.strip().lower()] = value.strip()
        _, params = parse_options_header(headers.get("content-disposition", ""))
        self._part_name = params.get("name", "")
        self._part_filename = params.get("filename")
        self._part_content_type = headers.get("content-type")
        if self._part_filename is not None:
            self._file_part_count += 1
            if self._file_part_count > MAX_FILE_PARTS:
                raise UploadLimitExceeded("Too many multipart file parts")
            self._part_path = os.path.join(self._spool_dir, "upload-" + uuid4().hex)
            self._created_paths.append(self._part_path)
        else:
            self._part_value = bytearray()
        self._state = _BODY

    def _write_part(self, data: bytes) -> None:
        if self._part_filename is not None:
            assert self._part_path is not None
            with open(self._part_path, "ab") as part_file:
                part_file.write(data)
            return
        if len(self._part_value) + len(data) > MAX_FORM_MEMORY_BYTES:
            raise UploadLimitExceeded("Multipart form field is too large")
        if self._form_memory_bytes + len(data) > MAX_FORM_MEMORY_BYTES:
            raise UploadLimitExceeded("Multipart form fields are too large")
        self._part_value += data
        self._form_memory_bytes += len(data)

    def _finish_part(self) -> None:
        if self._part_filename is not None:
            assert self._part_path is not None
            if not os.path.exists(self._part_path):
                with open(self._part_path, "wb"):
                    pass
            upload = StreamedUpload(self._part_path, self._part_filename, self._part_name,
                                    self._part_content_type)
            self._files.add(self._part_name, upload)
        else:
            self._form.add(self._part_name, self._part_value.decode("utf-8", "replace"))
        self._part_value = bytearray()


def move_upload(upload: FileStorage, destination: str) -> None:
    # Renames a spooled upload into place; other uploads are copied by FileStorage.save
    if not isinstance(upload, StreamedUpload):
        upload.save(destination)
        return
    upload.stream.close()
    try:
        os.replace(upload.path, destination)
    except OSError as ex:
        if ex.errno != errno.EXDEV:
            raise
        # Spool and destination are on different filesystems, so the rename can't work
        shutil.copyfile(upload.path, destination)
        os.remove(upload.path)


class PreparsedFormRequest(Request):
    # Uses the form and files that the Tornado layer already parsed, instead of reading the body again
    def _load_form_data(self) -> None:
        parts = self.environ.get(PREPARSED_PARTS_KEY)
        if parts is None:
            return super()._load_form_data()
        form, files = parts
        self.__dict__.update(stream=io.BytesIO(), form=form, files=files)
