"""Local, single-repository ledger for source releases and verified output sets."""

from contextlib import closing, contextmanager
from collections.abc import Iterator
from pathlib import Path
import re
import sqlite3


MAX_RELEASE = 2**32 - 1  # rpmx --build-release is a u32.


class Conflict(ValueError):
    """The reservation cannot be used, even for the first observed result."""


def _digest(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
        raise ValueError('expected a SHA-256 digest')


def _floor(value: int) -> None:
    if type(value) is not int or not 0 <= value <= MAX_RELEASE:
        raise ValueError('invalid release floor')


def initialise(path: Path, verified_floor: int) -> None:
    """Bootstrap once from the highest verified historical release."""
    _floor(verified_floor)
    path.touch(exist_ok=False, mode=0o600)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('PRAGMA user_version = 1')
        db.execute('CREATE TABLE counter (id INTEGER PRIMARY KEY CHECK(id=1), high INTEGER NOT NULL)')
        db.execute('INSERT INTO counter VALUES (1, ?)', (verified_floor,))
        db.execute('''CREATE TABLE reservations (
            request TEXT PRIMARY KEY NOT NULL, inputs TEXT NOT NULL,
            release INTEGER UNIQUE NOT NULL, quarantined INTEGER NOT NULL DEFAULT 0)''')
        db.execute('''CREATE TABLE results (
            request TEXT NOT NULL REFERENCES reservations(request), digest TEXT NOT NULL,
            PRIMARY KEY (request, digest))''')


@contextmanager
def _writer(path: Path) -> Iterator[sqlite3.Connection]:
    # Never recreate a missing database or allocate from a stale read.
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True)) as db, db:
        db.execute('PRAGMA foreign_keys = ON')
        db.execute('PRAGMA synchronous = FULL')
        db.execute('BEGIN IMMEDIATE')
        if db.execute('PRAGMA user_version').fetchone() != (1,):
            raise ValueError('incompatible release ledger')
        yield db


def reserve(path: Path, request: str, inputs: str, *, verified_floor: int) -> int:
    """Reserve before dispatch. Retries use the same request across all targets."""
    _digest(request)
    _digest(inputs)
    _floor(verified_floor)
    with _writer(path) as db:
        row = db.execute('SELECT inputs, release, quarantined FROM reservations WHERE request=?',
                         (request,)).fetchone()
        db.execute('UPDATE counter SET high=max(high, ?) WHERE id=1', (verified_floor,))
        high, = db.execute('SELECT high FROM counter WHERE id=1').fetchone()
        _floor(high)
        if not row and high < MAX_RELEASE:
            release = high + 1
            db.execute('UPDATE counter SET high=? WHERE id=1', (release,))
            db.execute('INSERT INTO reservations(request, inputs, release) VALUES (?, ?, ?)',
                       (request, inputs, release))
            return release
    # Keep the verified floor even if this request cannot proceed.
    if not row:
        raise ValueError('rpmx build release exhausted')
    if row[0] != inputs or row[2]:
        raise Conflict('changed inputs or quarantined release')
    return row[1]


def record(path: Path, request: str, release: int, outputs: str) -> None:
    """Bind one verified aggregate of the SRPM and all target RPM digests."""
    _digest(request)
    _digest(outputs)
    _floor(release)
    with _writer(path) as db:
        row = db.execute('SELECT release FROM reservations WHERE request=?', (request,)).fetchone()
        if row != (release,):
            raise ValueError('unknown release reservation')
        db.execute('INSERT OR IGNORE INTO results VALUES (?, ?)', (request, outputs))
        count, = db.execute('SELECT count(*) FROM results WHERE request=?', (request,)).fetchone()
        if count > 1:
            db.execute('UPDATE reservations SET quarantined=1 WHERE request=?', (request,))
    # Commit both pieces of evidence and the quarantine before reporting failure.
    if count > 1:
        raise Conflict('conflicting outputs for one release')
