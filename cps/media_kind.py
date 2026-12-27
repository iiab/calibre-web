# -*- coding: utf-8 -*-

#  This file is part of the Calibre-Web (https://github.com/janeczku/calibre-web)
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

"""The kind of a library item: a video, an audio file, an image or a book."""

from . import constants

KINDS = (
    ('video', constants.EXTENSIONS_VIDEO),
    ('audio', constants.EXTENSIONS_AUDIO),
    ('image', constants.EXTENSIONS_IMAGE),
)


def media_kind(book):
    """The first kind the item holds a file of, in the order video, audio, image.
    An item that holds none of them is a book."""
    held = {data.format.lower() for data in book.data}
    for kind, extensions in KINDS:
        if held & extensions:
            return kind
    return 'book'
