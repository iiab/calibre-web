#!/usr/bin/env python3
"""Manage IIAB's bundled Calibre-Web app.db files.

`refresh-default` applies Calibre-Web's database migrations to defaults/app.db,
reapplies IIAB's default settings and clears bundled session data. `configure`
points an installed app.db at the given IIAB library, log file and port, and
clears obsolete or invalid settings.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = REPO_ROOT / "defaults/app.db"
DEFAULT_LIBRARY = "/library/calibre-web"
DEFAULT_LOGFILE = "/var/log/calibre-web/calibre-web.log"

IIAB_SETTINGS: dict[str, int | str | None] = {
    "config_calibre_dir": DEFAULT_LIBRARY,
    "config_logfile": DEFAULT_LOGFILE,
    "config_binariesdir": None,
    "config_converterpath": None,
    "config_square_covers": 1,
}


def migrate_database(db: Path) -> None:
    """Run Calibre-Web's own database migrations against db."""
    sys.path.insert(0, str(REPO_ROOT))
    from cryptography.fernet import Fernet

    config_sql = importlib.import_module("cps.config_sql")
    ub = importlib.import_module("cps.ub")
    ub.init_db(str(db))
    config_sql.load_configuration(ub.session, Fernet.generate_key())


def apply_iiab_settings(db: Path) -> None:
    """Set IIAB's default settings in the bundled app.db."""
    assignments = ", ".join(f"{column} = ?" for column in IIAB_SETTINGS)
    connection = sqlite3.connect(db)
    try:
        result = connection.execute(
            f"UPDATE settings SET {assignments}", tuple(IIAB_SETTINGS.values())
        )
        if result.rowcount != 1:
            raise RuntimeError(f"Expected one settings row, updated {result.rowcount}")
        connection.commit()
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        if integrity != ("ok",):
            raise RuntimeError(f"SQLite integrity check failed: {integrity}")
    finally:
        connection.close()


def clear_sessions(db: Path) -> None:
    """Remove the session key and logins, so that each install creates its own key."""
    connection = sqlite3.connect(db)
    try:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        # Without WHERE, SQLite rewrites even an empty table, and --check would always see a change
        for table in ("flask_settings", "user_session"):
            if table in tables:
                connection.execute(f"DELETE FROM {table} WHERE id IS NOT NULL")
        connection.commit()
    finally:
        connection.close()


PUBLIC_SESSION_KEY_SHA256 = (
    "bae9b1444fd5b18f9f19b2c53ab89758fef02698ab0180980a586486d591928e"
)
CALIBRE_BINARIES = ("ebook-convert", "calibredb")


def has_calibre_binaries(directory: str) -> bool:
    if not directory:
        return False
    return all(
        os.path.isfile(path) and os.access(path, os.X_OK)
        for path in (os.path.join(directory, name) for name in CALIBRE_BINARIES)
    )


def find_calibre_dir() -> str:
    candidates = ["/usr/bin", "/opt/calibre"]
    for name in CALIBRE_BINARIES:
        found = shutil.which(name)
        if found:
            candidates.append(os.path.dirname(found))
    for directory in dict.fromkeys(candidates):
        if has_calibre_binaries(directory):
            return directory
    return ""


def configure_database(
    db: Path, library: str, logfile: str, port: int | None = None
) -> list[str]:
    """Point an app.db at IIAB's fixed paths and remove obsolete settings."""
    if not db.is_file():
        raise RuntimeError(f"Database not found: {db}")
    library = library.removesuffix("/metadata.db")
    if not os.path.isabs(library):
        raise RuntimeError(f"Library must be an absolute path: {library!r}")
    if port is not None and not 0 < port < 65536:
        raise RuntimeError(f"Port must be between 1 and 65535: {port!r}")
    connection = sqlite3.connect(db)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(settings)")
        }
        select = ["config_calibre_dir", "config_logfile"]
        optional = [
            "config_port",
            "config_binariesdir",
            "config_converterpath",
            "config_calibre_split",
            "config_calibre_split_dir",
        ]
        select.extend(column for column in optional if column in columns)
        old = connection.execute(
            "SELECT " + ", ".join(select) + " FROM settings LIMIT 1"
        ).fetchone()
        if not old:
            raise RuntimeError(f"No settings row in {db}: start Calibre-Web once first")
        values = dict(zip(select, old))
        changed = []
        if values["config_calibre_dir"] != library:
            connection.execute("UPDATE settings SET config_calibre_dir = ?", (library,))
            changed.append(
                f"WARNING: Calibre-Web now uses the library in {library}, "
                f"instead of {values['config_calibre_dir'] or '(none)'}"
            )
        if values["config_logfile"] != logfile:
            connection.execute("UPDATE settings SET config_logfile = ?", (logfile,))
            changed.append(
                f"Log file: {logfile}, instead of {values['config_logfile'] or '(none)'}"
            )
        if "config_calibre_split" in values and (
            values["config_calibre_split"] or values["config_calibre_split_dir"]
        ):
            connection.execute(
                "UPDATE settings SET config_calibre_split = 0, config_calibre_split_dir = NULL"
            )
            if values["config_calibre_split_dir"]:
                changed.append(
                    f"WARNING: Calibre-Web now looks for book files in {library}, "
                    f"instead of {values['config_calibre_split_dir']}"
                )
            else:
                changed.append(
                    "WARNING: Separate book files are no longer supported: "
                    f"Calibre-Web now looks for book files in {library}"
                )
        if port is not None and "config_port" in values and values["config_port"] != port:
            connection.execute("UPDATE settings SET config_port = ?", (port,))
            changed.append(f"Port: {port}")
        if "config_binariesdir" in values:
            programs = values["config_binariesdir"] or ""
            converter = values.get("config_converterpath") or ""
            detected = find_calibre_dir()
            if has_calibre_binaries(programs):
                expected_converter = os.path.join(programs, "ebook-convert")
                if (
                    "config_converterpath" in columns
                    and converter != expected_converter
                    and (not converter or not os.path.isfile(converter) or not os.access(converter, os.X_OK))
                ):
                    connection.execute(
                        "UPDATE settings SET config_converterpath = ?", (expected_converter,)
                    )
                    changed.append(f"Calibre converter: {expected_converter}")
            elif detected:
                connection.execute(
                    "UPDATE settings SET config_binariesdir = ?, config_converterpath = ?",
                    (detected, os.path.join(detected, "ebook-convert")),
                )
                if programs:
                    changed.append(f"Calibre's programs are not in {programs}: using {detected}")
                else:
                    changed.append(f"Calibre's programs found in {detected}")
            elif programs or converter:
                assignments = ["config_binariesdir = NULL"]
                if "config_converterpath" in columns:
                    assignments.append("config_converterpath = NULL")
                connection.execute("UPDATE settings SET " + ", ".join(assignments))
                changed.append(
                    f"Calibre's programs are not in {programs or converter}: setting cleared"
                )
        if "flask_settings" in tables:
            removed_public_key = False
            for rowid, key in connection.execute(
                "SELECT rowid, flask_session_key FROM flask_settings"
            ).fetchall():
                if not key:
                    continue
                raw_key = key if isinstance(key, bytes) else str(key).encode()
                if hashlib.sha256(raw_key).hexdigest() == PUBLIC_SESSION_KEY_SHA256:
                    connection.execute("DELETE FROM flask_settings WHERE rowid = ?", (rowid,))
                    removed_public_key = True
            if removed_public_key:
                if "user_session" in tables:
                    connection.execute("DELETE FROM user_session WHERE id IS NOT NULL")
                changed.append(
                    "Public session signing key removed: everyone needs to log in again"
                )
        if changed:
            connection.commit()
        return changed
    finally:
        connection.close()


