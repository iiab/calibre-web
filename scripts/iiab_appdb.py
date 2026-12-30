#!/usr/bin/env python3
"""Manage IIAB's bundled Calibre-Web app.db files.

`refresh-default` applies Calibre-Web's database migrations to defaults/app.db
and reapplies IIAB's default settings. `configure` points an installed app.db
at IIAB's fixed library, log file and split-folder settings.
"""

from __future__ import annotations

import argparse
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
    "config_calibre_split": 0,
    "config_calibre_split_dir": None,
    "config_binariesdir": "/usr/bin",
    "config_converterpath": "/usr/bin/ebook-convert",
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


def configure_database(db: Path, library: str, logfile: str) -> list[str]:
    """Point an installed app.db at IIAB's fixed paths; return changed entries."""
    if not db.is_file():
        raise RuntimeError(f"Database not found: {db}")
    connection = sqlite3.connect(db)
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(settings)")}
        fields = ["config_calibre_dir", "config_logfile"]
        if {"config_calibre_split", "config_calibre_split_dir"} <= columns:
            fields += ["config_calibre_split", "config_calibre_split_dir"]
        old = connection.execute(
            "SELECT " + ", ".join(fields) + " FROM settings LIMIT 1"
        ).fetchone()
        if not old:
            return []
        changed = []
        if old[0] != library:
            connection.execute("UPDATE settings SET config_calibre_dir = ?", (library,))
            changed.append(old[0] or "config_calibre_dir")
        if old[1] and old[1] != logfile:
            connection.execute("UPDATE settings SET config_logfile = ?", (logfile,))
            changed.append(old[1])
        if len(old) == 4 and (old[2] or old[3]):
            connection.execute(
                "UPDATE settings SET config_calibre_split = 0, "
                "config_calibre_split_dir = NULL"
            )
            changed.append("split")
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
        "configure", help="Point an installed app.db at IIAB's fixed paths"
    )
    configure.add_argument("--db", type=Path, required=True, help="app.db to update")
    configure.add_argument(
        "--library",
        default=DEFAULT_LIBRARY,
        help=f"fixed Calibre library path (default: {DEFAULT_LIBRARY})",
    )
    configure.add_argument(
        "--logfile",
        default=DEFAULT_LOGFILE,
        help=f"fixed Calibre-Web log path (default: {DEFAULT_LOGFILE})",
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
        changed = configure_database(args.db, args.library, args.logfile)
        if changed:
            print("\n".join(changed))
        return 0
    return refresh_default(args.db, args.python, args.check)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(2)
