"""Protected side of replay. Owns the fixtures, databases, trace and timing."""

import concurrent.futures
import json
import platform
import queue
import random
import socket
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path


def init(path, quantity):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE stock(sku INTEGER PRIMARY KEY, n INTEGER, cents INTEGER);
            CREATE TABLE orders(id TEXT PRIMARY KEY, total INTEGER, cart TEXT);
        """)
        db.executemany("INSERT INTO stock VALUES(?,?,?)", ((i, quantity, 100 + i) for i in range(256)))
    with closing(sqlite3.connect(path + ".pay")) as pay:
        pay.executescript("""
            CREATE TABLE charges(id TEXT PRIMARY KEY, amount INTEGER);
            CREATE TABLE callbacks(id TEXT PRIMARY KEY, sequence INTEGER, state TEXT);
            CREATE TABLE log(id TEXT, code TEXT);
        """)


workers = queue.Queue()
for _ in range(2):
    until = time.monotonic() + 5
    while True:
        try:
            sock = socket.create_connection(("127.0.0.1", 8025), timeout=10)
            break
        except ConnectionRefusedError:
            if time.monotonic() >= until:
                raise
            time.sleep(0.05)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    workers.put(sock.makefile("rwb", buffering=0))
    sock.close()


settings = json.loads(sys.argv[1])


def order(db, key, items, fault, warm, delay):
    # Only DML against the two disposable databases is supported. Count stock
    # reads at statement preparation even if the SQL uses aliases or comments.
    actions = set()

    def authorize(action, table, column, database, trigger):
        actions.add((action, table))
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_TRANSACTION,
                      sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    queries = stock_rows = sql_ns = 0
    with closing(sqlite3.connect(db, cached_statements=0)) as inventory, \
            closing(sqlite3.connect(db + ".pay", cached_statements=0)) as payment:
        if warm:
            inventory.execute("SELECT * FROM stock").fetchall()
        inventory.set_authorizer(authorize)
        payment.set_authorizer(authorize)
        connections = {"inventory": inventory, "payment": payment}
        channel = workers.get()
        try:
            payload = [key, items, fault]
            start = time.perf_counter_ns()
            for _ in range(1024):
                channel.write(json.dumps(payload).encode() + b"\n")
                name, op, *parts = json.loads(channel.readline(65536))
                if name == "done":
                    elapsed = (time.perf_counter_ns() - start) / 1e6
                    return dict(queries=queries, elapsed_ms=elapsed, actual=op, key=key,
                                stock_rows=stock_rows, sql_ms=sql_ns / 1e6)
                conn = connections[name]
                actions.clear()
                sql_start = time.perf_counter_ns()
                if op in ("execute", "many"):
                    sql, params = parts
                    cursor = conn.execute(sql, params) if op == "execute" else conn.executemany(sql, params)
                    payload = [cursor.rowcount, cursor.fetchmany(257)]
                    if ((sqlite3.SQLITE_READ, "stock") in actions
                            and (sqlite3.SQLITE_SELECT, None) in actions):
                        queries += 1
                        stock_rows += len(payload[1])
                        time.sleep(delay / 1000)
                elif op in ("commit", "rollback"):
                    getattr(conn, op)()
                    payload = None
                else:
                    raise ValueError("unknown operation")
                sql_ns += time.perf_counter_ns() - sql_start
            raise ValueError("too many operations")
        finally:
            workers.put(channel)


def settlement(path, initial, items, sales):
    """Observe committed rows after all retries, including the losing buyer."""
    with closing(sqlite3.connect(path)) as db, closing(sqlite3.connect(path + ".pay")) as pay:
        return dict(
            effects=pay.execute("SELECT id,amount FROM charges ORDER BY id").fetchmany(3),
            attempts=pay.execute("SELECT id,code FROM log ORDER BY id,code").fetchmany(6),
            callbacks=pay.execute("SELECT id,sequence,state FROM callbacks ORDER BY id").fetchmany(3),
            tries=pay.execute("SELECT count(*) FROM log").fetchone()[0],
            paid=pay.execute("SELECT count(*) FROM callbacks WHERE state='paid'").fetchone()[0],
            reservations=db.execute("SELECT sum(?-n) FROM stock", (initial,)).fetchone()[0],
            inventory_ok=db.execute("SELECT sku,n,cents FROM stock ORDER BY sku").fetchmany(257)
                         == [(i, initial - sales * (i in items), 100+i) for i in range(256)],
            orders=db.execute("SELECT id,total,cart FROM orders ORDER BY id").fetchmany(3),
        )


def benchmark(path, size, delay, warm, threads, run):
    init(path, 100)
    fault = "timeout" if run % 2 == 0 else "ok"
    items = random.Random(settings["seed"] + run).sample(range(256), size)
    with concurrent.futures.ThreadPoolExecutor(threads) as pool:
        futures = [pool.submit(order, path, str(j), items, fault, warm, delay) for j in range(threads)]
        samples = [f.result() for f in futures]
    decline = order(path, "decline", items, "decline", warm, delay)
    repeat = order(path, "0", items, "timeout", warm, delay)
    return dict(size=size, delay=delay, warm=warm, threads=threads, run=run, fault=fault,
                samples=samples, decline=decline, repeat=repeat, items=items,
                **settlement(path, 100, items, threads))


with tempfile.TemporaryDirectory() as tmp:
    cases = []
    for i in range(settings["runs"]):
        for size in settings["sizes"]:
            for delay in settings["latencies"]:
                for warm, threads in [(False, 1), (True, 1), (False, 2), (True, 2)]:
                    cases.append(benchmark(tmp + "/" + str(len(cases)), size, delay, warm, threads, i))
    db = tmp + "/overlap"
    init(db, 1)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        pending = [pool.submit(order, db, str(n), [1], "timeout", False, 0) for n in (1, 2)]
        outcomes = [f.result() for f in pending]
    while not workers.empty():
        workers.get().close()
    last_item = dict(samples=outcomes, **settlement(db, 1, [1], 1))
    with closing(sqlite3.connect(db + ".pay")) as sink:
        charged = sink.execute("SELECT count(*) FROM charges").fetchone()[0]
    print(
        json.dumps(
            dict(
                cases=cases,
                last_item=last_item,
                overlap=sorted(str(s["actual"]) for s in outcomes),
                charged=charged,
                python=platform.python_version(),
                sqlite=sqlite3.sqlite_version,
                arch=platform.machine(),
                interfaces=sorted(name for _, name in socket.if_nameindex()
                                  if int((Path("/sys/class/net") / name / "flags").read_text(), 16) & 1),
            )
        )
    )
