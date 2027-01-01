import logging
import threading
from types import SimpleNamespace

from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from sqlalchemy.orm import scoped_session, sessionmaker

from cps import app, cli_param, config_sql


def test_setting_saved_from_another_thread_can_be_reloaded(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_param, "logpath", str(tmp_path / "calibre-web.log"))
    engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    config_sql._Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    session.add(config_sql._Settings())
    session.commit()

    cfg = config_sql.ConfigSQL()
    cfg._session = session
    cfg._fernet = Fernet(Fernet.generate_key())
    cfg.cli = SimpleNamespace()
    cfg.load()

    def save_from_request_thread():
        cfg.config_calibre_uuid = "saved-from-request"
        cfg.save()

    worker = threading.Thread(target=save_from_request_thread)
    worker.start()
    worker.join()

    cfg.load()

    assert cfg.config_calibre_uuid == "saved-from-request"


def test_new_configuration_uses_the_fixed_library_path(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_param, "logpath", str(tmp_path / "calibre-web.log"))
    engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    config_sql._Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    session.add(config_sql._Settings())
    session.commit()

    cfg = config_sql.ConfigSQL()
    cfg._session = session
    cfg._fernet = Fernet(Fernet.generate_key())
    cfg.cli = SimpleNamespace()
    cfg.load()

    assert cfg.config_calibre_dir == "/library/calibre-web"


def test_startup_warns_when_separate_book_folders_were_used(tmp_path, monkeypatch, caplog):
    log_path = str(tmp_path / "calibre-web.log")
    monkeypatch.setattr(cli_param, "logpath", log_path)
    monkeypatch.setattr(config_sql.logger, "setup", lambda *args, **kwargs: log_path)
    monkeypatch.setattr(config_sql, "autodetect_calibre_binaries", lambda: "/opt/calibre/")
    monkeypatch.setattr(config_sql, "autodetect_converter_binary",
                        lambda path: "/opt/calibre/ebook-convert")
    monkeypatch.setattr(config_sql, "autodetect_kepubify_binary", lambda: "")
    monkeypatch.setattr(config_sql, "autodetect_unrar_binary", lambda: "")
    engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    config_sql._Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE settings ADD COLUMN config_calibre_split BOOLEAN DEFAULT 0"))
        connection.execute(text("INSERT INTO settings (config_calibre_dir, config_calibre_split) "
                                "VALUES ('/srv/library', 1)"))
    session = scoped_session(sessionmaker(bind=engine))
    cfg = config_sql.ConfigSQL()
    cfg.cli = SimpleNamespace()
    caplog.set_level(logging.WARNING)

    cfg.init_config(session, Fernet.generate_key(), SimpleNamespace())

    assert "Separate book folders (config_calibre_split) are no longer supported" in caplog.text
    assert "/srv/library" in caplog.text


def test_starting_with_another_library_deletes_nothing(monkeypatch, caplog):
    from cps import ub

    calls = []

    class FakeSession:
        def query(self, _model):
            return self

        def one_or_none(self):
            return SimpleNamespace(uuid="new-library")

    class FakeCalibreDB:
        @property
        def session(self):
            return FakeSession()

    cfg = config_sql.ConfigSQL()
    cfg.config_calibre_dir = "/library/calibre-web"
    cfg.config_calibre_uuid = "old-library"
    cfg.save = lambda: calls.append("saved")
    monkeypatch.setattr(ub, "clear_user_data_for_new_library", lambda config: calls.append(config))
    caplog.set_level(logging.WARNING)
    with app.app_context():
        cfg.store_calibre_uuid(FakeCalibreDB(), object(), at_startup=True)

    assert calls == []
    assert cfg.config_calibre_uuid == "old-library"
    assert "Nothing was deleted" in caplog.text


def test_store_calibre_uuid_uses_an_application_context():
    class FakeSession:
        def query(self, _model):
            return self

        def one_or_none(self):
            return SimpleNamespace(uuid="stored")

    class FakeCalibreDB:
        @property
        def session(self):
            from flask import g
            g.get("calibre_session")
            return FakeSession()

    cfg = config_sql.ConfigSQL()
    cfg.config_calibre_uuid = "stored"
    cfg.store_calibre_uuid(FakeCalibreDB(), object())


def test_store_calibre_uuid_reuses_an_existing_application_context():
    from flask import g

    class FakeSession:
        def query(self, _model):
            return self

        def one_or_none(self):
            return SimpleNamespace(uuid="stored")

    class FakeCalibreDB:
        @property
        def session(self):
            assert g._get_current_object() is outer_g
            return FakeSession()

    cfg = config_sql.ConfigSQL()
    cfg.config_calibre_uuid = "stored"
    with app.app_context():
        outer_g = g._get_current_object()
        cfg.store_calibre_uuid(FakeCalibreDB(), object())
