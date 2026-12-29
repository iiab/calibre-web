from types import SimpleNamespace

from cps import admin, app


def test_database_configuration_ignores_posted_library_paths(tmp_path, monkeypatch):
    library = tmp_path / "library"
    library.mkdir()
    (library / "metadata.db").write_bytes(b"")
    saved = []
    config = SimpleNamespace(
        config_calibre_dir=str(library),
        config_calibre_split=False,
        config_calibre_split_dir=None,
        config_use_google_drive=False,
        db_configured=True,
        save=lambda: saved.append(True),
    )
    updated = []
    monkeypatch.setattr(admin, "config", config)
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
        "config_calibre_split": "on",
        "config_calibre_split_dir": str(tmp_path / "split"),
    }):
        result = admin._db_configuration_update_helper()

    assert result == (None, None)
    assert config.config_calibre_dir == str(library)
    assert config.config_calibre_split is False
    assert config.config_calibre_split_dir is None
    assert updated == [(config, str(library), str(tmp_path / "app.db"))]
    assert saved == [True]
