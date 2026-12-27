import os
from types import SimpleNamespace

import pytest

import cps

cps.cli_param.gd_path = os.devnull

from cps import config, embed_helper, helper


def test_metadata_edit_is_skipped_for_audio_and_video(tmp_path, monkeypatch):
    monkeypatch.setattr(helper, "get_temp_dir", lambda: str(tmp_path))

    assert helper._metadata_edit_dir("mp4") is None
    assert helper._metadata_edit_dir("mp3") is None


def test_metadata_edits_use_tmpdir(monkeypatch, tmp_path):
    monkeypatch.setattr(helper, "get_temp_dir", lambda: str(tmp_path))

    assert helper._metadata_edit_dir("epub") == str(tmp_path)


def test_calibre_export_removes_partial_output_on_failure(tmp_path, monkeypatch):
    output = tmp_path / "export.epub"
    output.write_bytes(b"partial")
    monkeypatch.setattr(embed_helper, "uuid4", lambda: "export")
    monkeypatch.setattr(embed_helper, "get_calibre_binarypath", lambda binary: "calibredb")
    monkeypatch.setattr(config, "config_calibre_split", False, raising=False)
    monkeypatch.setattr(config, "get_book_path", lambda: str(tmp_path))
    monkeypatch.setattr(embed_helper, "run_calibredb", lambda *args: (1, None, "failed"))

    result = embed_helper.do_calibre_export(1, "epub", str(tmp_path))

    assert result[0] is None
    assert not output.exists()


def test_kepubify_removes_partial_output_on_failure(tmp_path, monkeypatch):
    output = tmp_path / "export.kepub"
    query = SimpleNamespace(
        filter=lambda *args: query,
        order_by=lambda *args: query,
        all=list,
    )
    monkeypatch.setattr(
        helper,
        "calibre_db",
        SimpleNamespace(session=SimpleNamespace(query=lambda *args: query)),
    )
    monkeypatch.setattr(helper, "get_content_opf", lambda path: ("tree", "content.opf"))
    monkeypatch.setattr(helper, "create_new_metadata_backup", lambda *args, **kwargs: "package")
    monkeypatch.setattr(helper, "replace_metadata", lambda *args: "content")
    monkeypatch.setattr(helper, "current_user", SimpleNamespace(locale="en"))
    monkeypatch.setattr(helper, "uuid4", lambda: "export")

    def fail_after_partial_write(*args):
        output.write_bytes(b"partial")
        raise RuntimeError("invalid epub")

    monkeypatch.setattr(helper, "updateEpub", fail_after_partial_write)

    with pytest.raises(RuntimeError):
        helper.do_kepubify_metadata_replace(SimpleNamespace(), "book.epub", str(tmp_path))

    assert not output.exists()


def test_google_drive_audio_is_streamed_without_local_copy(tmp_path, monkeypatch):
    book = SimpleNamespace(path="author", id=1)
    data = SimpleNamespace(name="book", uncompressed_size=1)
    drive_file = SimpleNamespace(metadata={})
    streamed = SimpleNamespace(headers={})

    monkeypatch.setattr(config, "config_use_google_drive", True, raising=False)
    monkeypatch.setattr(config, "config_calibre_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(config, "config_embed_metadata", True, raising=False)
    monkeypatch.setattr(config, "config_binariesdir", "calibre", raising=False)
    monkeypatch.setattr(helper.gd, "getFileFromEbooksFolder", lambda *args: drive_file)
    monkeypatch.setattr(
        helper.gd,
        "downloadFile",
        lambda *args: (_ for _ in ()).throw(AssertionError),
    )
    monkeypatch.setattr(helper.gd, "do_gdrive_download", lambda *args: streamed)

    result = helper.do_download_file(book, "mp3", None, data, {})

    assert result is streamed


def test_google_drive_metadata_download_stages_outside_library(tmp_path, monkeypatch):
    from flask import g

    from cps import app

    library_dir = tmp_path / "library"
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    book = SimpleNamespace(path="author/title (1)", id=1)
    data = SimpleNamespace(name="book")
    drive_file = SimpleNamespace()

    monkeypatch.setattr(config, "config_use_google_drive", True, raising=False)
    monkeypatch.setattr(config, "config_calibre_dir", str(library_dir), raising=False)
    monkeypatch.setattr(config, "config_embed_metadata", True, raising=False)
    monkeypatch.setattr(config, "config_binariesdir", "calibre", raising=False)
    monkeypatch.setattr(helper, "get_temp_dir", lambda: str(temp_dir))
    monkeypatch.setattr(helper.gd, "getFileFromEbooksFolder", lambda *args: drive_file)

    def download_file(_path, _filename, output):
        with open(output, "wb") as file:
            file.write(b"book bytes")

    monkeypatch.setattr(helper.gd, "downloadFile", download_file)
    monkeypatch.setattr(helper, "_apply_metadata_edit", lambda *args: (None, None))

    with app.test_request_context():
        g._login_user = SimpleNamespace(name="test")
        response = helper.do_download_file(book, "epub", None, data, {})
        body = b"".join(response.response)
        response.close()

    assert body == b"book bytes"
    assert list(library_dir.rglob("*")) == []


def test_staged_copy_is_removed_when_the_response_body_is_closed(tmp_path):
    from functools import partial

    from flask import Flask, make_response, send_from_directory
    from werkzeug.wsgi import ClosingIterator

    staged = tmp_path / "staged.epub"
    staged.write_bytes(b"book bytes")
    app = Flask(__name__)
    with app.test_request_context():
        response = make_response(send_from_directory(str(tmp_path), "staged.epub"))
        response.response = ClosingIterator(response.response, [partial(helper._remove_staged_files, [str(staged)])])
        body = b"".join(response.response)
        response.close()

    assert body == b"book bytes"
    assert not staged.exists()
