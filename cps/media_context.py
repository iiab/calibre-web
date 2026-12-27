# -*- coding: utf-8 -*-

from . import constants


def get_media_extensions(media_type):
    media_type = (media_type or "all").lower()
    if media_type == "video":
        return constants.EXTENSIONS_VIDEO
    if media_type == "audio":
        return constants.EXTENSIONS_AUDIO
    if media_type == "image":
        return constants.EXTENSIONS_IMAGE
    if media_type == "book":
        return constants.EXTENSIONS_BOOK
    return set()


def get_media_db_filter(db, media_type):
    media_type = (media_type or "all").lower()
    if media_type == "all":
        return True
    exts = {ext.upper() for ext in get_media_extensions(media_type)}
    return db.Books.data.any(db.Data.format.in_(exts))
