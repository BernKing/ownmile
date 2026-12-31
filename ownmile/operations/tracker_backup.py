"""Take a consistent online SQLite snapshot or restore it to a new database path."""
import argparse
from contextlib import closing
import errno
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from time import monotonic

from ownmile.tracking.db import connect_readonly, schema_version


def _copy_pages(reader, writer):
    # SQLite can keep retrying a busy database or restart after concurrent writes.
    last_progress = monotonic()
    fewest_left = None

    def progress(status, remaining, total):
        nonlocal last_progress, fewest_left
        now = monotonic()
        if status == sqlite3.SQLITE_OK and (fewest_left is None or remaining < fewest_left):
            last_progress, fewest_left = now, remaining
        elif status in (sqlite3.SQLITE_OK, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and now - last_progress >= 120:
            raise TimeoutError("Snapshot made no progress for two minutes.")

    reader.backup(writer, pages=256, sleep=0.05, progress=progress)


def _check_destination(destination):
    # SQLite can apply a previous database's journal on the first open of a restored file.
    if any(os.path.lexists(f"{destination}{suffix}") for suffix in ("", "-wal", "-shm", "-journal")):
        raise FileExistsError("Choose a new destination path without SQLite sidecar files.")


def copy_database(source, destination):
    source = Path(source).resolve(strict=True)
    destination = Path(destination)
    _check_destination(destination)
    # Same-directory staging makes publication atomic even across concurrent commands.
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        staged = Path(temporary) / "database"
        staged.touch(mode=0o600)
        with closing(connect_readonly(source, timeout=30)) as reader:
            with closing(sqlite3.connect(staged)) as writer:
                _copy_pages(reader, writer)
                # Closing both connections checkpoints the standalone staged database.
                if writer.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise sqlite3.DatabaseError("Snapshot failed integrity check.")
                if writer.execute("PRAGMA foreign_key_check").fetchone():
                    raise sqlite3.DatabaseError("Snapshot contains broken relationships.")
                schema_version(writer)
                # Check that the core lookup can be prepared without reading any customer rows.
                writer.execute("""SELECT o.name, o.email_hash, s.number, s.events
                                  FROM orders o JOIN parcels p USING(shop, order_id)
                                  JOIN shipments s USING(shop, number) LIMIT 0""")
        with staged.open("rb") as file:
            os.fsync(file.fileno())
        _check_destination(destination)
        os.link(staged, destination)
        directory = os.open(destination.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        copy_database(args.source, args.destination)
    except (OSError, sqlite3.Error) as error:
        code = errno.errorcode.get(error.errno) if isinstance(error, OSError) else getattr(error, "sqlite_errorname", None)
        reason = type(error).__name__ + (f" {code}" if code else "")
        print(f"Snapshot failed ({reason}). Check the source, free space and a fresh destination.", file=sys.stderr)
        return 1
    print("Verified snapshot saved.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
