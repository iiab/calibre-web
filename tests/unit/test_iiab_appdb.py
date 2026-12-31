import importlib.util
import sqlite3
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/iiab_appdb.py"


def load_script():
    spec = importlib.util.spec_from_file_location("iiab_appdb", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_settings_db(path, values):
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE settings (config_calibre_dir, config_logfile, config_calibre_web_title)"
        )
        connection.execute(
            "INSERT INTO settings VALUES (?, ?, ?)",
            values,
        )
        connection.commit()
    finally:
        connection.close()


def test_configure_database_sets_paths(tmp_path):
    db = tmp_path / "app.db"
    make_settings_db(db, ("/old/library", "", "Keep this title"))
    library = "/library/calibre-web"
    logfile = "/var/log/calibre-web/calibre-web.log"

    changed = load_script().configure_database(db, library, logfile)

    assert changed == ["/old/library", "config_logfile"]
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT config_calibre_dir, config_logfile, config_calibre_web_title "
            "FROM settings"
        ).fetchone()
    finally:
        connection.close()

    assert row == (library, logfile, "Keep this title")


def test_configure_database_uses_custom_content_base(tmp_path):
    db = tmp_path / "app.db"
    make_settings_db(db, ("/library/calibre-web", "/var/log/calibre-web/calibre-web.log", "Title"))
    library = "/srv/iiab/library/calibre-web"
    logfile = "/srv/iiab/log/calibre-web.log"

    changed = load_script().configure_database(db, library, logfile)

    assert changed == [
        "/library/calibre-web",
        "/var/log/calibre-web/calibre-web.log",
    ]
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT config_calibre_dir, config_logfile FROM settings"
        ).fetchone()
    finally:
        connection.close()
    assert row == (library, logfile)


def test_apply_iiab_settings_uses_fixed_paths_and_preserves_other_settings(tmp_path):
    db = tmp_path / "app.db"
    connection = sqlite3.connect(db)
    try:
        connection.execute(
            "CREATE TABLE settings ("
            "config_calibre_dir, config_logfile, config_binariesdir, "
            "config_converterpath, config_square_covers, config_calibre_web_title)"
        )
        connection.execute(
            "INSERT INTO settings VALUES (?, ?, ?, ?, ?, ?)",
            ("/old/library", "/old.log", "/old/bin", "/old/converter", 0, "Keep this title"),
        )
        connection.commit()
    finally:
        connection.close()

    load_script().apply_iiab_settings(db)

    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT config_calibre_dir, config_logfile, config_binariesdir, "
            "config_converterpath, config_square_covers, config_calibre_web_title "
            "FROM settings"
        ).fetchone()
    finally:
        connection.close()

    assert row == (
        "/library/calibre-web",
        "/var/log/calibre-web/calibre-web.log",
        "/usr/bin",
        "/usr/bin/ebook-convert",
        1,
        "Keep this title",
    )
