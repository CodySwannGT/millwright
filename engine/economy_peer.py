"""Untrusted side of checkout replay. Only the application and this adapter run here."""

import json
import os
import socket


def serve(channel):
    import checkout

    def exchange(*parts):
        channel.write(json.dumps(parts).encode() + b"\n")
        return json.loads(channel.readline(65536))

    class Connection:
        def __init__(self, name):
            self.name = name

        def __enter__(self):
            return self

        def __exit__(self, kind, *_):
            exchange(self.name, "rollback" if kind else "commit")

        def close(self):
            pass

        def execute(self, sql, params=()):
            self.rowcount, self.rows = exchange(self.name, "execute", sql, params)
            return self

        def executemany(self, sql, params):
            self.rowcount, self.rows = exchange(self.name, "many", sql, list(params))
            return self

        def fetchone(self):
            return self.rows.pop(0) if self.rows else None

        def fetchall(self):
            return self.rows

    def connect(path, **options):
        if path != "file:inventory.pay?mode=rw" or options != {"uri": True}:
            raise ValueError("unregistered dependency")
        return Connection("payment")

    # Keep the application payment logic, including callbacks and lost responses.
    checkout.sqlite3.connect = connect
    while line := channel.readline(65536):
        key, items, fault = json.loads(line)
        result = checkout.checkout("inventory", key, items, fault, Connection("inventory"))
        channel.write(json.dumps(["done", result]).encode() + b"\n")


with socket.socket() as listener:
    listener.bind(("127.0.0.1", 8025))
    listener.listen(2)
    for _ in range(2):
        with listener.accept()[0] as sock:
            if os.fork() == 0:
                listener.close()
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                with sock.makefile("rwb", buffering=0) as peer:
                    serve(peer)
                break
