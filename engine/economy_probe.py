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

import checkout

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
    actual = checkout.checkout(db, key, items, fault, conn)
    elapsed = (time.perf_counter_ns() - start) / 1e6
    return dict(queries=len(queries), elapsed_ms=elapsed, actual=actual, key=key)


def benchmark(path, size, delay, warm, threads, run):
    checkout.init(path)
    items = random.Random(settings["seed"] + run).sample(range(256), size)
    with concurrent.futures.ThreadPoolExecutor(threads) as pool:
        futures = [pool.submit(order, path, str(j), items, "timeout", warm, delay) for j in range(threads)]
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
                for warm, threads in [(False, 1), (True, 2)]:
                    cases.append(benchmark(tmp + "/" + str(len(cases)), size, delay, warm, threads, i))
    db = tmp + "/overlap"
    checkout.init(db, quantity=1)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        pending = [pool.submit(order, db, str(n), [1], "timeout", False, 0) for n in (1, 2)]
        outcomes = [str(f.result()["actual"]) for f in pending]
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
