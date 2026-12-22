import os
import time
import zipfile
from io import BytesIO
from types import SimpleNamespace

from cps import cli_param, config, constants, file_helper


def test_del_temp_dir_removes_ram_dir_and_only_old_disk_exports(tmp_path, monkeypatch):
    ram_dir = tmp_path / "ram"
    ram_dir.mkdir()
    old_ram_file = ram_dir / "old-upload"
    old_ram_file.write_bytes(b"old")
    os.utime(old_ram_file, (0, 0))
    monkeypatch.setattr(file_helper, "get_temp_dir", lambda: str(ram_dir))
    monkeypatch.setattr(cli_param, "settings_path", str(tmp_path / "app.db"))
    monkeypatch.setattr(config, "config_calibre_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(config, "config_port", 8083, raising=False)
    export_dir = file_helper.get_disk_temp_dir()
    old_export = os.path.join(export_dir, "old.epub")
    fresh_export = os.path.join(export_dir, "fresh.epub")
    old_export_dir = os.path.join(export_dir, "old-work")
    with open(old_export, "wb") as f:
        f.write(b"old")
    with open(fresh_export, "wb") as f:
        f.write(b"fresh")
    os.mkdir(old_export_dir)
    os.utime(old_export, (0, 0))
    os.utime(old_export_dir, (0, 0))

    file_helper.del_temp_dir()

    assert ram_dir.exists()
    assert not old_ram_file.exists()
    assert not os.path.exists(old_export)
    assert not os.path.exists(old_export_dir)
    assert os.path.exists(fresh_export)


def test_disk_export_dir_is_available_inside_source_tree(monkeypatch):
    monkeypatch.setattr(cli_param, "settings_path", os.path.join(constants.BASE_DIR, "app.db"))
    monkeypatch.setattr(config, "config_calibre_dir", os.path.join(constants.BASE_DIR, "library"), raising=False)
    monkeypatch.setattr(config, "config_port", 8083, raising=False)

    assert file_helper._disk_dir("calibre_web_metadata_export").startswith(constants.BASE_DIR)


def test_large_upload_spools_to_its_own_disk_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(cli_param, "settings_path", str(tmp_path / "app.db"))
    monkeypatch.setattr(config, "config_calibre_dir", str(tmp_path / "library"), raising=False)
    monkeypatch.setattr(config, "config_port", 8083, raising=False)

    spool = file_helper.get_upload_spool_dir(constants.UPLOAD_TMPFS_MAX_BYTES + 1)

    assert os.path.basename(os.path.dirname(spool)) == "calibre_web_uploads"


def test_unknown_upload_size_spools_to_its_own_disk_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(cli_param, "settings_path", str(tmp_path / "app.db"))
    monkeypatch.setattr(config, "config_calibre_dir", str(tmp_path / "library"), raising=False)
    monkeypatch.setattr(config, "config_port", 8083, raising=False)

    spool = file_helper.get_upload_spool_dir(None)

    assert os.path.basename(os.path.dirname(spool)) == "calibre_web_uploads"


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


def test_disk_upload_folder_is_cleared_after_a_week(monkeypatch, tmp_path):
    monkeypatch.setattr(cli_param, "settings_path", str(tmp_path / "app.db"))
    monkeypatch.setattr(config, "config_calibre_dir", str(tmp_path / "library"), raising=False)
    monkeypatch.setattr(config, "config_port", 8083, raising=False)
    upload_dir = file_helper.get_disk_upload_dir()
    six_days_old = os.path.join(upload_dir, "six_days.bin")
    eight_days_old = os.path.join(upload_dir, "eight_days.bin")
    for path, age_days in ((six_days_old, 6), (eight_days_old, 8)):
        with open(path, "wb") as f:
            f.write(b"x")
        old = time.time() - age_days * 24 * 60 * 60
        os.utime(path, (old, old))

    file_helper.del_temp_dir()

    assert os.path.exists(six_days_old)
    assert not os.path.exists(eight_days_old)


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


def test_discard_failed_upload_removes_files_from_disk_upload_dir(tmp_path, monkeypatch):
    from cps import editbooks

    temp_dir = tmp_path / "temp"
    upload_dir = tmp_path / "uploads"
    temp_dir.mkdir()
    upload_dir.mkdir()
    book = upload_dir / "book.epub"
    cover = upload_dir / "book.cover.jpg"
    book.write_bytes(b"book")
    cover.write_bytes(b"cover")
    monkeypatch.setattr(editbooks, "get_temp_dir", lambda: str(temp_dir))
    monkeypatch.setattr(editbooks, "get_disk_upload_dir", lambda: str(upload_dir))

    editbooks._discard_failed_upload(SimpleNamespace(file_path=str(book), cover=str(cover)))

    assert not book.exists()
    assert not cover.exists()
