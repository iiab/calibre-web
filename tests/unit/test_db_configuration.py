import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from cps import admin, app, db

SAMPLE = Path(__file__).resolve().parents[2] / "defaults/metadata.db"


def test_database_change_is_reported_against_the_stored_uuid(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    shutil.copy(SAMPLE, library)

    assert admin.calibre_db.check_valid_db(
        str(library), str(tmp_path / "app.db"), "a9f17a28-22bd-4901-949c-eb8fdd29f0b9"
    ) == (True, False)
    assert admin.calibre_db.check_valid_db(str(library), str(tmp_path / "app.db"), "another-uuid") == (True, True)


@pytest.mark.parametrize("damaged", [False, True])
def test_database_configuration_ignores_posted_library_paths(tmp_path, monkeypatch, damaged):
    library = tmp_path / "library"
    library.mkdir()
    shutil.copy(SAMPLE, library)
    if damaged:
        (library / "metadata.db").write_bytes(b"")
    saved = []
    config = SimpleNamespace(
        config_calibre_dir=str(library),
        config_calibre_uuid="a9f17a28-22bd-4901-949c-eb8fdd29f0b9",  # as in the sample
        config_use_google_drive=False,
        db_configured=True,
        save=lambda: saved.append(True),
    )
    updated = []
    monkeypatch.setattr(admin, "config", config)
    monkeypatch.setattr(admin, "_", lambda text, **values: text % values)
    monkeypatch.setattr(admin, "ub", SimpleNamespace(
        app_DB_path=str(tmp_path / "app.db"),
        session=SimpleNamespace(rollback=lambda: None),
    ))
    monkeypatch.setattr(admin, "_configuration_gdrive_helper", lambda form: None)
    monkeypatch.setattr(admin, "_db_configuration_result",
                        lambda error=None, gdrive_error=None: (error, gdrive_error))
    monkeypatch.setattr(admin.calibre_db, "update_config",
                        lambda cfg, library_dir, app_db: updated.append((cfg, library_dir, app_db)))

    with app.test_request_context("/admin/dbconfig", method="POST", data={
        "config_calibre_dir": str(tmp_path / "elsewhere"),
    }):
        result = admin._db_configuration_update_helper()

    assert config.config_calibre_dir == str(library)
    if damaged:
        assert str(library / "metadata.db") in str(result[0])
        assert not saved
        return
    assert result == (None, None)
    assert updated == [(config, str(library), str(tmp_path / "app.db"))]
    assert saved == [True]


def test_replacing_the_library_clears_data_from_the_old_one(tmp_path, monkeypatch):
    queries = []
    commits = []
    thumbnails = []
    setup_calls = []
    stored = []
    saved = []
    updated = []

    class FakeQuery:
        def __init__(self, model):
            self.model = model

        def delete(self):
            queries.append(self.model)
            return 0

    class FakeSession:
        def query(self, model):
            return FakeQuery(model)

        def rollback(self):
            pass

    library = tmp_path / "library"
    library.mkdir()
    shutil.copy(SAMPLE, library)
    config = SimpleNamespace(
        config_calibre_dir=str(library),
        config_calibre_uuid="old-uuid",
        config_use_google_drive=False,
        db_configured=True,
        config_restricted_column=3,
        config_denied_tags="denied",
        config_allowed_tags="allowed",
        config_columns_to_ignore="ignore",
        config_denied_column_value="denied value",
        config_allowed_column_value="allowed value",
        config_read_column=4,
        store_calibre_uuid=lambda *args: stored.append(args),
        save=lambda: saved.append(True),
    )
    monkeypatch.setattr(admin, "config", config)
    monkeypatch.setattr(admin, "_", lambda text, **values: text % values)
    monkeypatch.setattr(admin.ub, "app_DB_path", str(tmp_path / "app.db"))
    monkeypatch.setattr(admin.ub, "session", FakeSession())
    monkeypatch.setattr(admin.ub, "session_commit", lambda: commits.append(True))
    monkeypatch.setattr(admin, "calibre_db", SimpleNamespace(
        check_valid_db=lambda *args: (True, True),
        setup_db=lambda *args: setup_calls.append(args),
        update_config=lambda cfg, library_dir, app_db: updated.append((cfg, library_dir, app_db)),
    ))
    monkeypatch.setattr(admin.helper, "delete_thumbnail_cache", lambda: thumbnails.append(True))
    monkeypatch.setattr(admin, "_configuration_gdrive_helper", lambda form: None)
    monkeypatch.setattr(admin, "_db_configuration_result",
                        lambda error=None, gdrive_error=None: (error, gdrive_error))

    with app.test_request_context("/admin/dbconfig", method="POST", data={
        "config_calibre_dir": str(tmp_path / "elsewhere"),
    }):
        result = admin._db_configuration_update_helper()

    assert result == (None, None)
    assert queries == [admin.ub.Downloads, admin.ub.ArchivedBook, admin.ub.ReadBook,
                       admin.ub.BookShelf, admin.ub.Bookmark, admin.ub.ContentComments,
                       admin.ub.ContentRatings, admin.ub.KoboBookmark, admin.ub.KoboStatistics,
                       admin.ub.KoboReadingState, admin.ub.KoboSyncedBooks]
    assert commits == [True]
    assert thumbnails == [True]
    assert (config.config_restricted_column, config.config_denied_tags, config.config_allowed_tags,
            config.config_columns_to_ignore, config.config_denied_column_value,
            config.config_allowed_column_value, config.config_read_column) == (0, "", "", "", "", "", 0)
    assert setup_calls == [(str(library), str(tmp_path / "app.db"))]
    assert len(stored) == 1
    assert stored[0][0] is admin.calibre_db
    assert stored[0][1] is db.Library_Id
    assert updated == [(config, str(library), str(tmp_path / "app.db"))]
    assert saved == [True]
