# -*- coding: utf-8 -*-

from sqlalchemy.sql.expression import or_

from . import constants

MEDIA_EXTENSIONS = {
    "video": constants.EXTENSIONS_VIDEO,
    "audio": constants.EXTENSIONS_AUDIO,
    "image": constants.EXTENSIONS_IMAGE,
}


def get_media_db_filter(db, media_type):
    """The items that hold a file of this kind, so an item with a video and a PDF is a video and a book.
    Every other file makes a book, and an item without a file is one too."""
    if media_type == "book":
        media = sorted(ext.upper() for extensions in MEDIA_EXTENSIONS.values() for ext in extensions)
        return or_(db.Books.data.any(~db.Data.format.in_(media)), ~db.Books.data.any())
    return db.Books.data.any(db.Data.format.in_(sorted(ext.upper() for ext in MEDIA_EXTENSIONS[media_type])))
