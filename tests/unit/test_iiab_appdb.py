import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/iiab_appdb.py"


def make_settings_db(path, columns, values):
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE settings (" + ", ".join(columns) + ")")
        connection.execute(
            "INSERT INTO settings VALUES (" + ", ".join("?" for _ in values) + ")",
            values,
        )
        connection.commit()
    finally:
        connection.close()


def run_configure(
    db, library="/library/calibre-web", logfile="/var/log/calibre-web/calibre-web.log"
):
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "configure",
            "--db",
            str(db),
            "--library",
            library,
            "--logfile",
            logfile,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_configure_points_existing_database_at_fixed_paths(tmp_path):
    db = tmp_path / "app.db"
    make_settings_db(
        db,
        [
            "config_calibre_dir",
            "config_logfile",
            "config_calibre_split",
            "config_calibre_split_dir",
            "config_square_covers",
        ],
        ["/old/library", "/old.log", 1, "/split", 0],
    )

    result = run_configure(db)

    assert result.returncode == 0
    assert result.stdout.splitlines() == ["/old/library", "/old.log", "split"]
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT config_calibre_dir, config_logfile, config_calibre_split, "
            "config_calibre_split_dir, config_square_covers FROM settings"
        ).fetchone()
    finally:
        connection.close()
    assert row == (
        "/library/calibre-web",
        "/var/log/calibre-web/calibre-web.log",
        0,
        None,
        0,
    )

    again = run_configure(db)

    assert again.returncode == 0
    assert again.stdout == ""


@pytest.mark.parametrize("library", [None, ""])
def test_configure_reports_a_newly_set_library_path(tmp_path, library):
    db = tmp_path / "app.db"
    make_settings_db(
        db,
        ["config_calibre_dir", "config_logfile", "config_calibre_web_title"],
        [library, "", "Keep this title"],
    )

    result = run_configure(db)

    assert result.returncode == 0
    assert result.stdout == "config_calibre_dir\n"
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT config_calibre_dir, config_logfile, config_calibre_web_title "
            "FROM settings"
        ).fetchone()
    finally:
        connection.close()
    assert row == ("/library/calibre-web", "", "Keep this title")


def test_configure_works_with_an_old_settings_schema(tmp_path):
    db = tmp_path / "app.db"
    make_settings_db(
        db,
        ["config_calibre_dir", "config_logfile"],
        ["/old/library", "/old.log"],
    )

    result = run_configure(db)

    assert result.returncode == 0
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT config_calibre_dir, config_logfile FROM settings"
        ).fetchone()
    finally:
        connection.close()
    assert row == (
        "/library/calibre-web",
        "/var/log/calibre-web/calibre-web.log",
    )
