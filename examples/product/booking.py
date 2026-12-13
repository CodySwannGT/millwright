"""Durable appointment store, transactional outbox and synthetic mail service."""
import sqlite3
from contextlib import closing


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def init(path):
    with closing(connect(path)) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS booking(
            id TEXT PRIMARY KEY, slot INTEGER NOT NULL, waiting INTEGER NOT NULL DEFAULT 0,
            offer INTEGER, generation INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS outbox(
            event TEXT PRIMARY KEY, booking TEXT, slot INTEGER, tries INTEGER DEFAULT 0, sent INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS events(event TEXT PRIMARY KEY, booking TEXT, kind TEXT, recorded DEFAULT CURRENT_TIMESTAMP);
        """)
    with closing(connect(path+'.sink')) as sink:
        sink.execute('CREATE TABLE IF NOT EXISTS notices(event TEXT PRIMARY KEY, slot INTEGER)')


def appointment(path, key, action, slot=0, generation=None):
    with closing(connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('INSERT OR IGNORE INTO booking(id,slot) VALUES(?,?)', (key, 14))
        record = db.execute('SELECT * FROM booking WHERE id=?', (key,)).fetchone()
        if generation is not None:
            if type(generation) is not int or generation != record['generation']:
                raise ValueError('stale generation')
            if action in ('accept', 'decline') and slot != record['offer']:
                raise ValueError('stale offer')
        if action != 'status':
            raise ValueError('unsupported action')
        current = dict(db.execute('SELECT * FROM booking WHERE id=?', (key,)).fetchone())
        current['attempts'] = db.execute('SELECT COALESCE(sum(tries),0) FROM outbox WHERE booking=?', (key,)).fetchone()[0]
        with closing(connect(path+'.sink')) as sink:
            current['notices'] = sink.execute("SELECT count(*) FROM notices WHERE event GLOB ?", (key + '/*',)).fetchone()[0]
        return current


def drain(path):
    with closing(connect(path)) as db:
        row = db.execute("SELECT * FROM outbox WHERE sent=0 ORDER BY rowid LIMIT 1").fetchone()
        if row:
            db.execute("UPDATE outbox SET tries=tries+1 WHERE event=?", (row['event'],))
            with closing(connect(path+'.sink')) as sink:
                sink.execute('INSERT OR IGNORE INTO notices VALUES(?,?)', (row['event'], row['slot']))
            # Synthetic mail loses the first acknowledgment after acceptance.
            if row['tries']:
                db.execute("UPDATE outbox SET sent=1 WHERE event=?", (row['event'],))
