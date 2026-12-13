"""Disposable workload. Runs offline, twice on clean stores per independent evaluation."""

import concurrent.futures
import json
import platform
import random
import sqlite3
import sys
import tempfile
import time
from contextlib import closing

import queue
import subprocess

# Run untrusted application code separately. Only JSON crosses the boundary.
# The measuring interpreter owns the real database connections and clock.
ADAPTER = """
import checkout, json, sys

def request(*parts):
    print(json.dumps(parts), flush=True)
    return json.loads(input())

class Connection:
    def __enter__(self):
        return self
    def __exit__(self, kind, *_):
        request("rollback" if kind else "commit")
    def close(self):
        pass
    def execute(self, sql, params=()):
        self.rows=request("execute", sql, params)
        return self
    def executemany(self, sql, params):
        request("many", sql, list(params))
        return self
    def fetchone(self):
        return self.rows.pop(0) if self.rows else None
    def fetchall(self):
        return self.rows

for line in sys.stdin:
    op, *args = json.loads(line)
    if op == "init":
        checkout.init(args[0], quantity=args[1])
        result = None
    else:
        result = checkout.checkout(*args, Connection())
    print(json.dumps(["done", result]), flush=True)
"""

workers = queue.Queue()
for _ in range(2):
    workers.put(subprocess.Popen([sys.executable, "-Bc", ADAPTER], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True))


def call(conn, *args):
    worker = workers.get()
    try:
        payload = args
        while True:
            worker.stdin.write(json.dumps(payload) + "\n")
            worker.stdin.flush()
            op, *parts = json.loads(worker.stdout.readline(65536))
            if op == "done":
                return parts[0]
            if op == "execute":
                payload = conn.execute(*parts).fetchall()
            elif op == "many":
                conn.executemany(*parts)
                payload = None
            elif op in ("commit", "rollback"):
                getattr(conn, op)()
                payload = None
            else:
                raise ValueError("unexpected SQL adapter message")
    finally:
        workers.put(worker)


settings = json.loads(sys.argv[1])


def order(db, key, items, fault, warm, delay):
    conn = sqlite3.connect(db)
    queries = []
    if warm:
        conn.execute("SELECT * FROM stock").fetchall()

    def trace(sql):
        if "select" in sql.lower() and "from stock" in sql.lower():
            queries.append(True)
            time.sleep(delay / 1000)

    conn.set_trace_callback(trace)
    start = time.perf_counter_ns()
    with closing(conn):
        actual = call(conn, "order", db, key, items, fault)
    elapsed = (time.perf_counter_ns() - start) / 1e6
    return dict(queries=len(queries), elapsed_ms=elapsed, actual=actual, key=key)


def benchmark(path, size, delay, warm, threads, run):
    call(None, "init", path, 100)
    fault = "timeout" if run % 2 == 0 else "ok"
    items = random.Random(settings["seed"] + run).sample(range(256), size)
    with concurrent.futures.ThreadPoolExecutor(threads) as pool:
        futures = [pool.submit(order, path, str(j), items, fault, warm, delay) for j in range(threads)]
        samples = [f.result() for f in futures]
    decline = order(path, "decline", items, "decline", warm, delay)
    repeat = order(path, "0", items, "timeout", warm, delay)
    with closing(sqlite3.connect(path)) as db, closing(sqlite3.connect(path + ".pay")) as pay:
        return dict(
            size=size,
            delay=delay,
            warm=warm,
            threads=threads,
            run=run,
            fault=fault,
            samples=samples,
            decline=decline,
            repeat=repeat,
            items=items,
            effects=pay.execute("SELECT id,amount FROM charges ORDER BY id").fetchall(),
            tries=pay.execute("SELECT count(*) FROM log").fetchone()[0],
            reservations=db.execute("SELECT sum(100-n) FROM stock").fetchone()[0],
            paid=pay.execute("SELECT count(*) FROM callbacks WHERE state='paid'").fetchone()[0],
        )


with tempfile.TemporaryDirectory() as tmp:
    cases = []
    for i in range(settings["runs"]):
        for size in settings["sizes"]:
            for delay in settings["latencies"]:
                for warm, threads in [(False, 1), (True, 1), (False, 2), (True, 2)]:
                    cases.append(benchmark(tmp + "/" + str(len(cases)), size, delay, warm, threads, i))
    db = tmp + "/overlap"
    call(None, "init", db, 1)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        pending = [pool.submit(order, db, str(n), [1], "timeout", False, 0) for n in (1, 2)]
        outcomes = [str(f.result()["actual"]) for f in pending]
    while not workers.empty():
        worker = workers.get()
        worker.stdin.close()
        if worker.wait(timeout=2):
            raise ValueError("invalid checkout process")
    with closing(sqlite3.connect(db + ".pay")) as sink:
        charged = sink.execute("SELECT count(*) FROM charges").fetchone()[0]
    print(
        json.dumps(
            dict(
                cases=cases,
                overlap=sorted(outcomes),
                charged=charged,
                python=platform.python_version(),
                sqlite=sqlite3.sqlite_version,
                arch=platform.machine(),
            )
        )
    )
