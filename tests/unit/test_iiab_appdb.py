import importlib.util
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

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

    assert changed == [
        f"WARNING: Calibre-Web now uses the library in {library}, instead of /old/library",
        f"Log file: {logfile}, instead of (none)",
    ]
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
        f"WARNING: Calibre-Web now uses the library in {library}, instead of /library/calibre-web",
        f"Log file: {logfile}, instead of /var/log/calibre-web/calibre-web.log",
    ]
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT config_calibre_dir, config_logfile FROM settings"
        ).fetchone()
    finally:
        connection.close()
    assert row == (library, logfile)


@pytest.mark.parametrize("library", ["", "relative/library", "metadata.db"])
def test_configure_database_rejects_relative_library_paths(tmp_path, library):
    db = tmp_path / "app.db"
    make_settings_db(db, ("/old/library", "", "Title"))

    with pytest.raises(RuntimeError, match="absolute path"):
        load_script().configure_database(db, library, "/var/log/calibre-web/calibre-web.log")

    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT config_calibre_dir, config_logfile FROM settings"
        ).fetchone()
    finally:
        connection.close()
    assert row == ("/old/library", "")


def test_configure_database_accepts_a_metadata_db_path(tmp_path):
    db = tmp_path / "app.db"
    make_settings_db(db, ("/old/library", "", "Title"))

    changed = load_script().configure_database(
        db, "/srv/iiab/library/calibre-web/metadata.db", "/var/log/calibre-web/calibre-web.log"
    )

    assert changed == [
        "WARNING: Calibre-Web now uses the library in /srv/iiab/library/calibre-web, instead of /old/library",
        "Log file: /var/log/calibre-web/calibre-web.log, instead of (none)",
    ]
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT config_calibre_dir, config_logfile FROM settings"
        ).fetchone()
    finally:
        connection.close()
    assert row == ("/srv/iiab/library/calibre-web", "/var/log/calibre-web/calibre-web.log")


def test_configure_database_rejects_a_database_without_settings(tmp_path):
    db = tmp_path / "app.db"
    connection = sqlite3.connect(db)
    try:
        connection.execute("CREATE TABLE settings (config_calibre_dir, config_logfile)")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match="No settings row"):
        load_script().configure_database(db, "/library/calibre-web", "/var/log/calibre-web/calibre-web.log")


def test_clear_sessions_removes_bundled_key_and_logins(tmp_path):
    db = tmp_path / "app.db"
    make_settings_db(db, ("/library/calibre-web", "", "Keep this title"))
    connection = sqlite3.connect(db)
    try:
        connection.execute("CREATE TABLE flask_settings (id INTEGER PRIMARY KEY, flask_session_key BLOB)")
        connection.execute("INSERT INTO flask_settings VALUES (1, x'00')")
        connection.execute(
            "CREATE TABLE user_session (id INTEGER PRIMARY KEY, user_id INTEGER, session_key TEXT)"
        )
        connection.execute("INSERT INTO user_session VALUES (1, 1, 'session')")
        connection.commit()
    finally:
        connection.close()

    load_script().clear_sessions(db)

    connection = sqlite3.connect(db)
    try:
        assert connection.execute("SELECT count(*) FROM flask_settings").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM user_session").fetchone() == (0,)
        assert connection.execute(
            "SELECT config_calibre_web_title FROM settings"
        ).fetchone() == ("Keep this title",)
    finally:
        connection.close()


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
        None,
        None,
        1,
        "Keep this title",
    )


