"""Back up and restore FindIt AI SQLite databases without replacing files."""

import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


def open_read_only(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)


def verify_database(path):
    with closing(open_read_only(path)) as connection:
        if connection.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('SQLite integrity check failed.')
        if connection.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('A database record references a missing record.')
        reports = connection.execute('SELECT COUNT(*) FROM reports').fetchone()[0]
        has_photos = connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'report_photos'"
        ).fetchone()
        photos = connection.execute('SELECT COUNT(*) FROM report_photos').fetchone()[0] if has_photos else 0
    return reports, photos


def copy_database(source, destination):
    if destination.exists():
        raise FileExistsError(f'Destination already exists: {destination}')
    with closing(open_read_only(source)) as original:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix='.finditai-', dir=destination.parent) as staging:
            snapshot_path = Path(staging) / 'snapshot.db'
            with closing(sqlite3.connect(snapshot_path)) as snapshot:
                original.backup(snapshot)
            counts = verify_database(snapshot_path)
            # Windows rename fails if the destination exists. Use an exclusive link on Unix.
            if os.name == 'nt':
                snapshot_path.rename(destination)
            else:
                os.link(snapshot_path, destination)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('backup', 'restore'):
        command = commands.add_parser(name)
        command.add_argument('source', type=Path)
        command.add_argument('destination', type=Path)
    commands.add_parser('verify').add_argument('database', type=Path)
    args = parser.parse_args()
    try:
        if args.command == 'verify':
            reports, photos = verify_database(args.database)
        else:
            reports, photos = copy_database(args.source, args.destination)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f'Database {args.command} failed. {error}\n')
    print(f'Database {args.command} complete. {reports} reports and {photos} photos verified.')


if __name__ == '__main__':
    main()
