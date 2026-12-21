import os
from typing import Optional
from urllib.parse import quote


def x_accel_path(file_path: str, library_root: str) -> Optional[str]:
    """Return the /protected-stream/ URI for file_path, or None if nginx's alias cannot reach it.

    Symlinks are resolved on both sides, so a link that points outside library_root is rejected.
    """
    real_root = os.path.realpath(library_root)
    real_file = os.path.realpath(file_path)
    try:
        relative = os.path.relpath(real_file, real_root)
    except ValueError:
        # e.g. the library is on another drive on Windows
        return None
    if relative in (os.curdir, os.pardir) or relative.startswith(os.pardir + os.sep):
        return None
    return "/protected-stream/" + quote(relative.replace(os.sep, "/"))