def can_import_calibre_web() -> bool:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(REPO_ROOT), env.get("PYTHONPATH")])
    )
    result = subprocess.run(
        [sys.executable, "-c", "import cps.config_sql, cps.ub"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


def python_runner(python: Path | None) -> list[str]:
    if python is not None:
        if not python.is_file():
            raise RuntimeError(f"Python interpreter not found: {python}")
        return [str(python)]
    venv_python = REPO_ROOT / ".venv/bin/python"
    if venv_python.is_file():
        return [str(venv_python)]
    if can_import_calibre_web():
        return [sys.executable]
    if shutil.which("uv"):
        requirements = REPO_ROOT / "requirements.txt"
        if not requirements.is_file():
            raise RuntimeError(f"Requirements file not found: {requirements}")
        return [
            "uv",
            "run",
            "--no-project",
            "--with-requirements",
            str(requirements),
            "python",
        ]
    raise RuntimeError(
        "Calibre-Web's modules cannot be imported and uv is unavailable. "
        "Install requirements.txt or pass --python."
    )


def refresh_default(db: Path, python: Path | None, check: bool) -> int:
    if not db.is_file():
        raise RuntimeError(f"Database not found: {db}")
    if (
        not (REPO_ROOT / "cps/ub.py").is_file()
        or not (REPO_ROOT / "cps/config_sql.py").is_file()
    ):
        raise RuntimeError(f"Not a Calibre-Web checkout: {REPO_ROOT}")

    runner = python_runner(python)
    descriptor, work_name = tempfile.mkstemp(
        prefix=f".{db.name}.", suffix=".tmp", dir=db.parent
    )
    os.close(descriptor)
    work_db = Path(work_name)
    try:
        shutil.copy2(db, work_db)
        subprocess.run(
            [
                *runner,
                str(Path(__file__).resolve()),
                "--_migrate",
                str(work_db),
            ],
            check=True,
        )
        apply_iiab_settings(work_db)
        clear_sessions(work_db)

        if work_db.read_bytes() == db.read_bytes():
            print(f"{db} is already up to date")
            return 0
        if check:
            print(f"{db} would be updated")
            return 1
        os.replace(work_db, db)
        print(f"Updated {db}")
        return 0
    finally:
        if work_db.exists():
            work_db.unlink()


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--_migrate":
        migrate_database(Path(sys.argv[2]))
        return 0

    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    configure = subparsers.add_parser(
        "configure", help="Point an installed app.db at the given IIAB paths"
    )
    configure.add_argument("--db", type=Path, required=True, help="app.db to update")
    configure.add_argument(
        "--library",
        default=DEFAULT_LIBRARY,
        help=f"Calibre library path (default: {DEFAULT_LIBRARY})",
    )
    configure.add_argument(
        "--logfile",
        default=DEFAULT_LOGFILE,
        help=f"Calibre-Web log file path (default: {DEFAULT_LOGFILE})",
    )
    configure.add_argument(
        "--port",
        type=int,
        help="Calibre-Web listening port; left unchanged when omitted",
    )
    refresh = subparsers.add_parser(
        "refresh-default",
        help="Refresh defaults/app.db with current migrations and IIAB settings",
    )
    refresh.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB,
        help=f"app.db to refresh in place (default: {DEFAULT_DB})",
    )
    refresh.add_argument(
        "--python",
        type=Path,
        help="Python interpreter with Calibre-Web requirements installed",
    )
    refresh.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero instead of updating when the database is out of date",
    )

    args = parser.parse_args()
    if args.command == "configure":
        changed = configure_database(args.db, args.library, args.logfile, args.port)
        if changed:
            print("\n".join(changed))
        return 0
    return refresh_default(args.db, args.python, args.check)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, sqlite3.Error, subprocess.CalledProcessError) as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(2)
