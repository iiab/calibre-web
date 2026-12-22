# -*- coding: utf-8 -*-

#  This file is part of the Calibre-Web (https://github.com/janeczku/calibre-web)
#    Copyright (C) 2023 OzzieIsaacs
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

from tempfile import gettempdir
import os
import shutil
import zipfile
import mimetypes
import hashlib
import time

from . import constants, logger

log = logger.create()

try:
    import magic
    error = None
except (ImportError, FileNotFoundError) as e:
    error = "Cannot import python-magic, checking uploaded file metadata will not work: {}".format(e)


def get_mimetype(ext):
    # overwrite some mimetypes for proper file detection
    mimes = {".fb2": "text/xml",
             ".cbz": "application/zip",
             ".cbr": "application/x-rar"
             }
    return mimes.get(ext, mimetypes.types_map[ext])


def _instance_key():
    from . import config
    instance_value = "{}|{}".format(config.config_calibre_dir or "", config.config_port or "")
    return hashlib.md5(instance_value.encode('utf-8')).hexdigest()[:12]  # nosec


def get_temp_dir():
    base_tmp_dir = os.path.join(gettempdir(), 'calibre_web')
    tmp_dir = os.path.join(base_tmp_dir, "instance_{}".format(_instance_key()))
    os.makedirs(tmp_dir, exist_ok=True)
    return tmp_dir


def _disk_dir(folder_name):
    # Persistent disk location for copies too large for tmpfs: next to the settings file
    from . import cli_param
    if not cli_param.settings_path:
        return None
    base = os.path.dirname(os.path.abspath(cli_param.settings_path))
    return os.path.join(base, folder_name, "instance_{}".format(_instance_key()))


def _ensure_disk_dir(folder_name):
    tmp_dir = _disk_dir(folder_name)
    if tmp_dir is None:
        return None
    os.makedirs(tmp_dir, exist_ok=True)
    return tmp_dir


def get_disk_temp_dir():
    return _ensure_disk_dir("calibre_web_metadata_export")


def get_disk_upload_dir():
    return _ensure_disk_dir("calibre_web_uploads")


def get_upload_spool_dir(size: int | None):
    # Same split as metadata edits: small uploads stay in the temp dir, larger ones go to disk
    if size is not None and size <= constants.UPLOAD_TMPFS_MAX_BYTES:
        return get_temp_dir()
    disk_dir = get_disk_upload_dir()
    if disk_dir is None:
        log.info('No disk location for a %s byte upload; spooling to the temp dir', size)
        return get_temp_dir()
    return disk_dir


# Files younger than this may still be in use by an upload or download
TEMP_FILE_MAX_AGE_SECONDS = 24 * 60 * 60
DISK_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
MIME_SNIFF_BYTES = 64 * 1024


def del_temp_dir():
    ram_dir = get_temp_dir()
    cutoff = time.time() - TEMP_FILE_MAX_AGE_SECONDS
    for name in os.listdir(ram_dir):
        path = os.path.join(ram_dir, name)
        try:
            if os.path.getmtime(path) >= cutoff:
                continue
            if os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
        except OSError as ex:
            log.warning('Failed to remove temp file %s: %s', path, ex)

    for disk_dir in (_disk_dir("calibre_web_metadata_export"), _disk_dir("calibre_web_uploads")):
        _remove_older_than(disk_dir, DISK_MAX_AGE_SECONDS)


def _remove_older_than(directory, max_age_seconds):
    if directory is None or not os.path.isdir(directory):
        return
    cutoff = time.time() - max_age_seconds
    for name in os.listdir(directory):
        path = os.path.join(directory, name)
        try:
            if os.path.getmtime(path) >= cutoff:
                continue
            if os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
        except OSError as ex:
            log.warning('Failed to remove disk temp file %s: %s', path, ex)


def validate_mime_type(file_buffer, allowed_extensions):
    if error:
        log.error(error)
        return False
    mime = magic.Magic(mime=True)
    allowed_mimetypes = list()
    for x in allowed_extensions:
        try:
            allowed_mimetypes.append(get_mimetype("." + x))
        except KeyError:
            log.error("Unkown mimetype for Extension: {}".format(x))
    file_path = getattr(file_buffer, "path", None)
    if file_path and os.path.isfile(file_path):
        tmp_mime_type = mime.from_file(file_path)
    else:
        tmp_mime_type = mime.from_buffer(file_buffer.read(MIME_SNIFF_BYTES))
        file_buffer.seek(0)
    if any(mime_type in tmp_mime_type for mime_type in allowed_mimetypes):
        return True
    # Some epubs show up as zip mimetypes
    elif "zip" in tmp_mime_type:
        try:
            with zipfile.ZipFile(file_buffer, 'r') as epub:
                if "mimetype" in epub.namelist():
                    return True
        except (OSError, ValueError, zipfile.BadZipFile, zipfile.LargeZipFile):
            pass
        finally:
            file_buffer.seek(0)
    log.error("Mimetype '{}' not found in allowed types".format(tmp_mime_type))
    return False
