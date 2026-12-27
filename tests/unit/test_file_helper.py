import mimetypes
import os
import zipfile
from io import BytesIO
from types import SimpleNamespace

import pytest

from cps import file_helper


def test_del_temp_dir_removes_old_files(tmp_path, monkeypatch):
    tmp_dir = tmp_path / "temp"
    tmp_dir.mkdir()
    old_file = tmp_dir / "old-upload"
    old_file.write_bytes(b"old")
    os.utime(old_file, (0, 0))
    monkeypatch.setattr(file_helper, "get_temp_dir", lambda: str(tmp_dir))

    file_helper.del_temp_dir()

    assert tmp_dir.exists()
    assert not old_file.exists()


def test_del_temp_dir_removes_old_files_from_previous_instances(tmp_path, monkeypatch):
    current_dir = tmp_path / "instance_current"
    previous_dir = tmp_path / "instance_previous"
    current_dir.mkdir()
    previous_dir.mkdir()
    old_file = previous_dir / "old-upload"
    old_file.write_bytes(b"old")
    os.utime(old_file, (0, 0))
    monkeypatch.setattr(file_helper, "get_temp_dir", lambda: str(current_dir))

    file_helper.del_temp_dir()

    assert not old_file.exists()


def test_uploads_always_use_tmpdir(monkeypatch, tmp_path):
    monkeypatch.setattr(file_helper, "get_temp_dir", lambda: str(tmp_path))

    assert file_helper.get_upload_spool_dir(1) == str(tmp_path)
    assert file_helper.get_upload_spool_dir(None) == str(tmp_path)


def test_validate_mime_type_only_reads_a_bounded_prefix(monkeypatch):
    payload = b"x" * (128 * 1024)

    class TrackingBuffer(BytesIO):
        def __init__(self, value):
            super().__init__(value)
            self.read_sizes = []

        def read(self, size=-1):
            self.read_sizes.append(size)
            return super().read(size)

    class FakeMagic:
        def from_buffer(self, value):
            assert value == b"x" * len(value)
            return "text/plain"

    buffer = TrackingBuffer(payload)
    monkeypatch.setattr(file_helper, "error", None)
    monkeypatch.setattr(file_helper, "magic", SimpleNamespace(Magic=lambda **_kwargs: FakeMagic()))

    assert file_helper.validate_mime_type(buffer, ["txt"])
    assert max(buffer.read_sizes) < len(payload)
    assert buffer.tell() == 0


def test_validate_mime_type_uses_spooled_file_path(monkeypatch, tmp_path):
    path = tmp_path / "upload.doc"
    path.write_bytes(b"document")

    class FakeMagic:
        def from_file(self, value):
            assert value == str(path)
            return "text/plain"

        def from_buffer(self, _value):
            raise AssertionError("spooled uploads should be checked by path")

    monkeypatch.setattr(file_helper, "error", None)
    monkeypatch.setattr(file_helper, "magic", SimpleNamespace(Magic=lambda **_kwargs: FakeMagic()))

    assert file_helper.validate_mime_type(SimpleNamespace(path=str(path)), ["txt"])


def test_validate_mime_type_keeps_epub_zip_fallback(monkeypatch):
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w") as epub:
        epub.writestr("mimetype", "application/epub+zip")
    archive.seek(0)
    monkeypatch.setattr(file_helper, "error", None)
    monkeypatch.setattr(
        file_helper,
        "magic",
        SimpleNamespace(Magic=lambda **_kwargs: SimpleNamespace(
            from_buffer=lambda _value: "application/zip",
        )),
    )

    assert file_helper.validate_mime_type(archive, ["epub"])
    assert archive.tell() == 0


