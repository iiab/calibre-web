import os
import zipfile
from io import BytesIO
from types import SimpleNamespace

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
