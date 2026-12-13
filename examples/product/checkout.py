"""Inventory and checkout. Positive prices are in cents. All payment effects stay local."""
import sqlite3
import time
from contextlib import closing


def init(path, size=256, quantity=100):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS stock(sku INTEGER PRIMARY KEY, n INTEGER, cents INTEGER);
            CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, total INTEGER, cart TEXT);
        """)
        db.executemany('INSERT OR IGNORE INTO stock VALUES(?,?,?)', ((i, quantity, 100+i) for i in range(size)))
    with closing(sqlite3.connect(path+'.pay')) as pay, pay:
        pay.executescript("""
            CREATE TABLE IF NOT EXISTS charges(id TEXT PRIMARY KEY, amount INTEGER);
            CREATE TABLE IF NOT EXISTS callbacks(id TEXT PRIMARY KEY, sequence INTEGER, state TEXT);
            CREATE TABLE IF NOT EXISTS log(id TEXT, code TEXT);
        """)


def notify(pay, order, sequence, state):
    pay.execute("""INSERT INTO callbacks VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET
        sequence=excluded.sequence,state=excluded.state WHERE sequence<excluded.sequence""",
        (order, sequence, state))


def payment(path, key, amount, fault):
    with closing(sqlite3.connect('file:'+path+'.pay?mode=rw', uri=True)) as pay, pay:
        pay.execute('INSERT INTO log VALUES(?,?)', (key, fault))
        if fault == 'decline':
            return False
        added = pay.execute('INSERT OR IGNORE INTO charges VALUES(?,?)', (key, amount)).rowcount
        if pay.execute('SELECT amount FROM charges WHERE id=?', (key,)).fetchone()[0] != amount:
            raise ValueError('payment mismatch')
        notify(pay, key, 2, 'paid')
        notify(pay, key, 1, 'processing')
    if added and fault == 'timeout':
        raise TimeoutError('lost payment receipt')
    return True


def checkout(path, key, ids, fault='ok', connection=None):
    cart = repr(sorted(ids))
    if not ids or len(set(ids)) != len(ids):
        raise ValueError('distinct articles required')
    with closing(connection or sqlite3.connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('SELECT total,cart FROM orders WHERE id=?', (key,)).fetchone()
        if previous:
            if previous[1] != cart:
                raise ValueError('changed cart')
            return previous[0]
        rows = [db.execute('SELECT n,cents FROM stock WHERE sku=?', (i,)).fetchone() for i in ids]
        if len(rows) != len(ids) or any(row is None or row[0] < 1 for row in rows):
            return 'sold out'
        total = sum(row[1] for row in rows)
        try:
            ok = payment(path, key, total, fault)
        except TimeoutError:
            ok = payment(path, key, total, fault)
        if not ok:
            return 'declined'
        db.executemany('UPDATE stock SET n=n-1 WHERE sku=?', ((i,) for i in ids))
        db.execute('INSERT INTO orders VALUES(?,?,?)', (key, total, cart))
        return total