def test_configure_database_updates_port_and_removes_obsolete_settings(tmp_path, monkeypatch):
    script = load_script()
    monkeypatch.setattr(script, "find_calibre_dir", lambda: "")
    db = tmp_path / "app.db"
    public_key = bytes.fromhex(
        "d6ed85d2537afce4d7de7af945478f46ddccbb9b500a109955f0866ce044b9ce"
    )
    connection = sqlite3.connect(db)
    try:
        connection.execute(
            "CREATE TABLE settings ("
            "config_calibre_dir, config_logfile, config_port, config_binariesdir, "
            "config_converterpath, config_calibre_split, config_calibre_split_dir)"
        )
        connection.execute(
            "INSERT INTO settings VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "/library/calibre-web",
                "/var/log/calibre-web/calibre-web.log",
                8083,
                "/nonexistent/calibre",
                "/nonexistent/calibre/ebook-convert",
                1,
                "/old/split",
            ),
        )
        connection.execute("CREATE TABLE flask_settings (id INTEGER PRIMARY KEY, flask_session_key BLOB)")
        connection.execute("INSERT INTO flask_settings VALUES (1, ?)", (public_key,))
        connection.execute(
            "CREATE TABLE user_session (id INTEGER PRIMARY KEY, user_id INTEGER, session_key TEXT)"
        )
        connection.execute("INSERT INTO user_session VALUES (1, 1, 'session')")
        connection.commit()
    finally:
        connection.close()

    changed = script.configure_database(
        db,
        "/library/calibre-web",
        "/var/log/calibre-web/calibre-web.log",
        port=8090,
    )

    assert changed == [
        "WARNING: Calibre-Web now looks for book files in /library/calibre-web, instead of /old/split",
        "Port: 8090",
        "Calibre's programs are not in /nonexistent/calibre: setting cleared",
        "Public session signing key removed: everyone needs to log in again",
    ]
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT config_port, config_binariesdir, config_converterpath, "
            "config_calibre_split, config_calibre_split_dir FROM settings"
        ).fetchone()
        assert row == (8090, None, None, 0, None)
        assert connection.execute("SELECT count(*) FROM flask_settings").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM user_session").fetchone() == (0,)
    finally:
        connection.close()


def test_configure_database_rejects_invalid_port(tmp_path):
    db = tmp_path / "app.db"
    make_settings_db(db, ("/old/library", "", "Title"))

    with pytest.raises(RuntimeError, match="Port must be between"):
        load_script().configure_database(
            db, "/library/calibre-web", "/var/log/calibre-web/calibre-web.log", port=70000
        )


def test_configure_database_autodetects_valid_calibre_binaries(tmp_path, monkeypatch):
    script = load_script()
    bin_dir = tmp_path / "calibre"
    bin_dir.mkdir()
    for name in ("ebook-convert", "calibredb"):
        binary = bin_dir / name
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
    monkeypatch.setattr(script, "find_calibre_dir", lambda: str(bin_dir))
    db = tmp_path / "app.db"
    connection = sqlite3.connect(db)
    try:
        connection.execute(
            "CREATE TABLE settings (config_calibre_dir, config_logfile, "
            "config_binariesdir, config_converterpath)"
        )
        connection.execute(
            "INSERT INTO settings VALUES (?, ?, '', '')",
            ("/library/calibre-web", "/var/log/calibre-web/calibre-web.log"),
        )
        connection.commit()
    finally:
        connection.close()

    changed = script.configure_database(
        db, "/library/calibre-web", "/var/log/calibre-web/calibre-web.log"
    )

    assert changed == [f"Calibre's programs found in {bin_dir}"]
    connection = sqlite3.connect(db)
    try:
        assert connection.execute(
            "SELECT config_binariesdir, config_converterpath FROM settings"
        ).fetchone() == (str(bin_dir), str(bin_dir / "ebook-convert"))
    finally:
        connection.close()


def test_configure_database_leaves_binaries_empty_when_calibre_is_missing(tmp_path, monkeypatch):
    script = load_script()
    monkeypatch.setattr(script, "find_calibre_dir", lambda: "")
    db = tmp_path / "app.db"
    connection = sqlite3.connect(db)
    try:
        connection.execute(
            "CREATE TABLE settings (config_calibre_dir, config_logfile, "
            "config_binariesdir, config_converterpath)"
        )
        connection.execute(
            "INSERT INTO settings VALUES (?, ?, '', '')",
            ("/library/calibre-web", "/var/log/calibre-web/calibre-web.log"),
        )
        connection.commit()
    finally:
        connection.close()

    changed = script.configure_database(
        db, "/library/calibre-web", "/var/log/calibre-web/calibre-web.log"
    )

    assert changed == []
    connection = sqlite3.connect(db)
    try:
        assert connection.execute(
            "SELECT config_binariesdir, config_converterpath FROM settings"
        ).fetchone() == ("", "")
    finally:
        connection.close()


def test_configure_reports_a_damaged_database_without_a_traceback(tmp_path):
    db = tmp_path / "app.db"
    db.write_bytes(b"not a database")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "configure", "--db", str(db)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert result.stderr.startswith("error: ")
    assert "Traceback" not in result.stderr
