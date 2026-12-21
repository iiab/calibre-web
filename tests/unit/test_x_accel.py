import os

import pytest

from cps.x_accel import x_accel_path


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "calibre-web"
    book = root / "Author Name" / "Title"
    book.mkdir(parents=True)
    (book / "book.epub").write_bytes(b"epub")
    return root


def test_file_inside_library_maps_to_protected_stream_uri(library):
    file_path = library / "Author Name" / "Title" / "book.epub"

    assert x_accel_path(str(file_path), str(library)) == "/protected-stream/Author%20Name/Title/book.epub"


def test_file_outside_library_is_not_served_by_nginx(library, tmp_path):
    outside = tmp_path / "elsewhere" / "book.epub"
    outside.parent.mkdir()
    outside.write_bytes(b"epub")

    assert x_accel_path(str(outside), str(library)) is None


def test_sibling_directory_sharing_a_name_prefix_is_not_inside_library(library, tmp_path):
    sibling = tmp_path / "calibre-web-backup" / "book.epub"
    sibling.parent.mkdir()
    sibling.write_bytes(b"epub")

    assert x_accel_path(str(sibling), str(library)) is None


def test_symlink_pointing_outside_library_is_not_inside_library(library, tmp_path):
    target = tmp_path / "elsewhere" / "book.epub"
    target.parent.mkdir()
    target.write_bytes(b"epub")
    link = library / "Author Name" / "Title" / "linked.epub"
    os.symlink(target, link)

    assert x_accel_path(str(link), str(library)) is None
