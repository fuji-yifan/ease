from __future__ import annotations

import os
import shutil
import sqlite3
import sys
from pathlib import Path

HOME_ENV = "EASE_HOME"
LEGACY_HOME_ENV = "AGENTCLINIC_HOME"
HOME_DIR_NAME = ".ease"
LEGACY_HOME_DIR_NAME = ".agentclinic"
DB_NAME = "ease.db"
LEGACY_DB_NAME = "clinic.db"


def default_home() -> Path:
    return Path.home() / HOME_DIR_NAME


def legacy_home() -> Path:
    return Path.home() / LEGACY_HOME_DIR_NAME


def env_compat(new: str, legacy: str, default: str | None = None) -> str | None:
    """Return the first environment value that is set, preferring the EASE name."""
    return os.environ.get(new) or os.environ.get(legacy) or default


def resolve_home(explicit: str | Path | None = None) -> Path:
    """Resolve the EASE state directory.

    Priority: explicit argument, ``EASE_HOME``, legacy ``AGENTCLINIC_HOME``,
    then ``~/.ease``. The legacy directory is copied once when the default is
    first used, and only the copy is ever written to.
    """
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_value = env_compat(HOME_ENV, LEGACY_HOME_ENV)
    if env_value:
        return Path(env_value).expanduser().resolve()
    target = default_home()
    migrate_legacy_home(target)
    return target.resolve()


def migrate_legacy_home(home: Path) -> bool:
    """Copy ``~/.agentclinic`` to ``home`` (default ``~/.ease``) if needed.

    Returns True when a migration happened. The legacy directory is only read,
    never removed or modified. Failures are non-fatal so a broken migration
    cannot stop the app from starting.
    """
    home = Path(home).expanduser()
    temp: Path | None = None
    try:
        if home.resolve() != default_home().resolve() or home.exists():
            return False
        legacy = legacy_home()
        if not legacy.is_dir():
            return False
        temp = home.with_name(f".{home.name}.migrating-{os.getpid()}")
        if temp.exists():
            shutil.rmtree(temp, ignore_errors=True)
        shutil.copytree(legacy, temp)
        try:
            os.replace(temp, home)
        except OSError:
            shutil.rmtree(temp, ignore_errors=True)
            raise
        legacy_db = legacy / LEGACY_DB_NAME
        if legacy_db.is_file():
            _snapshot_sqlite(legacy_db, home / DB_NAME)
        return True
    except OSError as exc:
        if temp is not None and temp.exists():
            shutil.rmtree(temp, ignore_errors=True)
        print(f"[EASE] warning: could not migrate {legacy_home()} -> {home}: {exc}", file=sys.stderr)
        return False
    except sqlite3.Error as exc:
        # Keep the copied legacy database; resolve_db_path() falls back to it.
        print(f"[EASE] warning: could not snapshot {LEGACY_DB_NAME}: {exc}", file=sys.stderr)
        return False


def resolve_db_path(home: Path, db: str | Path | None = None) -> Path:
    """Pick the SQLite path, preferring ``ease.db`` and falling back to ``clinic.db``."""
    if db:
        return Path(db).expanduser().resolve()
    home = Path(home).expanduser()
    ease = home / DB_NAME
    if ease.exists():
        return ease
    legacy = home / LEGACY_DB_NAME
    if legacy.exists():
        return legacy
    return ease


def _snapshot_sqlite(source: Path, destination: Path) -> None:
    """Copy a SQLite database consistently, including pending WAL pages."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_conn = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    try:
        destination_conn = sqlite3.connect(destination)
        try:
            source_conn.backup(destination_conn)
        finally:
            destination_conn.close()
    finally:
        source_conn.close()