def test_discard_failed_upload_keeps_files_outside_temp_dir(tmp_path, monkeypatch):
    from cps import editbooks

    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    library_file = tmp_path / "library" / "book.epub"
    library_file.parent.mkdir()
    library_file.write_bytes(b"book")
    monkeypatch.setattr(editbooks, "get_temp_dir", lambda: str(temp_dir))

    editbooks._discard_failed_upload(SimpleNamespace(file_path=str(library_file), cover=None))

    assert library_file.exists()


def test_discard_failed_upload_removes_files_from_temp_dir(tmp_path, monkeypatch):
    from cps import editbooks

    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    book = temp_dir / "book.epub"
    cover = temp_dir / "book.cover.jpg"
    book.write_bytes(b"book")
    cover.write_bytes(b"cover")
    monkeypatch.setattr(editbooks, "get_temp_dir", lambda: str(temp_dir))

    editbooks._discard_failed_upload(SimpleNamespace(file_path=str(book), cover=str(cover)))

    assert not book.exists()
    assert not cover.exists()


@pytest.mark.parametrize("table_says, file_says", [
    ("video/matroska", "video/x-matroska"),     # a recent table of types, and libmagic
    ("video/x-matroska", "video/x-matroska"),   # an older table
    ("video/x-matroska", "video/matroska"),
    ("video/matroska", "video/matroska"),
])
def test_validate_mime_type_accepts_matroska_under_either_name(monkeypatch, tmp_path, table_says, file_says):
    film = tmp_path / "film.mkv"
    film.write_bytes(b"a film")
    monkeypatch.setitem(mimetypes.types_map, ".mkv", table_says)
    monkeypatch.setattr(file_helper, "error", None)
    monkeypatch.setattr(file_helper, "magic", SimpleNamespace(Magic=lambda **_kwargs: SimpleNamespace(
        from_file=lambda _value: file_says)))

    assert file_helper.validate_mime_type(SimpleNamespace(path=str(film)), ["mkv"])


@pytest.mark.parametrize("extension, file_says", [("mkv", "video/x-matroska"), ("fb2", "text/xml"),
                                                  ("cbz", "application/zip"), ("cbr", "application/x-rar")])
def test_validate_mime_type_knows_these_types_where_the_table_of_types_does_not(monkeypatch, tmp_path, extension,
                                                                                file_says):
    upload = tmp_path / ("upload." + extension)
    upload.write_bytes(b"an upload")
    monkeypatch.delitem(mimetypes.types_map, "." + extension, raising=False)
    monkeypatch.setattr(file_helper, "error", None)
    monkeypatch.setattr(file_helper, "magic", SimpleNamespace(Magic=lambda **_kwargs: SimpleNamespace(
        from_file=lambda _value: file_says)))

    assert file_helper.validate_mime_type(SimpleNamespace(path=str(upload)), [extension])


def test_validate_mime_type_refuses_another_file_named_mkv(monkeypatch, tmp_path):
    note = tmp_path / "note.mkv"
    note.write_bytes(b"a note")
    monkeypatch.setitem(mimetypes.types_map, ".mkv", "video/matroska")
    monkeypatch.setattr(file_helper, "error", None)
    monkeypatch.setattr(file_helper, "magic", SimpleNamespace(Magic=lambda **_kwargs: SimpleNamespace(
        from_file=lambda _value: "text/plain")))

    assert not file_helper.validate_mime_type(SimpleNamespace(path=str(note)), ["mkv"])


def test_validate_mime_type_accepts_a_matroska_file_as_libmagic_reads_it(monkeypatch, tmp_path):
    if file_helper.error:
        pytest.skip("needs python-magic")
    # a table of types that gives the newer name, whatever this system's own says
    monkeypatch.setitem(mimetypes.types_map, ".mkv", "video/matroska")
    # how a Matroska file opens: the EBML mark, then the document type "matroska"
    film = tmp_path / "film.mkv"
    film.write_bytes(bytes.fromhex("1a45dfa3" "8b" "4282" "88") + b"matroska")

    assert file_helper.validate_mime_type(SimpleNamespace(path=str(film)), ["mkv"])
